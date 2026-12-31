"""Retry state for the Horizon AI tunnel supervisors and notification worker."""
from dataclasses import dataclass
import time
from typing import Callable, Optional


def pause(seconds: float, stopping: Callable[[], bool]) -> None:
    """Sleep in short steps so SIGTERM is honoured during long backoffs."""
    deadline = time.monotonic() + seconds
    while not stopping():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1, remaining))


@dataclass
class TunnelBackoff:
    """Delay between connectors; a connector that stayed up resets it."""
    initial: int = 5
    maximum: int = 300
    stable_after: int = 600
    current: int = 5

    def next_delay(self, lifetime: float = 0) -> int:
        if lifetime >= self.stable_after:
            self.current = self.initial
        delay = self.current
        self.current = min(self.current * 2, self.maximum)
        return delay


@dataclass
class NotifierRetry:
    backoff: int = 5
    retry_at: Optional[float] = None
    finished: bool = False

    def initial_failure(self, now: float) -> None:
        self.retry_at = now + self.backoff
        self.backoff = min(self.backoff * 2, 300)

    def worker_exited(self, returncode: int, now: float) -> None:
        if returncode == 0:
            self.finished = True
            self.retry_at = None
            return

        self.retry_at = now + self.backoff
        self.backoff = min(self.backoff * 2, 300)

    def restart_failed(self, now: float) -> None:
        self.retry_at = now + self.backoff
        self.backoff = min(self.backoff * 2, 300)

    def restart_succeeded(self) -> None:
        self.retry_at = None

    def due(self, now: float) -> bool:
        return (
            not self.finished
            and self.retry_at is not None
            and now >= self.retry_at
        )
