"""
.. module:: errors
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Error handling and security features for authentication.

.. moduleauthor:: Code Craft AI LLC

This module provides error handling classes and security features for the
authentication system including error sanitization, rate limiting, and
account lockout policies.
"""

__author__ = "Code Craft AI LLC"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any, Dict, List, Optional, Pattern, Set, Tuple


# =============================================================================
# Authentication Error Classes
# =============================================================================

class AuthenticationError(Exception):
    """
        Base exception for authentication errors.
        
        This exception provides a safe way to represent authentication
        errors without leaking sensitive information. The error_code
        and safe_message are suitable for external responses, while
        internal_message can contain more detail for logging.
        
        :param error_code: A short error code identifier (e.g., "invalid_credentials").
        :param safe_message: A message safe to return to clients.
        :param internal_message: Detailed message for internal logging (not exposed).
        :param status_code: HTTP status code to return (default 401).
    """
    
    def __init__(
        self,
        error_code: str,
        safe_message: str,
        internal_message: Optional[str] = None,
        status_code: int = 401
    ):
        super().__init__(safe_message)
        self._error_code = error_code
        self._safe_message = safe_message
        self._internal_message = internal_message or safe_message
        self._status_code = status_code
    
    @property
    def error_code(self) -> str:
        """
            Get the error code identifier.
            
            :returns: The error code string.
        """
        return self._error_code
    
    @property
    def safe_message(self) -> str:
        """
            Get the message safe for external responses.
            
            :returns: The safe message string.
        """
        return self._safe_message
    
    @property
    def internal_message(self) -> str:
        """
            Get the detailed internal message for logging.
            
            :returns: The internal message string.
        """
        return self._internal_message
    
    @property
    def status_code(self) -> int:
        """
            Get the HTTP status code.
            
            :returns: The HTTP status code.
        """
        return self._status_code
    
    def to_response_dict(self) -> Dict[str, str]:
        """
            Convert to a dictionary safe for HTTP responses.
            
            :returns: Dictionary with error and error_description keys.
        """
        return {
            "error": self._error_code,
            "error_description": self._safe_message
        }


class InternalAuthenticationError(AuthenticationError):
    """
        Exception for internal authentication system errors.
        
        This exception represents errors that occur within the authentication
        system itself (e.g., database errors, configuration issues). It
        always returns a 500 status code and a generic safe message to
        avoid leaking internal details.
    """
    
    def __init__(
        self,
        internal_message: str,
        original_exception: Optional[Exception] = None
    ):
        safe_message = "An internal error occurred during authentication"
        super().__init__(
            error_code="internal_error",
            safe_message=safe_message,
            internal_message=internal_message,
            status_code=500
        )
        self._original_exception = original_exception
    
    @property
    def original_exception(self) -> Optional[Exception]:
        """
            Get the original exception that caused this error.
            
            :returns: The original exception, if any.
        """
        return self._original_exception


class RateLimitExceededError(AuthenticationError):
    """
        Exception raised when rate limit is exceeded.
    """
    
    def __init__(
        self,
        retry_after: Optional[int] = None,
        internal_message: Optional[str] = None
    ):
        safe_message = "Too many authentication attempts"
        if retry_after:
            safe_message += f". Please retry after {retry_after} seconds"
        
        super().__init__(
            error_code="rate_limit_exceeded",
            safe_message=safe_message,
            internal_message=internal_message,
            status_code=429
        )
        self._retry_after = retry_after
    
    @property
    def retry_after(self) -> Optional[int]:
        """
            Get the number of seconds to wait before retrying.
            
            :returns: Seconds to wait, or None if not specified.
        """
        return self._retry_after


class AccountLockedError(AuthenticationError):
    """
        Exception raised when an account is locked due to too many failures.
    """
    
    def __init__(
        self,
        locked_until: Optional[datetime] = None,
        internal_message: Optional[str] = None
    ):
        safe_message = "Account is temporarily locked due to too many failed attempts"
        
        super().__init__(
            error_code="account_locked",
            safe_message=safe_message,
            internal_message=internal_message,
            status_code=403
        )
        self._locked_until = locked_until
    
    @property
    def locked_until(self) -> Optional[datetime]:
        """
            Get the datetime when the account will be unlocked.
            
            :returns: Unlock datetime, or None if not specified.
        """
        return self._locked_until


