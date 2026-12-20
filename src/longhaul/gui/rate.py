"""Recent throughput for a running optimization (pure, no Qt dependencies)."""

import time
from collections import deque
from collections.abc import Callable


class PointRate:
    """Wall seconds per freshly simulated point over the last K completions.

    Fresh completion timestamps come from an injectable clock. The numerator
    runs up to ``now``, so a stall without new completions makes the reported
    rate climb. The reference time is the completion just before the current
    window, or the run start while fewer than K+1 completions have arrived.
    Cached and skipped points are not fresh completions and are not passed here.
    """

    def __init__(self, *, window: int = 10, clock: Callable[[], float] | None = None,
                 start: float | None = None) -> None:
        if isinstance(window, bool) or not isinstance(window, int) or window < 1:
            raise ValueError(f"window must be an integer of at least 1, got {window!r}")
        self.window = window
        self._clock = time.monotonic if clock is None else clock
        self.start = self._clock() if start is None else float(start)
        # Keep one timestamp before the current window as its reference.
        self._times: deque[float] = deque(maxlen=window + 1)

    def add(self, now: float | None = None) -> None:
        """Record one freshly simulated point completing at ``now``."""
        stamp = self._clock() if now is None else float(now)
        self._times.append(stamp)

    def seconds_per_point(self, now: float | None = None) -> float | None:
        """Recent wall seconds per fresh point, or None before the first one."""
        if not self._times:
            return None
        current = self._clock() if now is None else float(now)
        if len(self._times) > self.window:
            reference = self._times[0]
            count = self.window
        else:
            reference = self.start
            count = len(self._times)
        return max(0.0, current - reference) / count
