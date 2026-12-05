"""
    Extension registry for the extensibility system.

    This module provides the ExtensionRegistry class which serves as
    the central registry for managing extensions. It handles extension
    registration, dependency resolution, lifecycle management, state
    tracking, capability querying, and error isolation.
"""

import importlib
import logging
import time
import traceback

from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, TYPE_CHECKING

from ccai.errors.exceptions import ConfigurationError

from ccai.webworks.extensibility.configuration import apply_config_defaults
from ccai.webworks.extensibility.configuration import apply_env_overrides
from ccai.webworks.extensibility.configuration import load_extension_config
from ccai.webworks.extensibility.configuration import validate_extension_config
from ccai.webworks.extensibility.context import ExtensionContext
from ccai.webworks.extensibility.datastructures import ExtensionErrorInfo
from ccai.webworks.extensibility.datastructures import ExtensionPointDefinition
from ccai.webworks.extensibility.datastructures import ExtensionState
from ccai.webworks.extensibility.exceptions import ExtensionAlreadyRegisteredError
from ccai.webworks.extensibility.exceptions import ExtensionDependencyError
from ccai.webworks.extensibility.exceptions import ExtensionError
from ccai.webworks.extensibility.exceptions import ExtensionNotFoundError
from ccai.webworks.extensibility.exceptions import ExtensionPointError
from ccai.webworks.extensibility.hookmanager import HookManager
from ccai.webworks.extensibility.loader import ExtensionLoader

if TYPE_CHECKING:
    from ccai.webworks.extensibility.extension import Extension


logger = logging.getLogger("ccai.webworks.extensibility.registry")


#: Errors within :data:`DEFAULT_ERROR_WINDOW_SECONDS` that quarantine an
#: extension.
DEFAULT_ERROR_THRESHOLD: int = 5

#: Length of the sliding window, in seconds, in which errors are counted
#: towards quarantine. Errors further apart never add up, so a long-running
#: application does not quarantine an extension for occasional failures.
DEFAULT_ERROR_WINDOW_SECONDS: float = 60.0


