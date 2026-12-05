"""
    Unit tests for the OpenAPI specification caching module.

    This module tests the :class:`SpecificationCache` and
    :class:`CachedOpenAPIGenerator` classes.

    **Validates: Requirements 12.1, 12.2, 12.3, 12.4, 12.5, 12.6**
"""

import time

from ccai.testbase.mocking import Mock

from ccai.webworks.openapi.cache import (
    CachedOpenAPIGenerator,
    SpecificationCache,
)
from ccai.webworks.openapi.configuration import OpenAPIInfo


# =============================================================================
# Helper Functions
# =============================================================================

class _HandlerStub:
    """
        A simple stub that provides a __name__ attribute for mock handlers.
    """

    def __init__(self, name):
        self.__name__ = name

    def __call__(self):
        pass


def _create_mock_constraints(access_policy=None):
    """
        Create a mock EndpointConstraints object.
    """
    mock_constraints = Mock()
    mock_constraints.configure(recursive=True)
    ctx = mock_constraints.mock_context()
    ctx.set_attribute("access_policy", access_policy)
    return mock_constraints


def _create_mock_descriptor(
    handler_name="test_handler",
    path="/test",
    methods=None,
    tags=None,
    doc=None,
    extras=None,
    constraints=None,
):
    """
        Create a mock EndpointDescriptor with the given attributes.
    """
    mock = Mock()
    mock.configure(recursive=True)
    ctx = mock.mock_context()

    handler = _HandlerStub(handler_name)

    ctx.set_attribute("handler", handler)
    ctx.set_attribute("module", "test_module")
    ctx.set_attribute("path", path)
    ctx.set_attribute("leaf", None)
    ctx.set_attribute("methods", methods or ["GET"])
    ctx.set_attribute("tags", tags or [])
    ctx.set_attribute("doc", doc)
    resolved_extras = extras or {}
    if "endpoint_type" not in resolved_extras:
        resolved_extras = dict(resolved_extras)
        resolved_extras["endpoint_type"] = "rest"
    ctx.set_attribute("extras", resolved_extras)
    ctx.set_attribute("constraints", constraints or _create_mock_constraints())
    ctx.set_attribute("version", None)

    return mock


def _create_mock_registry(descriptors):
    """
        Create a mock EndpointRegistry that returns the given descriptors.
    """
    mock_registry = Mock()
    mock_registry.configure(recursive=True)
    mock_registry.mock_context().mock_method("collect", return_value=descriptors)
    return mock_registry


def _create_default_info():
    """
        Create a default OpenAPIInfo for testing.
    """
    return OpenAPIInfo(title="Test API", version="1.0.0")


def _cached_entry(generator):
    """
        Return the specification object a CachedOpenAPIGenerator holds in
        its cache. generate() hands out copies (MYT-839), so a test sees
        whether the specification was rebuilt by whether this entry was
        replaced.
    """
    rtnval = generator._spec_cache._cache
    return rtnval


def _create_sample_spec():
    """
        Create a sample specification dictionary for cache testing.
    """
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "Test API", "version": "1.0.0"},
        "paths": {},
    }
    return spec


# =============================================================================
# SpecificationCache Tests
# =============================================================================

def test_cache_get_returns_none_when_empty():
    """
        Verify that get() returns None when no specification has been cached.
    """
    cache = SpecificationCache()
    result = cache.get()

    if result is not None:
        errmsg = f"Expected None from empty cache, got {type(result)}"
        raise AssertionError(errmsg)

    return


def test_cache_set_and_get_returns_spec():
    """
        Verify that a cached specification can be retrieved.
    """
    cache = SpecificationCache()
    spec = _create_sample_spec()

    cache.set(spec)
    result = cache.get()

    if result is None:
        errmsg = "Expected cached spec, got None"
        raise AssertionError(errmsg)

    if result != spec:
        errmsg = f"Cached spec does not match original. Got: {result}"
        raise AssertionError(errmsg)

    return


def test_cache_invalidate_clears_cache():
    """
        Verify that invalidate() clears the cached specification.
    """
    cache = SpecificationCache()
    spec = _create_sample_spec()

    cache.set(spec)
    cache.invalidate()
    result = cache.get()

    if result is not None:
        errmsg = f"Expected None after invalidation, got {type(result)}"
        raise AssertionError(errmsg)

    return