# =============================================================================
# Credential Sanitization
# =============================================================================

# Patterns for detecting sensitive data
# These patterns require an assignment operator (=, :) or quotes to avoid false positives
# on natural language text like "The token is invalid"
_SENSITIVE_PATTERNS: List[Tuple[Pattern, str]] = [
    # Authorization header (Base64 encoded credentials)
    (re.compile(r'Authorization\s*[":=]\s*["\']?Basic\s+[A-Za-z0-9+/=]+["\']?', re.IGNORECASE), 'Authorization=Basic [REDACTED]'),
    (re.compile(r'Authorization\s*[":=]\s*["\']?Bearer\s+[^\s"\']+["\']?', re.IGNORECASE), 'Authorization=Bearer [REDACTED]'),
]

# Names whose assigned value is a credential: ``name=value``,
# ``name: value`` and the JSON / quoted forms ``"name": "value"``. Longer
# names come first so ``access_token`` is matched as a whole.
_SENSITIVE_NAMES = (
    r'client_secret', r'access_token', r'refresh_token', r'id_token',
    r'api[_-]?key', r'apikey', r'session[_-]?id', r'credentials?',
    r'password', r'passwd', r'pwd', r'token', r'secret', r'nonce',
)

# The name (optionally quoted) and its assignment operator are kept; the
# value -- a double-quoted string, a single-quoted string (both may hold
# spaces) or an unquoted run up to a separator -- is replaced.
_SENSITIVE_ASSIGNMENT_PATTERN: Pattern = re.compile(
    r'(?P<prefix>(?P<quote>["\']?)(?:' + '|'.join(_SENSITIVE_NAMES) + r')(?P=quote)\s*[:=]\s*)'
    r'(?P<value>"[^"]*"|\'[^\']*\'|[^\s,}&"\']+)',
    re.IGNORECASE
)


def _redact_assignment(match: Any) -> str:
    """
        Build the replacement of one ``name=value`` match: the name and
        operator as they were, the value replaced in the same quoting.
        
        :param match: The regular expression match.
        
        :returns: The replacement text.
    """
    value = match.group('value')
    if value.startswith('"'):
        redacted = '"[REDACTED]"'
    elif value.startswith("'"):
        redacted = "'[REDACTED]'"
    else:
        redacted = '[REDACTED]'
    rtnval = match.group('prefix') + redacted
    return rtnval


def sanitize_credentials(text: str) -> str:
    """
        Sanitize a string by removing or masking sensitive credential data.
        
        This function scans the input text for patterns that may contain
        sensitive authentication data (passwords, tokens, API keys, etc.)
        and replaces them with redacted placeholders. Values in JSON form
        (``"password": "hunter2"``) and quoted values with spaces
        (``password="correct horse battery"``) are removed whole.
        
        :param text: The text to sanitize.
        
        :returns: The sanitized text with credentials redacted.
    """
    if not text:
        return text
    
    result = text
    for pattern, replacement in _SENSITIVE_PATTERNS:
        result = pattern.sub(replacement, result)
    
    result = _SENSITIVE_ASSIGNMENT_PATTERN.sub(_redact_assignment, result)
    
    return result


def _redact_all_values(value: Any) -> Any:
    """
        Redact every leaf of a value held under a sensitive key, keeping
        the shape of dicts and lists.
        
        :param value: The value.
        
        :returns: The value with every leaf replaced by ``[REDACTED]``.
    """
    if isinstance(value, dict):
        rtnval = {}
        for key, member in value.items():
            rtnval[key] = _redact_all_values(member)
        return rtnval
    
    if isinstance(value, (list, tuple)):
        rtnval = [_redact_all_values(member) for member in value]
        return rtnval
    
    return '[REDACTED]'


def _sanitize_value(value: Any, sensitive_keys: Optional[Set[str]]) -> Any:
    """
        Sanitize a value found under a key that is not sensitive.
        
        :param value: The value.
        :param sensitive_keys: Additional keys to treat as sensitive.
        
        :returns: The sanitized value.
    """
    if isinstance(value, dict):
        rtnval = sanitize_dict(value, sensitive_keys)
        return rtnval
    
    if isinstance(value, (list, tuple)):
        rtnval = [_sanitize_value(member, sensitive_keys) for member in value]
        return rtnval
    
    if isinstance(value, str):
        rtnval = sanitize_credentials(value)
        return rtnval
    
    return value