class ExtensionRegistry:
    """
        Central registry for managing extensions.

        The ExtensionRegistry handles extension registration, dependency
        resolution via topological sort, lifecycle management (initialize,
        activate, deactivate, reload), state tracking, capability querying,
        and error tracking with quarantine support.

        The registry owns the HookManager and one service map. Every
        ExtensionContext it creates shares that map, so a service one
        extension registers is found by every other extension, and the
        contexts are frozen when initialize_all() completes. The hook
        callbacks of an extension that is disabled or quarantined are
        suspended, and a hook callback that raises counts as an error of
        its extension, so repeated failures lead to quarantine:
        ``error_threshold`` errors within ``error_window_seconds``. The
        request-gating hooks of a quarantined extension fail closed (see
        :class:`HookManager`).

        :param app_context: The application context for creating extension contexts.
        :param safe_mode: When True, only core extensions are initialized.
        :param error_threshold: Errors within the window that quarantine an
                                extension.
        :param error_window_seconds: Length of the sliding error window in
                                     seconds; None counts errors over the
                                     registry's lifetime.
    """

    def __init__(
        self,
        app_context: Any,
        safe_mode: bool = False,
        *,
        error_threshold: int = DEFAULT_ERROR_THRESHOLD,
        error_window_seconds: Optional[float] = DEFAULT_ERROR_WINDOW_SECONDS
    ):
        self._app_context = app_context
        self._extensions: Dict[str, 'Extension'] = {}
        self._extension_states: Dict[str, ExtensionState] = {}
        self._hook_manager: HookManager = HookManager(error_callback=self._record_hook_error)
        self._extension_points: Dict[str, ExtensionPointDefinition] = {}
        self._contributions: Dict[str, List[Any]] = {}
        self._error_counts: Dict[str, int] = {}
        self._error_times: Dict[str, Deque[float]] = {}
        self._error_threshold: int = DEFAULT_ERROR_THRESHOLD
        self._error_window_seconds: Optional[float] = DEFAULT_ERROR_WINDOW_SECONDS
        self._safe_mode: bool = safe_mode
        self._services: Dict[str, Any] = {}
        self._contexts: Dict[str, ExtensionContext] = {}
        self.configure_quarantine(error_threshold=error_threshold, error_window_seconds=error_window_seconds)
        return

    def configure_quarantine(
        self,
        *,
        error_threshold: int,
        error_window_seconds: Optional[float]
    ) -> None:
        """
            Set how many errors, within how long, quarantine an extension.

            :param error_threshold: Errors within the window that quarantine
                                    an extension; at least 1.
            :param error_window_seconds: Length of the sliding window in
                                         seconds (greater than 0), or None to
                                         count errors over the registry's
                                         lifetime.

            :raises ConfigurationError: If a value is out of range.
        """
        if isinstance(error_threshold, bool) or not isinstance(error_threshold, int) or error_threshold < 1:
            errmsg = "ExtensionRegistry: error_threshold must be an integer >= 1, got {!r}".format(error_threshold)
            raise ConfigurationError(errmsg)

        if error_window_seconds is not None:
            if isinstance(error_window_seconds, bool) or not isinstance(error_window_seconds, (int, float)) \
                    or error_window_seconds <= 0:
                errmsg = "ExtensionRegistry: error_window_seconds must be a number > 0 or None, got {!r}".format(
                    error_window_seconds
                )
                raise ConfigurationError(errmsg)

        self._error_threshold = error_threshold
        self._error_window_seconds = error_window_seconds
        return

    def register(self, extension: 'Extension') -> None:
        """
            Register an extension manually.

            Adds the extension to the registry and sets its state to
            REGISTERED. If an extension with the same name is already
            registered, raises ExtensionAlreadyRegisteredError.

            :param extension: The extension instance to register.

            :raises: ExtensionAlreadyRegisteredError
        """
        ext_name = extension.name

        if ext_name in self._extensions:
            raise ExtensionAlreadyRegisteredError(ext_name)

        self._extensions[ext_name] = extension
        self._extension_states[ext_name] = ExtensionState.REGISTERED
        self._error_counts[ext_name] = 0

        return

    def discover(self, paths: List[Path], allowed_packages: Optional[List[str]] = None) -> List[str]:
        """
            Discover and register extensions from the given paths.

            Each path, and each directory directly inside it, is searched
            for an extension manifest. The extension a valid manifest
            describes is loaded with an ExtensionLoader, which attaches the
            manifest to the instance, and is registered. An extension that
            cannot be loaded, or whose name is already registered, is logged
            and skipped so the others are still discovered.

            :param paths: List of directory paths to search for extensions.
            :param allowed_packages: The packages an extension's entry point
                may be in; see ExtensionLoader. None allows any module.

            :returns: The names of the extensions that were registered.
        """
        discovered_names: List[str] = []

        loader = ExtensionLoader(self, allowed_packages=allowed_packages)
        manifests = loader.discover_from_paths(paths)

        for manifest in manifests:
            if manifest.name in self._extensions:
                logger.warning(
                    "Skipping discovered extension '%s': an extension with that name is already registered",
                    manifest.name
                )
                continue

            try:
                extension = loader.load_extension(manifest)
                self.register(extension)
            except ExtensionError as err:
                logger.warning(
                    "Skipping discovered extension '%s': %s",
                    manifest.name, err
                )
                continue

            discovered_names.append(extension.name)

        return discovered_names

    def get(self, name: str) -> Optional['Extension']:
        """
            Get a registered extension by name.

            :param name: The extension name.

            :returns: The extension instance or None if not found.
        """
        rtnval = self._extensions.get(name, None)
        return rtnval

    def list(self) -> List['Extension']:
        """
            List all registered extensions.

            :returns: A list of all registered extension instances.
        """
        rtnval = list(self._extensions.values())
        return rtnval

    def _resolve_dependencies(self) -> List[str]:
        """
            Resolve extension dependencies and return initialization order.

            Builds a dependency graph from all registered extensions and
            performs a topological sort using Kahn's algorithm. If a
            circular dependency is detected, raises ExtensionDependencyError.

            :returns: A list of extension names in dependency-resolved order.

            :raises: ExtensionDependencyError
        """
        # Build adjacency list and in-degree map
        # An edge from A to B means A must be initialized before B
        # (B depends on A)
        adjacency: Dict[str, List[str]] = defaultdict(list)
        in_degree: Dict[str, int] = {}

        for ext_name in self._extensions:
            in_degree[ext_name] = 0

        for ext_name, extension in self._extensions.items():
            for dep_name in extension.dependencies:
                if dep_name in self._extensions:
                    adjacency[dep_name].append(ext_name)
                    in_degree[ext_name] = in_degree[ext_name] + 1

        # Kahn's algorithm for topological sort
        queue = []
        for ext_name in self._extensions:
            if in_degree[ext_name] == 0:
                queue.append(ext_name)

        # Sort the initial queue for deterministic ordering
        queue.sort()

        ordered = []

        while len(queue) > 0:
            current = queue.pop(0)
            ordered.append(current)

            neighbors = adjacency[current]
            # Sort neighbors for deterministic ordering
            sorted_neighbors = sorted(neighbors)

            for neighbor in sorted_neighbors:
                in_degree[neighbor] = in_degree[neighbor] - 1
                if in_degree[neighbor] == 0:
                    # Insert in sorted position to maintain deterministic order
                    inserted = False
                    for insert_pos in range(len(queue)):
                        if neighbor < queue[insert_pos]:
                            queue.insert(insert_pos, neighbor)
                            inserted = True
                            break
                    if inserted is not True:
                        queue.append(neighbor)

        if len(ordered) != len(self._extensions):
            # Circular dependency detected
            remaining = set(self._extensions.keys()) - set(ordered)
            remaining_list = sorted(remaining)
            cycle_names = ", ".join(remaining_list)

            errmsg = "Circular dependency detected among extensions: {}".format(cycle_names)
            raise ExtensionDependencyError(
                message=errmsg,
                extension_name=remaining_list[0],
                missing_deps=remaining_list
            )

        return ordered

    def initialize_all(self) -> None:
        """
            Initialize all registered extensions in dependency order.

            Resolves dependencies via topological sort, checks for missing
            required dependencies, logs warnings for missing optional
            dependencies, creates an ExtensionContext for each extension,
            and calls initialize() in the resolved order.

            When safe_mode is enabled, only extensions with a truthy
            ``core`` attribute are initialized.

            :raises: ExtensionDependencyError
        """
        # Determine which extensions to initialize
        if self._safe_mode is True:
            names_to_init = set()
            for ext_name, extension in self._extensions.items():
                is_core = getattr(extension, 'core', False)
                if is_core is True:
                    names_to_init.add(ext_name)
        else:
            names_to_init = set(self._extensions.keys())

        # Check for missing required dependencies before resolving
        for ext_name in names_to_init:
            extension = self._extensions[ext_name]
            missing_required = []
            for dep_name in extension.dependencies:
                if dep_name not in names_to_init:
                    missing_required.append(dep_name)

            if len(missing_required) > 0:
                dep_list = ", ".join(missing_required)
                errmsg = "Extension '{}' has missing required dependencies: {}".format(
                    ext_name, dep_list
                )
                raise ExtensionDependencyError(
                    message=errmsg,
                    extension_name=ext_name,
                    missing_deps=missing_required
                )

        # Log warnings for missing optional dependencies
        for ext_name in names_to_init:
            extension = self._extensions[ext_name]
            for opt_dep_name in extension.optional_dependencies:
                if opt_dep_name not in self._extensions:
                    logger.warning(
                        "Extension '%s' has missing optional dependency: '%s'",
                        ext_name, opt_dep_name
                    )

        # Resolve dependency order
        ordered_names = self._resolve_dependencies()

        # Filter to only the names we want to initialize
        ordered_names = [n for n in ordered_names if n in names_to_init]

        # Initialize extensions in dependency order
        for ext_name in ordered_names:
            extension = self._extensions[ext_name]

            context = self._create_context(ext_name, extension)
            self._contexts[ext_name] = context

            try:
                extension.initialize(context)
                self._extension_states[ext_name] = ExtensionState.INITIALIZED
            except Exception as err:
                tb_str = traceback.format_exc()
                logger.error(
                    "Extension '%s' failed during initialization: %s\n%s",
                    ext_name, err, tb_str
                )
                self._extension_states[ext_name] = ExtensionState.ERROR
                self.record_error(ext_name)
                self._fire_on_extension_error(ext_name, "initialize", err, tb_str)

        # Initialization is complete: the contexts become immutable.
        for ext_name in ordered_names:
            context = self._contexts[ext_name]
            context.freeze()

        return

    def _create_context(self, ext_name: str, extension: 'Extension') -> ExtensionContext:
        """
            Create the context an extension is initialized with: its
            configuration from the application configuration, with the
            manifest schema's defaults and the environment overrides
            applied, validated against the schema.

            :param ext_name: The extension name.
            :param extension: The extension instance.

            :returns: The new (unfrozen) extension context.
        """
        # Load extension-specific config from app context
        app_config = None
        if hasattr(self._app_context, 'config'):
            app_config = self._app_context.config

        ext_config = load_extension_config(ext_name, app_config)

        # Look up the manifest config_schema if available
        config_schema = None
        manifest = getattr(extension, '_manifest', None)
        if manifest is not None:
            config_schema = getattr(manifest, 'config_schema', None)

        # Apply defaults from schema
        ext_config = apply_config_defaults(ext_config, config_schema)

        # Apply environment variable overrides
        ext_config = apply_env_overrides(ext_name, ext_config, config_schema)

        # Validate configuration against schema
        validate_extension_config(ext_name, ext_config, config_schema)

        # Every context shares the registry's service map, so a
        # service registered by one extension is found by the others.
        rtnval = ExtensionContext(
            extension_name=ext_name,
            app_context=self._app_context,
            config=ext_config,
            services=self._services
        )
        return rtnval

    def initialized_names(self) -> List[str]:
        """
            Get the names of the extensions initialize_all() initialized
            (whether their initialize() succeeded or failed), in dependency
            order.

            :returns: The extension names, dependencies first.
        """
        ordered_names = self._resolve_dependencies()

        rtnval: List[str] = []
        for ext_name in ordered_names:
            if ext_name in self._contexts:
                rtnval.append(ext_name)

        return rtnval

    def shutdown_all(self) -> List[str]:
        """
            Shut down every extension initialize_all() initialized, in
            reverse dependency order: an extension shuts down before the
            extensions it depends on.

            An extension whose shutdown() raises is logged with its name,
            recorded as an error of the extension and reported through the
            ``on_extension_error`` hook, and the remaining extensions are
            still shut down: every extension gets its shutdown. Once an
            extension has been shut down its hook callbacks are suspended,
            so nothing calls into it any more.

            ``ConfigurationError`` and ``SemanticError`` are not caught.

            :returns: The names of the extensions whose shutdown() raised.
        """
        failed_names: List[str] = []

        started_names = self.initialized_names()

        for ext_name in reversed(started_names):
            extension = self._extensions[ext_name]

            try:
                extension.shutdown()
            except Exception as err:
                tb_str = traceback.format_exc()
                logger.error(
                    "Extension '%s' failed during shutdown: %s\n%s",
                    ext_name, err, tb_str
                )
                self.record_error(ext_name)
                self._fire_on_extension_error(ext_name, "shutdown", err, tb_str)
                failed_names.append(ext_name)

            self._hook_manager.suspend_extension(ext_name)

        return failed_names

    def enable(self, name: str) -> None:
        """
            Enable a registered extension.

            Checks that all required dependencies are satisfied (registered
            and in ACTIVE or INITIALIZED state), then calls the extension's
            activate() method and updates the state to ACTIVE.

            :param name: The extension name.

            :raises: ExtensionNotFoundError, ExtensionDependencyError
        """
        if name not in self._extensions:
            raise ExtensionNotFoundError(name)

        extension = self._extensions[name]

        # Check that all required dependencies are satisfied
        unsatisfied_deps = []
        for dep_name in extension.dependencies:
            if dep_name not in self._extensions:
                unsatisfied_deps.append(dep_name)
            else:
                dep_state = self._extension_states.get(dep_name, ExtensionState.UNKNOWN)
                if dep_state not in (ExtensionState.ACTIVE, ExtensionState.INITIALIZED):
                    unsatisfied_deps.append(dep_name)

        if len(unsatisfied_deps) > 0:
            dep_list = ", ".join(unsatisfied_deps)
            errmsg = "Cannot enable extension '{}': unsatisfied dependencies: {}".format(
                name, dep_list
            )
            raise ExtensionDependencyError(
                message=errmsg,
                extension_name=name,
                missing_deps=unsatisfied_deps
            )

        try:
            extension.activate()
            self._extension_states[name] = ExtensionState.ACTIVE
            # The hook callbacks of the extension run (again)
            self._hook_manager.resume_extension(name)
        except Exception as err:
            tb_str = traceback.format_exc()
            logger.error(
                "Extension '%s' failed during activation: %s\n%s",
                name, err, tb_str
            )
            self._extension_states[name] = ExtensionState.ERROR
            self.record_error(name)
            self._fire_on_extension_error(name, "activate", err, tb_str)

        return

    def disable(self, name: str) -> None:
        """
            Disable an active extension.

            Calls the extension's deactivate() method and updates the
            state to DISABLED. The hook callbacks the extension registered
            stop running; they stay registered and run again when the
            extension is enabled.

            :param name: The extension name.

            :raises: ExtensionNotFoundError
        """
        if name not in self._extensions:
            raise ExtensionNotFoundError(name)

        extension = self._extensions[name]

        # Whatever deactivate() does, a disabled extension's hooks do not
        # run; disabling it is a deliberate decision, so a quarantined
        # extension stops failing closed.
        self._hook_manager.suspend_extension(name)
        self._hook_manager.clear_quarantine(name)

        try:
            extension.deactivate()
            self._extension_states[name] = ExtensionState.DISABLED
        except Exception as err:
            tb_str = traceback.format_exc()
            logger.error(
                "Extension '%s' failed during deactivation: %s\n%s",
                name, err, tb_str
            )
            self._extension_states[name] = ExtensionState.ERROR
            self.record_error(name)
            self._fire_on_extension_error(name, "deactivate", err, tb_str)

        return

    def get_state(self, name: str) -> ExtensionState:
        """
            Get the state of an extension.

            :param name: The extension name.

            :returns: The extension state, or UNKNOWN if not found.
        """
        rtnval = self._extension_states.get(name, ExtensionState.UNKNOWN)
        return rtnval

    def query_by_capability(self, capability: str) -> List['Extension']:
        """
            Query extensions that provide a specific capability.

            Searches through registered extension points to find
            extensions that provide the specified capability name.

            :param capability: The capability name to search for.

            :returns: A list of extensions providing the capability.
        """
        result = []

        for ext_name, extension in self._extensions.items():
            # Check if the extension has extension_points attribute
            # that declares provided capabilities
            ext_points = getattr(extension, 'extension_points', None)
            if ext_points is not None:
                if isinstance(ext_points, (list, tuple)):
                    if capability in ext_points:
                        result.append(extension)
                elif isinstance(ext_points, dict):
                    if capability in ext_points:
                        result.append(extension)

        return result

    def reload(self, name: str) -> None:
        """
            Hot-reload an extension.

            Calls deactivate() on the extension, reloads the module
            containing the extension class, and replaces the extension with
            a fresh instance of the class from the reloaded module: the old
            instance's hook callbacks are unregistered, the new instance is
            initialized with a new context (and the manifest of the old
            one), registered under the same name and activated. The old
            instance is not used again.

            A failure in any step is logged and leaves the extension in the
            ERROR state. The class must be reachable by its qualified name
            in the reloaded module, and the new instance must keep the
            extension's name.

            :param name: The extension name.

            :raises: ExtensionNotFoundError
        """
        if name not in self._extensions:
            raise ExtensionNotFoundError(name)

        extension = self._extensions[name]

        # The extension's hooks do not run while it is being reloaded
        self._hook_manager.suspend_extension(name)

        # Step 1: Deactivate
        try:
            extension.deactivate()
            self._extension_states[name] = ExtensionState.DISABLED
        except Exception as err:
            tb_str = traceback.format_exc()
            logger.error(
                "Extension '%s' failed during deactivation in reload: %s\n%s",
                name, err, tb_str
            )
            self._extension_states[name] = ExtensionState.ERROR
            return

        # Step 2: Reload the module and create a fresh instance of the
        # extension class from it
        ext_class = type(extension)
        try:
            module = importlib.import_module(ext_class.__module__)
            module = importlib.reload(module)

            reloaded_class: Any = module
            for attr_name in ext_class.__qualname__.split("."):
                reloaded_class = getattr(reloaded_class, attr_name)

            new_extension = reloaded_class()
            manifest = getattr(extension, '_manifest', None)
            if manifest is not None:
                new_extension.attach_manifest(manifest)
        except Exception as err:
            tb_str = traceback.format_exc()
            logger.error(
                "Extension '%s' failed during module reload: %s\n%s",
                name, err, tb_str
            )
            self._extension_states[name] = ExtensionState.ERROR
            return

        if new_extension.name != name:
            logger.error(
                "Extension '%s' failed during module reload: the reloaded class '%s' is named '%s'",
                name, ext_class.__qualname__, new_extension.name
            )
            self._extension_states[name] = ExtensionState.ERROR
            return

        # Step 3: Replace the old instance: drop its hook callbacks and
        # initialize the new instance with a fresh context
        self._hook_manager.unregister_extension(name)
        self._extensions[name] = new_extension
        extension = new_extension

        context = self._create_context(name, extension)
        self._contexts[name] = context
        try:
            extension.initialize(context)
            self._extension_states[name] = ExtensionState.INITIALIZED
        except Exception as err:
            tb_str = traceback.format_exc()
            logger.error(
                "Extension '%s' failed during initialization in reload: %s\n%s",
                name, err, tb_str
            )
            self._extension_states[name] = ExtensionState.ERROR
            return
        finally:
            context.freeze()

        # Step 4: Activate
        try:
            extension.activate()
            self._extension_states[name] = ExtensionState.ACTIVE
            self._hook_manager.resume_extension(name)
        except Exception as err:
            tb_str = traceback.format_exc()
            logger.error(
                "Extension '%s' failed during activation in reload: %s\n%s",
                name, err, tb_str
            )
            self._extension_states[name] = ExtensionState.ERROR

        return

    def record_error(self, name: str) -> None:
        """
            Record an error for an extension and quarantine if threshold exceeded.

            Increments the error count for the named extension. If the
            errors within the error window reach the configured threshold,
            the extension is quarantined: its state is set to QUARANTINED,
            its hook callbacks stop running, and its request-gating
            callbacks fail closed.

            :param name: The extension name.
        """
        if name not in self._error_counts:
            self._error_counts[name] = 0

        self._error_counts[name] = self._error_counts[name] + 1

        now = time.monotonic()
        error_times = self._error_times.get(name)
        if error_times is None:
            error_times = deque()
            self._error_times[name] = error_times
        error_times.append(now)

        if self._error_window_seconds is not None:
            window_start = now - self._error_window_seconds
            while len(error_times) > 0 and error_times[0] < window_start:
                error_times.popleft()

        # Only the newest threshold entries are ever needed.
        while len(error_times) > self._error_threshold:
            error_times.popleft()

        current_count = len(error_times)

        if current_count >= self._error_threshold:
            self._extension_states[name] = ExtensionState.QUARANTINED
            self._hook_manager.quarantine_extension(name)
            logger.warning(
                "Extension '%s' has been quarantined after %d errors (threshold: %d, window: %s seconds)",
                name, current_count, self._error_threshold, self._error_window_seconds
            )

        return

    def _record_hook_error(
        self,
        extension_name: str,
        hook_name: str,
        exception: Exception,
        stack_trace: str
    ) -> None:
        """
            Record the failure of a hook callback against its extension.

            The HookManager calls this for every callback that raises, so a
            hook that keeps failing quarantines its extension like any other
            repeated error. The on_extension_error hook is told about the
            failure, except when the failing callback is itself an
            on_extension_error callback.

            :param extension_name: The extension the callback was registered
                for, or the manager's label for a callback without one.
            :param hook_name: The hook that was being executed.
            :param exception: The exception the callback raised.
            :param stack_trace: The formatted stack trace string.
        """
        if extension_name not in self._extensions:
            return

        self.record_error(extension_name)

        if hook_name != "on_extension_error":
            self._fire_on_extension_error(extension_name, hook_name, exception, stack_trace)

        return

    def _fire_on_extension_error(
        self,
        extension_name: str,
        hook_name: str,
        exception: Exception,
        stack_trace: str
    ) -> None:
        """
            Fire the on_extension_error hook with error information.

            Creates an ExtensionErrorInfo and executes the
            on_extension_error hook so that other extensions can
            observe and react to extension errors.

            :param extension_name: The name of the extension that errored.
            :param hook_name: The hook or lifecycle phase where the error occurred.
            :param exception: The exception that was raised.
            :param stack_trace: The formatted stack trace string.
        """
        error_info = ExtensionErrorInfo(
            extension_name=extension_name,
            hook_name=hook_name,
            exception=exception,
            timestamp=datetime.now(timezone.utc),
            stack_trace=stack_trace
        )

        try:
            self._hook_manager.execute("on_extension_error", error_info)
        except Exception as err:
            logger.error(
                "Error while firing on_extension_error hook for '%s': %s",
                extension_name, err
            )

        return

    @property
    def safe_mode(self) -> bool:
        """
            Get the safe mode flag.

            :returns: True if safe mode is enabled.
        """
        rtnval = self._safe_mode
        return rtnval

    def get_error_count(self, name: str) -> int:
        """
            Get the error count for an extension.

            :param name: The extension name.

            :returns: The number of errors recorded for the extension.
        """
        rtnval = self._error_counts.get(name, 0)
        return rtnval

    @property
    def hook_manager(self) -> HookManager:
        """
            Get the hook manager for this registry.

            :returns: The HookManager instance.
        """
        rtnval = self._hook_manager
        return rtnval

    def register_extension_point(self, definition: ExtensionPointDefinition) -> None:
        """
            Register an extension point definition.

            Adds the extension point definition to the registry so that
            contributions can be made to it via contribute_to().

            :param definition: The extension point definition to register.
        """
        self._extension_points[definition.name] = definition

        if definition.name not in self._contributions:
            self._contributions[definition.name] = []

        return

    def contribute_to(self, point_name: str, contribution: Any) -> None:
        """
            Add a contribution to an extension point.

            Validates that the contribution implements the required interface
            if one is defined for the extension point. If the extension point
            does not exist, raises ExtensionPointError. If the contribution
            does not implement the required interface, raises ExtensionPointError.

            :param point_name: The name of the extension point to contribute to.
            :param contribution: The contribution to add.

            :raises: ExtensionPointError
        """
        if point_name not in self._extension_points:
            errmsg = "Extension point '{}' is not registered".format(point_name)
            raise ExtensionPointError(message=errmsg, point_name=point_name)

        definition = self._extension_points[point_name]

        # Validate interface implementation
        required_interface = definition.interface
        if required_interface is not None:
            if not isinstance(contribution, required_interface):
                errmsg = (
                    "Contribution to extension point '{}' does not implement "
                    "the required interface '{}'".format(
                        point_name, required_interface.__name__
                    )
                )
                raise ExtensionPointError(message=errmsg, point_name=point_name)

        if point_name not in self._contributions:
            self._contributions[point_name] = []

        self._contributions[point_name].append(contribution)

        return

    def get_contributions(self, point_name: str) -> List[Any]:
        """
            Return all contributions for an extension point.

            :param point_name: The name of the extension point.

            :returns: A list of all contributions for the extension point.
        """
        rtnval = list(self._contributions.get(point_name, []))
        return rtnval