def test_cache_ttl_returns_spec_before_expiry():
    """
        Verify that a cached spec is returned when TTL has not expired.
    """
    cache = SpecificationCache(ttl=10)
    spec = _create_sample_spec()

    cache.set(spec)
    result = cache.get()

    if result is None:
        errmsg = "Expected cached spec before TTL expiry, got None"
        raise AssertionError(errmsg)

    if result != spec:
        errmsg = "Cached spec does not match original before TTL expiry"
        raise AssertionError(errmsg)

    return


def test_cache_ttl_returns_none_after_expiry():
    """
        Verify that get() returns None after the TTL has expired.
    """
    cache = SpecificationCache(ttl=1)
    spec = _create_sample_spec()

    cache.set(spec)

    # Wait for the TTL to expire
    time.sleep(1.1)

    result = cache.get()

    if result is not None:
        errmsg = "Expected None after TTL expiry, got spec"
        raise AssertionError(errmsg)

    return


def test_cache_production_mode_never_expires():
    """
        Verify that in production mode the cache never expires regardless
        of TTL.
    """
    cache = SpecificationCache(ttl=1, production_mode=True)
    spec = _create_sample_spec()

    cache.set(spec)

    # Wait longer than the TTL
    time.sleep(1.1)

    result = cache.get()

    if result is None:
        errmsg = "Expected cached spec in production mode, got None"
        raise AssertionError(errmsg)

    if result != spec:
        errmsg = "Cached spec does not match original in production mode"
        raise AssertionError(errmsg)

    return


def test_cache_no_ttl_does_not_expire():
    """
        Verify that when no TTL is set the cache does not expire on its own.
    """
    cache = SpecificationCache(ttl=None)
    spec = _create_sample_spec()

    cache.set(spec)
    result = cache.get()

    if result is None:
        errmsg = "Expected cached spec with no TTL, got None"
        raise AssertionError(errmsg)

    return


def test_cache_invalidate_resets_timestamp():
    """
        Verify that invalidate() clears both the cache and the timestamp.
    """
    cache = SpecificationCache(ttl=10)
    spec = _create_sample_spec()

    cache.set(spec)
    cache.invalidate()

    if cache._cache is not None:
        errmsg = "Expected _cache to be None after invalidation"
        raise AssertionError(errmsg)

    if cache._cache_time is not None:
        errmsg = "Expected _cache_time to be None after invalidation"
        raise AssertionError(errmsg)

    return


# =============================================================================
# CachedOpenAPIGenerator Tests
# =============================================================================

def test_cached_generator_returns_spec():
    """
        Verify that the cached generator produces a valid specification.
    """
    desc = _create_mock_descriptor(
        handler_name="get_items",
        path="/items",
        methods=["GET"],
        tags=["items"],
    )
    registry = _create_mock_registry([desc])
    info = _create_default_info()

    generator = CachedOpenAPIGenerator(
        registry=registry,
        info=info,
    )

    spec = generator.generate()

    if "openapi" not in spec:
        errmsg = "Generated spec missing 'openapi' key"
        raise AssertionError(errmsg)

    if spec["openapi"] != "3.0.3":
        errmsg = f"Expected openapi 3.0.3, got {spec['openapi']}"
        raise AssertionError(errmsg)

    return


def test_cached_generator_returns_cached_on_second_call():
    """
        Verify that the second call to generate() returns the cached spec
        without regenerating.
    """
    desc = _create_mock_descriptor(
        handler_name="get_items",
        path="/items",
        methods=["GET"],
        tags=["items"],
    )
    registry = _create_mock_registry([desc])
    info = _create_default_info()

    generator = CachedOpenAPIGenerator(
        registry=registry,
        info=info,
    )

    spec_1 = generator.generate()
    entry_1 = _cached_entry(generator)
    spec_2 = generator.generate()

    if _cached_entry(generator) is not entry_1:
        errmsg = "Expected the second generate() to be served from the cache"
        raise AssertionError(errmsg)

    if spec_1 != spec_2:
        errmsg = "Expected equal specifications from the cached generate()"
        raise AssertionError(errmsg)

    if spec_1 is spec_2:
        errmsg = "Expected each generate() to return its own copy (MYT-839)"
        raise AssertionError(errmsg)

    return


def test_cached_generator_refresh_invalidates_cache():
    """
        Verify that refresh() invalidates the cache so the next generate()
        rebuilds the specification.
    """
    desc = _create_mock_descriptor(
        handler_name="get_items",
        path="/items",
        methods=["GET"],
        tags=["items"],
    )
    registry = _create_mock_registry([desc])
    info = _create_default_info()

    generator = CachedOpenAPIGenerator(
        registry=registry,
        info=info,
    )

    spec_1 = generator.generate()
    entry_1 = _cached_entry(generator)
    generator.refresh()
    spec_2 = generator.generate()

    if _cached_entry(generator) is entry_1:
        errmsg = "Expected the specification to be rebuilt after refresh()"
        raise AssertionError(errmsg)

    if spec_1 != spec_2:
        errmsg = "Expected equivalent specs after refresh with same registry"
        raise AssertionError(errmsg)

    return


