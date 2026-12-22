"""Per-user fixed-window rate limiting, shared by the MCP server and the web backend.

Fixed-window over token-bucket: limits are stated as "calls per minute",
which fixed windows describe natively, without floating-point refill rates.
The well-known fixed-window edge effect (up to 2× the cap at the boundary)
is acceptable here because we are bounding cost, not enforcing exactly-once
semantics.

Per-instance state (no Redis): each service runs as a single Railway
service today, so counts are per process and reset on restart.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60
MAX_BUCKETS = 50_000
GLOBAL_BUCKET_KEY = "__global__"

# Lock protecting RateLimiter._buckets against concurrent access from
# threadpool-dispatched sync endpoints.
_lock = threading.Lock()


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of a single ``RateLimiter.check`` call.

    ``retry_after_seconds`` is 0 when ``allowed`` is True, and >= 1 when False.
    """

    allowed: bool
    retry_after_seconds: int


class RateLimiter:
    """Thread-safe fixed-window per-user limiter.

    State: ``self._buckets[(user_id, key)] = [window_start_monotonic, count]``
    where ``key`` is ``GLOBAL_BUCKET_KEY`` or a tool name. We use a list
    rather than a dataclass for cheap in-place mutation under ``_lock``.
    """

    def __init__(
        self,
        global_per_min: int,
        per_tool: dict[str, int],
        disabled: bool,
    ) -> None:
        self._global_per_min = global_per_min
        self._per_tool = dict(per_tool)
        self._disabled = disabled
        self._buckets: dict[tuple[str, str], list[float]] = {}

    @property
    def is_disabled(self) -> bool:
        return self._disabled

    def check(self, user_id: str, tool_name: str | None) -> RateLimitDecision:
        """Decide whether to allow this call; increment buckets atomically on allow."""
        if self._disabled:
            return RateLimitDecision(True, 0)

        # Build the list of (key, limit) pairs to check. Skip the global
        # bucket entirely when global_per_min == 0 (operator opt-out) so we
        # don't even allocate a slot for it.
        checks: list[tuple[str, int]] = []
        if self._global_per_min > 0:
            checks.append((GLOBAL_BUCKET_KEY, self._global_per_min))
        if tool_name is not None and tool_name in self._per_tool:
            checks.append((tool_name, self._per_tool[tool_name]))

        if not checks:
            return RateLimitDecision(True, 0)

        with _lock:
            now = time.monotonic()

            if len(self._buckets) > MAX_BUCKETS:
                self._evict_expired_locked(now)
                if len(self._buckets) > MAX_BUCKETS:
                    # Fail-open: never block legitimate traffic for an
                    # internal bookkeeping issue. Visible in logs for ops.
                    logger.warning(
                        "rate_limit: bucket store at cap (%d), allowing request "
                        "from user=%s tool=%s",
                        len(self._buckets),
                        user_id[:8],
                        tool_name or "global",
                    )
                    return RateLimitDecision(True, 0)

            # Phase 1: check every bucket without mutating counts. If any
            # would breach, return without incrementing the others.
            # Invariant: a per-tool denial must not consume a global slot.
            biggest_retry = 0
            denied = False
            for key, limit in checks:
                bucket = self._buckets.get((user_id, key))
                if bucket is None or now - bucket[0] >= WINDOW_SECONDS:
                    # Either fresh or window expired — would reset on
                    # increment, so cannot deny here.
                    continue
                if bucket[1] >= limit:
                    denied = True
                    remaining = WINDOW_SECONDS - (now - bucket[0])
                    # math.ceil so 0.1s remaining -> 1, never 0; Retry-After
                    # parsers reject floats and clients tight-loop on 0.
                    retry = max(1, math.ceil(remaining))
                    if retry > biggest_retry:
                        biggest_retry = retry

            if denied:
                return RateLimitDecision(False, biggest_retry)

            # Phase 2: all checks pass — increment (or initialise) every
            # relevant bucket exactly once.
            for key, _limit in checks:
                bucket = self._buckets.get((user_id, key))
                if bucket is None or now - bucket[0] >= WINDOW_SECONDS:
                    self._buckets[(user_id, key)] = [now, 1]
                else:
                    bucket[1] += 1
            return RateLimitDecision(True, 0)

    def _evict_expired_locked(self, now: float) -> None:
        """Drop buckets whose window has fully elapsed. Caller holds ``_lock``."""
        expired = [k for k, bucket in self._buckets.items() if now - bucket[0] >= WINDOW_SECONDS]
        for k in expired:
            del self._buckets[k]
        if expired:
            logger.debug("rate_limit: evicted %d expired buckets", len(expired))