def sanitize_dict(data: Dict[str, Any], sensitive_keys: Optional[Set[str]] = None) -> Dict[str, Any]:
    """
        Sanitize a dictionary by redacting values of sensitive keys.
        
        The value of a sensitive key is redacted whatever its type; a dict
        or list held there keeps its shape with every leaf redacted. Dicts
        and lists under other keys are sanitized recursively.
        
        :param data: The dictionary to sanitize.
        :param sensitive_keys: Additional keys to treat as sensitive.
        
        :returns: A new dictionary with sensitive values redacted.
    """
    default_sensitive_keys = {
        'password', 'passwd', 'pwd', 'secret', 'token', 'access_token',
        'refresh_token', 'id_token', 'api_key', 'apikey', 'api-key',
        'client_secret', 'credentials', 'credential', 'session_id',
        'sessionid', 'nonce', 'authorization', 'auth'
    }
    
    all_sensitive_keys = default_sensitive_keys
    if sensitive_keys:
        all_sensitive_keys = all_sensitive_keys | sensitive_keys
    
    result = {}
    for key, value in data.items():
        key_lower = str(key).lower().replace('-', '_')
        if key_lower in all_sensitive_keys:
            result[key] = _redact_all_values(value)
        else:
            result[key] = _sanitize_value(value, sensitive_keys)
    
    return result