def test_cached_generator_production_mode():
    """
        Verify that production mode caching works through the generator.
    """
    desc = _create_mock_descriptor(
        handler_name="get_items",
        path="/items",
        methods=["GET"],
        tags=["items"],
    )
    registry = _create_mock_registry([desc])
    info = _create_default_info()

    generator = CachedOpenAPIGenerator(
        registry=registry,
        info=info,
        cache_ttl=1,
        production_mode=True,
    )

    spec_1 = generator.generate()
    entry_1 = _cached_entry(generator)

    # Wait longer than TTL
    time.sleep(1.1)

    spec_2 = generator.generate()

    if _cached_entry(generator) is not entry_1:
        errmsg = "Expected the cached specification to be kept in production mode after TTL"
        raise AssertionError(errmsg)

    if spec_1 != spec_2:
        errmsg = "Expected an equal specification in production mode after TTL"
        raise AssertionError(errmsg)

    return


def test_cached_generator_auto_invalidates_on_registry_change():
    """
        Verify that in development mode the cache is automatically
        invalidated when the endpoint registry changes.
    """
    desc_1 = _create_mock_descriptor(
        handler_name="get_items",
        path="/items",
        methods=["GET"],
        tags=["items"],
    )

    # Start with one descriptor
    descriptors = [desc_1]
    registry = Mock()
    registry.configure(recursive=True)

    def collect_side_effect():
        return list(descriptors)

    registry.mock_context().mock_method("collect", side_effect=collect_side_effect)

    info = _create_default_info()

    generator = CachedOpenAPIGenerator(
        registry=registry,
        info=info,
        production_mode=False,
    )

    generator.generate()
    entry_1 = _cached_entry(generator)

    # Add a second descriptor to simulate a registry change
    desc_2 = _create_mock_descriptor(
        handler_name="get_users",
        path="/users",
        methods=["GET"],
        tags=["users"],
    )
    descriptors.append(desc_2)

    spec_2 = generator.generate()

    # The cache should have been invalidated due to the registry change
    if _cached_entry(generator) is entry_1:
        errmsg = "Expected the specification to be rebuilt after a registry change"
        raise AssertionError(errmsg)

    if sorted(spec_2["paths"]) != ["/items", "/users"]:
        errmsg = f"Expected paths ['/items', '/users'] after the change, got {sorted(spec_2['paths'])}"
        raise AssertionError(errmsg)

    return


def test_cached_generator_no_invalidation_in_production_mode():
    """
        Verify that in production mode the cache is NOT invalidated when
        the endpoint registry changes.
    """
    desc_1 = _create_mock_descriptor(
        handler_name="get_items",
        path="/items",
        methods=["GET"],
        tags=["items"],
    )

    descriptors = [desc_1]
    registry = Mock()
    registry.configure(recursive=True)

    def collect_side_effect():
        return list(descriptors)

    registry.mock_context().mock_method("collect", side_effect=collect_side_effect)

    info = _create_default_info()

    generator = CachedOpenAPIGenerator(
        registry=registry,
        info=info,
        production_mode=True,
    )

    spec_1 = generator.generate()
    entry_1 = _cached_entry(generator)

    # Add a second descriptor
    desc_2 = _create_mock_descriptor(
        handler_name="get_users",
        path="/users",
        methods=["GET"],
        tags=["users"],
    )
    descriptors.append(desc_2)

    spec_2 = generator.generate()

    # In production mode the cache should NOT be invalidated
    if _cached_entry(generator) is not entry_1:
        errmsg = (
            "Expected the cached specification to be kept in production mode "
            "despite registry change"
        )
        raise AssertionError(errmsg)

    if spec_1 != spec_2:
        errmsg = "Expected an equal specification in production mode despite registry change"
        raise AssertionError(errmsg)

    return


