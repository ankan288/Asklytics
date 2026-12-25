"""Per-process breaker. Only one recovery probe runs after a cooldown."""
from contextlib import contextmanager
from threading import Lock
from time import monotonic


class CircuitOpen(RuntimeError):
    pass


class Circuit:
    def __init__(self, threshold=4, cooldown=30, clock=monotonic):
        self.threshold, self.cooldown, self.clock = threshold, cooldown, clock
        self.lock = Lock()
        self.failures = 0
        self.resume = None
        self.generation = 0

    @contextmanager
    def attempt(self):
        with self.lock:
            if self.resume is not None:
                if self.clock() < self.resume:
                    raise CircuitOpen("Provider is cooling down")
                self.resume = float("inf")
            generation = self.generation
        success = False
        try:
            yield
            success = True
        finally:
            with self.lock:
                if generation == self.generation:
                    if success:
                        self.failures = 0
                        self.resume = None
                    else:
                        self.failures += 1
                        if self.failures >= self.threshold:
                            self.resume = self.clock() + self.cooldown
                            self.generation += 1