def create_safe_error_response(
    error_code: str,
    error_description: str,
    include_details: bool = False,
    details: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
        Create a safe error response dictionary.
        
        This function creates an error response that is safe to return
        to clients, ensuring no sensitive information is leaked.
        
        :param error_code: The error code identifier.
        :param error_description: The error description.
        :param include_details: Whether to include additional details.
        :param details: Additional details to include (will be sanitized).
        
        :returns: A dictionary safe for HTTP responses.
    """
    response = {
        "error": error_code,
        "error_description": sanitize_credentials(error_description)
    }
    
    if include_details and details:
        response["details"] = sanitize_dict(details)
    
    return response


# =============================================================================
# Rate Limiting
# =============================================================================

@dataclass
class RateLimitConfig:
    """
        Configuration for rate limiting.
        
        :param max_attempts: Maximum number of attempts allowed in the window.
        :param window_seconds: Time window in seconds for counting attempts.
        :param lockout_seconds: Duration of lockout after exceeding limit.
        :param max_entries: Most keys whose state is kept at a time. Keys are
                            often chosen by the client, so the state is
                            bounded: expired state is swept, and when the
                            bound is still reached the least recently
                            updated key is dropped.
    """
    max_attempts: int = 5
    window_seconds: int = 60
    lockout_seconds: int = 300
    max_entries: int = 10000


@dataclass
class RateLimitEntry:
    """
        Tracks rate limit state for a single key.
    """
    attempts: List[float] = field(default_factory=list)
    locked_until: Optional[float] = None


class RateLimiter:
    """
        Rate limiter for authentication attempts.
        
        This class tracks authentication attempts by key (e.g., IP address,
        username) and enforces configurable rate limits. When the limit
        is exceeded, subsequent attempts are blocked for a lockout period.
        
        Example usage::
        
            limiter = RateLimiter(RateLimitConfig(max_attempts=5, window_seconds=60))
            
            # Check if attempt is allowed
            if not limiter.is_allowed("192.168.1.1"):
                raise RateLimitExceededError()
            
            # Record a failed attempt
            limiter.record_attempt("192.168.1.1", success=False)
    """
    
    def __init__(self, config: Optional[RateLimitConfig] = None):
        """
            Initialize the rate limiter.
            
            :param config: Rate limit configuration. Uses defaults if None.
        """
        self._config = config or RateLimitConfig()
        # Only keys with recorded failures have an entry; lookups never
        # create one, and the map is bounded (config.max_entries).
        self._entries: Dict[str, RateLimitEntry] = OrderedDict()
        self._lock = Lock()
    
    @property
    def config(self) -> RateLimitConfig:
        """
            Get the rate limit configuration.
            
            :returns: The RateLimitConfig instance.
        """
        return self._config
    
    def is_allowed(self, key: str) -> bool:
        """
            Check if an authentication attempt is allowed for the given key.
            
            :param key: The rate limit key (e.g., IP address, username).
            
            :returns: True if the attempt is allowed, False otherwise.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return self._config.max_attempts > 0
            
            now = time.time()
            
            # Check if currently locked out
            if entry.locked_until is not None:
                if now < entry.locked_until:
                    return False
                else:
                    # Lockout expired, reset
                    entry.locked_until = None
                    entry.attempts = []
            
            # Clean up old attempts outside the window
            window_start = now - self._config.window_seconds
            entry.attempts = [t for t in entry.attempts if t > window_start]
            
            if len(entry.attempts) == 0 and entry.locked_until is None:
                del self._entries[key]
            
            # Check if under the limit
            return len(entry.attempts) < self._config.max_attempts
    
    def record_attempt(self, key: str, success: bool = False) -> None:
        """
            Record an authentication attempt.
            
            :param key: The rate limit key.
            :param success: Whether the attempt was successful.
        """
        with self._lock:
            now = time.time()
            
            if success:
                # Successful attempt resets the counter
                self._entries.pop(key, None)
            else:
                entry = self._entries.get(key)
                if entry is None:
                    self._make_room(now)
                    entry = RateLimitEntry()
                    self._entries[key] = entry
                else:
                    self._entries.move_to_end(key)
                
                # Record failed attempt
                entry.attempts.append(now)
                
                # Clean up old attempts
                window_start = now - self._config.window_seconds
                entry.attempts = [t for t in entry.attempts if t > window_start]
                
                # Check if limit exceeded
                if len(entry.attempts) >= self._config.max_attempts:
                    entry.locked_until = now + self._config.lockout_seconds
    
    def get_remaining_attempts(self, key: str) -> int:
        """
            Get the number of remaining attempts for a key.
            
            :param key: The rate limit key.
            
            :returns: Number of remaining attempts, or 0 if locked out.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return self._config.max_attempts
            
            now = time.time()
            
            # Check if locked out
            if entry.locked_until is not None and now < entry.locked_until:
                return 0
            
            # Clean up old attempts
            window_start = now - self._config.window_seconds
            current_attempts = len([t for t in entry.attempts if t > window_start])
            
            return max(0, self._config.max_attempts - current_attempts)
    
    def get_retry_after(self, key: str) -> Optional[int]:
        """
            Get the number of seconds until the key can retry.
            
            :param key: The rate limit key.
            
            :returns: Seconds until retry is allowed, or None if not locked.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            
            now = time.time()
            
            if entry.locked_until is not None and now < entry.locked_until:
                return int(entry.locked_until - now) + 1
            
            return None
    
    def reset(self, key: str) -> None:
        """
            Reset the rate limit state for a key.
            
            :param key: The rate limit key to reset.
        """
        with self._lock:
            if key in self._entries:
                del self._entries[key]
    
    def clear_all(self) -> None:
        """
            Clear all rate limit state.
        """
        with self._lock:
            self._entries.clear()
    
    def _make_room(self, now: float) -> None:
        """
            Make room for one more entry: drop expired state, then, if the
            bound is still reached, the least recently updated entries.
            Called with the lock held.
            
            :param now: The current time.
        """
        if len(self._entries) < self._config.max_entries:
            return
        
        window_start = now - self._config.window_seconds
        expired_keys = []
        for entry_key, entry in self._entries.items():
            is_locked = entry.locked_until is not None and now < entry.locked_until
            has_recent = False
            for attempt_time in entry.attempts:
                if attempt_time > window_start:
                    has_recent = True
                    break
            if is_locked is False and has_recent is False:
                expired_keys.append(entry_key)
        for entry_key in expired_keys:
            del self._entries[entry_key]
        
        while len(self._entries) >= max(1, self._config.max_entries):
            self._entries.popitem(last=False)
        
        return


# =============================================================================
# Account Lockout Policy
# =============================================================================

@dataclass
class LockoutConfig:
    """
        Configuration for account lockout policy.
        
        :param max_failures: Maximum failures before lockout.
        :param lockout_duration_seconds: Duration of lockout in seconds.
        :param reset_after_seconds: Reset failure count after this many seconds of no failures.
        :param max_entries: Most accounts whose state is kept at a time.
                            Account names are chosen by the client, so the
                            state is bounded: expired state is swept, and
                            when the bound is still reached the least
                            recently updated unlocked account is dropped.
    """
    max_failures: int = 5
    lockout_duration_seconds: int = 900  # 15 minutes
    reset_after_seconds: int = 3600  # 1 hour
    max_entries: int = 10000


@dataclass
class AccountLockoutEntry:
    """
        Tracks lockout state for a single account.
    """
    failure_count: int = 0
    last_failure: Optional[float] = None
    locked_until: Optional[float] = None


class AccountLockoutPolicy:
    """
        Account lockout policy for preventing brute force attacks.
        
        This class tracks failed authentication attempts per account
        and locks accounts after too many failures. Unlike rate limiting
        which is typically per-IP, this is per-account.
        
        Example usage::
        
            policy = AccountLockoutPolicy(LockoutConfig(max_failures=5))
            
            # Check if account is locked
            if policy.is_locked("user@example.com"):
                raise AccountLockedError()
            
            # Record a failed attempt
            policy.record_failure("user@example.com")
    """
    
    def __init__(self, config: Optional[LockoutConfig] = None):
        """
            Initialize the lockout policy.
            
            :param config: Lockout configuration. Uses defaults if None.
        """
        self._config = config or LockoutConfig()
        # Only accounts with recorded failures have an entry, and the map
        # is bounded (config.max_entries).
        self._entries: Dict[str, AccountLockoutEntry] = OrderedDict()
        self._lock = Lock()
    
    @property
    def config(self) -> LockoutConfig:
        """
            Get the lockout configuration.
            
            :returns: The LockoutConfig instance.
        """
        return self._config
    
    def is_locked(self, account_id: str) -> bool:
        """
            Check if an account is currently locked.
            
            :param account_id: The account identifier.
            
            :returns: True if the account is locked, False otherwise.
        """
        with self._lock:
            entry = self._entries.get(account_id)
            if entry is None:
                return False
            
            now = time.time()
            
            # Check if lockout has expired
            if entry.locked_until is not None:
                if now < entry.locked_until:
                    return True
                else:
                    # Lockout expired, reset
                    entry.locked_until = None
                    entry.failure_count = 0
                    return False
            
            return False
    
    def record_failure(self, account_id: str) -> bool:
        """
            Record a failed authentication attempt.
            
            :param account_id: The account identifier.
            
            :returns: True if the account is now locked, False otherwise.
        """
        with self._lock:
            now = time.time()
            entry = self._entries.get(account_id)
            if entry is None:
                self._make_room(now)
                entry = AccountLockoutEntry()
                self._entries[account_id] = entry
            else:
                self._entries.move_to_end(account_id)
            
            # Check if we should reset the failure count
            if entry.last_failure is not None:
                time_since_last = now - entry.last_failure
                if time_since_last > self._config.reset_after_seconds:
                    entry.failure_count = 0
            
            entry.failure_count += 1
            entry.last_failure = now
            
            # Check if we should lock the account
            if entry.failure_count >= self._config.max_failures:
                entry.locked_until = now + self._config.lockout_duration_seconds
                return True
            
            return False
    
    def record_success(self, account_id: str) -> None:
        """
            Record a successful authentication, resetting the failure count.
            
            :param account_id: The account identifier.
        """
        with self._lock:
            self._entries.pop(account_id, None)
    
    def get_failure_count(self, account_id: str) -> int:
        """
            Get the current failure count for an account.
            
            :param account_id: The account identifier.
            
            :returns: The number of recent failures.
        """
        with self._lock:
            entry = self._entries.get(account_id)
            if entry is None:
                return 0
            return entry.failure_count
    
    def get_locked_until(self, account_id: str) -> Optional[datetime]:
        """
            Get the datetime when the account will be unlocked.
            
            :param account_id: The account identifier.
            
            :returns: Unlock datetime, or None if not locked.
        """
        with self._lock:
            entry = self._entries.get(account_id)
            if entry is None or entry.locked_until is None:
                return None
            
            now = time.time()
            if now >= entry.locked_until:
                return None
            
            return datetime.now(timezone.utc) + timedelta(seconds=entry.locked_until - now)
    
    def unlock(self, account_id: str) -> None:
        """
            Manually unlock an account.
            
            :param account_id: The account identifier.
        """
        with self._lock:
            if account_id in self._entries:
                entry = self._entries[account_id]
                entry.locked_until = None
                entry.failure_count = 0
    
    def clear_all(self) -> None:
        """
            Clear all lockout state.
        """
        with self._lock:
            self._entries.clear()
    
    def _make_room(self, now: float) -> None:
        """
            Make room for one more entry: drop the state of accounts that
            are not locked and whose failures are older than
            ``reset_after_seconds``, then, if the bound is still reached, the
            least recently updated unlocked accounts (locked accounts last).
            Called with the lock held.
            
            :param now: The current time.
        """
        if len(self._entries) < self._config.max_entries:
            return
        
        expired_ids = []
        for entry_id, entry in self._entries.items():
            is_locked = entry.locked_until is not None and now < entry.locked_until
            is_stale = entry.last_failure is None or now - entry.last_failure > self._config.reset_after_seconds
            if is_locked is False and is_stale is True:
                expired_ids.append(entry_id)
        for entry_id in expired_ids:
            del self._entries[entry_id]
        
        limit = max(1, self._config.max_entries)
        if len(self._entries) >= limit:
            unlocked_ids = []
            for entry_id, entry in self._entries.items():
                is_locked = entry.locked_until is not None and now < entry.locked_until
                if is_locked is False:
                    unlocked_ids.append(entry_id)
            for entry_id in unlocked_ids:
                if len(self._entries) < limit:
                    break
                del self._entries[entry_id]
        
        while len(self._entries) >= limit:
            self._entries.popitem(last=False)
        
        return


# =============================================================================
# Login Throttling
# =============================================================================

class LoginThrottle:
    """
        Applies rate limiting and account lockout to credential checks.
        
        This class is the single place where the :class:`RateLimiter`
        (keyed by client, typically the remote address) and the
        :class:`AccountLockoutPolicy` (keyed by account) are consulted
        and updated. The Basic and Digest authenticators and the
        authentication blueprints call it around every credential check.
        
        Example usage::
        
            throttle = LoginThrottle(
                rate_limiter=RateLimiter(RateLimitConfig(max_attempts=5)),
                lockout_policy=AccountLockoutPolicy(LockoutConfig(max_failures=5))
            )
            
            error = throttle.check(client_key, username)
            if error is not None:
                ...  # answer 429
            
            principal = await provider.validate_credentials(username, password)
            throttle.record(client_key, username, success=principal is not None)
        
        :param rate_limiter: Optional per-client rate limiter.
        :param lockout_policy: Optional per-account lockout policy.
    """
    
    def __init__(
        self,
        rate_limiter: Optional[RateLimiter] = None,
        lockout_policy: Optional[AccountLockoutPolicy] = None
    ):
        """
            Initialize the login throttle.
            
            :param rate_limiter: Optional per-client rate limiter.
            :param lockout_policy: Optional per-account lockout policy.
        """
        self._rate_limiter = rate_limiter
        self._lockout_policy = lockout_policy
        return
    
    @property
    def rate_limiter(self) -> Optional[RateLimiter]:
        """
            Get the per-client rate limiter.
            
            :returns: The RateLimiter instance, or None.
        """
        return self._rate_limiter
    
    @property
    def lockout_policy(self) -> Optional[AccountLockoutPolicy]:
        """
            Get the per-account lockout policy.
            
            :returns: The AccountLockoutPolicy instance, or None.
        """
        return self._lockout_policy
    
    def check(
        self,
        client_key: Optional[str],
        account_id: Optional[str]
    ) -> Optional[AuthenticationError]:
        """
            Check whether a credential check may proceed.
            
            :param client_key: Key identifying the client (remote address),
                               or None when it is unknown.
            :param account_id: The account the attempt names, or None.
            
            :returns: None when the attempt is allowed, otherwise a
                      :class:`RateLimitExceededError` or
                      :class:`AccountLockedError` describing why not.
        """
        if self._rate_limiter is not None and client_key:
            if not self._rate_limiter.is_allowed(client_key):
                retry_after = self._rate_limiter.get_retry_after(client_key)
                error = RateLimitExceededError(
                    retry_after=retry_after,
                    internal_message=f"Rate limit exceeded for client {client_key!r}"
                )
                return error
        
        if self._lockout_policy is not None and account_id:
            if self._lockout_policy.is_locked(account_id):
                locked_until = self._lockout_policy.get_locked_until(account_id)
                error = AccountLockedError(
                    locked_until=locked_until,
                    internal_message="Account is locked"
                )
                return error
        
        return None
    
    def record(
        self,
        client_key: Optional[str],
        account_id: Optional[str],
        success: bool
    ) -> None:
        """
            Record the outcome of a credential check.
            
            :param client_key: Key identifying the client, or None.
            :param account_id: The account the attempt named, or None.
            :param success: Whether the credentials were valid.
        """
        if self._rate_limiter is not None and client_key:
            self._rate_limiter.record_attempt(client_key, success=success)
        
        if self._lockout_policy is not None and account_id:
            if success:
                self._lockout_policy.record_success(account_id)
            else:
                self._lockout_policy.record_failure(account_id)
        
        return
    
    def get_retry_after(
        self,
        client_key: Optional[str],
        account_id: Optional[str]
    ) -> Optional[int]:
        """
            Get the number of seconds after which a refused client may retry.
            
            :param client_key: Key identifying the client, or None.
            :param account_id: The account the attempt named, or None.
            
            :returns: Seconds to wait, or None when it is not known.
        """
        rtnval = None
        
        if self._rate_limiter is not None and client_key:
            rtnval = self._rate_limiter.get_retry_after(client_key)
        
        if rtnval is None and self._lockout_policy is not None and account_id:
            locked_until = self._lockout_policy.get_locked_until(account_id)
            if locked_until is not None:
                remaining = (locked_until - datetime.now(timezone.utc)).total_seconds()
                rtnval = max(1, int(remaining) + 1)
        
        return rtnval


def get_client_key(request: Any) -> Optional[str]:
    """
        Get the key that identifies the client of a request for throttling.
        
        The key is the peer address the server reported (the ASGI
        ``client`` entry or the WSGI ``REMOTE_ADDR``). Forwarded headers
        are not consulted because the client controls them.
        
        :param request: The request: a framework Request, an ASGI scope
                        or a dict-like test request.
        
        :returns: The client address, or None when it is not available.
    """
    scope = None
    if isinstance(request, dict):
        scope = request
    else:
        candidate = getattr(request, "scope", None)
        if isinstance(candidate, dict):
            scope = candidate
    
    if scope is None:
        return None
    
    client = scope.get("client")
    if isinstance(client, (list, tuple)) and len(client) > 0 and client[0]:
        return str(client[0])
    
    remote_addr = scope.get("REMOTE_ADDR")
    if remote_addr:
        return str(remote_addr)
    
    return None


# =============================================================================
# Safe Error Response Handling
# =============================================================================

def handle_authentication_error(
    error: Exception,
    logger: Optional[logging.Logger] = None
) -> Dict[str, Any]:
    """
        Handle an authentication error and return a safe response.
        
        This function takes any exception that occurred during authentication
        and returns a safe error response dictionary. For AuthenticationError
        subclasses, it uses the safe message. For other exceptions, it returns
        a generic internal error response.
        
        :param error: The exception that occurred.
        :param logger: Optional logger for logging the error.
        
        :returns: A dictionary safe for HTTP responses.
    """
    if logger is None:
        logger = logging.getLogger(__name__)
    
    if isinstance(error, AuthenticationError):
        # Log the internal message
        logger.warning(
            f"Authentication error: {error.error_code} - {error.internal_message}"
        )
        return error.to_response_dict()
    else:
        # Unknown error - log full details but return generic response
        logger.error(
            f"Internal authentication error: {type(error).__name__} - {str(error)}",
            exc_info=True
        )
        return {
            "error": "internal_error",
            "error_description": "An internal error occurred during authentication"
        }


def wrap_internal_error(error: Exception) -> InternalAuthenticationError:
    """
        Wrap an unexpected exception in an InternalAuthenticationError.
        
        :param error: The original exception.
        
        :returns: An InternalAuthenticationError wrapping the original.
    """
    return InternalAuthenticationError(
        internal_message=f"{type(error).__name__}: {str(error)}",
        original_exception=error
    )