def test_cached_generator_with_ttl():
    """
        Verify that the cached generator respects TTL in development mode.
    """
    desc = _create_mock_descriptor(
        handler_name="get_items",
        path="/items",
        methods=["GET"],
        tags=["items"],
    )
    registry = _create_mock_registry([desc])
    info = _create_default_info()

    generator = CachedOpenAPIGenerator(
        registry=registry,
        info=info,
        cache_ttl=1,
        production_mode=False,
    )

    generator.generate()
    entry_1 = _cached_entry(generator)

    # Wait for TTL to expire
    time.sleep(1.1)

    generator.generate()

    if _cached_entry(generator) is entry_1:
        errmsg = "Expected the specification to be rebuilt after TTL expiry"
        raise AssertionError(errmsg)

    return


# =============================================================================
# refresh() reaches the generator's own cache
# =============================================================================

def test_cached_generator_refresh_rebuilds_after_a_descriptor_is_edited_in_place():
    """
        Verify that refresh() makes the next generate() rebuild the
        specification even when the set of endpoints is unchanged, so a
        change made to a registered descriptor is picked up.
    """
    from ccai.webworks.endpoints.descriptor import EndpointDescriptor
    from ccai.webworks.endpoints.doc import Doc
    from ccai.webworks.endpoints.registry import EndpointRegistry

    def get_status(request):
        return {}

    descriptor = EndpointDescriptor(
        handler=get_status,
        module=__name__,
        path="/status",
        methods=["GET"],
        doc=Doc(summary="Before"),
        extras={"endpoint_type": "rest"},
    )
    registry = EndpointRegistry()
    registry.register(descriptor)

    generator = CachedOpenAPIGenerator(registry=registry, info=OpenAPIInfo(title="Cached API", version="1.0.0"))

    first = generator.generate()
    descriptor.doc = Doc(summary="After")
    generator.refresh()
    second = generator.generate()

    if first["paths"]["/status"]["get"]["summary"] != "Before":
        raise AssertionError("Expected the first specification to carry the original summary")

    if second["paths"]["/status"]["get"]["summary"] != "After":
        errmsg = f"Expected the rebuilt specification to carry the new summary, got {second['paths']['/status']['get']['summary']!r}"
        raise AssertionError(errmsg)

    return


# =============================================================================
# Change detection (MYT-839)
# =============================================================================

class _MutableRegistry:
    """
        A registry whose descriptors a test can replace.
    """

    def __init__(self, descriptors):
        self.descriptors = descriptors
        return

    def collect(self, *args, **kwargs):
        rtnval = list(self.descriptors)
        return rtnval


def test_cached_generator_sees_replaced_route():
    """
        MYT-839: a route replaced by another (same endpoint count) is seen
        by the development-mode cache.
    """
    registry = _MutableRegistry([_create_mock_descriptor(handler_name="handler_a", path="/a")])
    generator = CachedOpenAPIGenerator(registry=registry, info=_create_default_info())
    generator.generate()

    registry.descriptors = [_create_mock_descriptor(handler_name="handler_b", path="/b")]
    paths = sorted(generator.generate()["paths"])

    if paths != ["/b"]:
        errmsg = f"Cached spec still lists {paths} after /a was replaced by /b"
        raise AssertionError(errmsg)

    return


def test_cached_generator_result_edit_does_not_change_cache():
    """
        MYT-839: editing the specification generate() returned does not
        change what later calls return.
    """
    registry = _MutableRegistry([_create_mock_descriptor(handler_name="handler_a", path="/a")])
    generator = CachedOpenAPIGenerator(registry=registry, info=_create_default_info())

    first = generator.generate()
    first["paths"]["/injected"] = {}
    first["info"]["title"] = "Edited"

    second = generator.generate()
    second["paths"].pop("/a")

    third = generator.generate()

    if sorted(third["paths"]) != ["/a"]:
        errmsg = f"Edits to returned specifications leaked into the cache: paths {sorted(third['paths'])}"
        raise AssertionError(errmsg)

    if third["info"]["title"] != "Test API":
        errmsg = f"Edits to returned specifications leaked into the cache: title {third['info']['title']!r}"
        raise AssertionError(errmsg)

    return


def test_cached_generator_production_mode_returns_copies():
    """
        MYT-839: the production-mode cache hands out copies as well.
    """
    registry = _MutableRegistry([_create_mock_descriptor(handler_name="handler_a", path="/a")])
    generator = CachedOpenAPIGenerator(registry=registry, info=_create_default_info(), production_mode=True)

    first = generator.generate()
    first["paths"].clear()

    second = generator.generate()

    if sorted(second["paths"]) != ["/a"]:
        errmsg = f"Expected the cached specification unchanged, got paths {sorted(second['paths'])}"
        raise AssertionError(errmsg)

    return
