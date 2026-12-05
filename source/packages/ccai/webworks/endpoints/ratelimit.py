"""
.. module:: ratelimit
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Rate limiting constraint dataclass for endpoint throttling,
               and the in-process limiter that enforces it.

.. moduleauthor:: Code Craft AI LLC
"""

__author__ = "Code Craft AI LLC"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []

import math
import threading
import time

from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Hashable, Optional, Tuple


@dataclass
class RateLimit:
    """
        Rate limiting constraint for an endpoint.
        
        This dataclass defines request throttling parameters that can be
        applied to endpoints to limit the number of requests within a
        time window.
        
        :param requests: Maximum number of requests allowed in the window.
        :param window: Time window in seconds.
    """
    
    requests: int
    window: int  # seconds
    
    @classmethod
    def most_restrictive(cls, *limits: Optional["RateLimit"]) -> Optional["RateLimit"]:
        """
            Return the most restrictive rate limit from a set.
            
            The most restrictive limit is determined by the lowest
            requests-per-second ratio.
            
            :param limits: Rate limits to compare (None values ignored).
            
            :returns: The most restrictive RateLimit, or None if all are None.
        """
        valid_limits = [limit for limit in limits if limit is not None]
        
        if not valid_limits:
            return None
        
        # Calculate requests per second for comparison
        # Lower ratio = more restrictive
        def requests_per_second(limit: "RateLimit") -> float:
            if limit.window == 0:
                return float('inf')
            return limit.requests / limit.window
        
        return min(valid_limits, key=requests_per_second)


#: Default cap on the (route, client) pairs a RouteRateLimiter tracks.
DEFAULT_MAX_TRACKED_KEYS: int = 10000


class RouteRateLimiter:
    """
        Enforce :class:`RateLimit` constraints per (route, client) pair.

        Uses a sliding-window counter: the count of the current fixed
        window plus the previous window's count weighted by how much of it
        still overlaps the sliding window. Memory per pair is constant and
        the number of pairs is capped (least recently seen pairs are
        dropped first), so a flood of distinct clients cannot grow it
        without bound.

        Limits are per limiter instance, which means per worker process
        when a server runs several workers.

        The dispatcher calls :meth:`check` for a route that carries a
        ``RateLimit`` and answers 429 with ``Retry-After`` when it is
        refused.
    """

    def __init__(
        self,
        *,
        max_tracked_keys: int = DEFAULT_MAX_TRACKED_KEYS,
        clock: Optional[Callable[[], float]] = None
    ):
        """
            Construct a RouteRateLimiter.

            :param max_tracked_keys: The most (route, client) pairs kept.
            :param clock: A monotonic clock in seconds (``time.monotonic``
                          by default).
        """
        self._max_tracked_keys = max(1, int(max_tracked_keys))
        self._clock = clock if clock is not None else time.monotonic
        # key -> [window_start, current_count, previous_count]
        self._windows: "OrderedDict[Tuple[Hashable, Hashable], list]" = OrderedDict()
        self._lock = threading.Lock()
        return

    @property
    def tracked_keys(self) -> int:
        """
            The number of (route, client) pairs currently tracked.
        """
        return len(self._windows)

    def check(self, route_key: Hashable, client_key: Hashable, limit: Optional[RateLimit]) -> Tuple[bool, int]:
        """
            Count a request and tell whether it is within the limit.

            A refused request is not counted, so a client that waits for
            ``Retry-After`` is served again.

            :param route_key: What identifies the route (its path pattern).
            :param client_key: What identifies the client (its peer
                               address); None counts all unknown clients
                               together.
            :param limit: The route's limit; None or a non-positive window
                          means unlimited.

            :returns: ``(allowed, retry_after_seconds)``; retry_after is 0
                      when allowed.
        """
        if limit is None or limit.window <= 0:
            return (True, 0)

        window = float(limit.window)
        now = self._clock()
        key = (route_key, client_key)

        with self._lock:
            state = self._windows.get(key)
            if state is None:
                state = [now, 0, 0]
                self._windows[key] = state
                self._make_room()
            else:
                self._windows.move_to_end(key)

            elapsed = now - state[0]
            if elapsed >= window:
                periods = int(elapsed // window)
                state[2] = state[1] if periods == 1 else 0
                state[1] = 0
                state[0] = state[0] + periods * window
                elapsed = now - state[0]

            overlap = (window - elapsed) / window
            estimate = state[1] + state[2] * overlap

            if estimate + 1 <= limit.requests:
                state[1] += 1
                rtnval = (True, 0)
            else:
                retry_after = self._retry_after(state, limit, window, elapsed)
                rtnval = (False, retry_after)

        return rtnval

    def _retry_after(self, state: list, limit: RateLimit, window: float, elapsed: float) -> int:
        """
            Compute how many seconds until one more request fits.

            :param state: The pair's window state.
            :param limit: The route's limit.
            :param window: The window in seconds.
            :param elapsed: Seconds since the current window began.

            :returns: Whole seconds, at least 1.
        """
        remaining = window - elapsed
        if limit.requests < 1:
            wait = window
        elif state[1] + 1 <= limit.requests:
            # Only the weighted previous window is in the way; it decays
            # linearly: current + previous * overlap + 1 <= requests.
            needed_overlap = (limit.requests - 1 - state[1]) / state[2]
            wait = remaining - needed_overlap * window
        else:
            # The current window is full by itself: it becomes the
            # previous window, which then has to decay.
            wait = remaining + window * (1.0 - (limit.requests - 1) / state[1])

        rtnval = max(1, int(math.ceil(wait)))
        return rtnval

    def _make_room(self) -> None:
        """
            Drop the least recently seen pairs beyond the cap. Called with
            the lock held.
        """
        while len(self._windows) > self._max_tracked_keys:
            self._windows.popitem(last=False)
        return

    def reset(self) -> None:
        """
            Forget every tracked pair.
        """
        with self._lock:
            self._windows.clear()
        return
