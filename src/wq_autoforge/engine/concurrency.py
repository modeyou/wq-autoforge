"""Process-local concurrency controls shared by seed pipelines."""

from contextlib import contextmanager
from threading import Condition, Lock


class SimulationGate:
    """Cap active BRAIN simulations while reserving slots for unresolved batches."""

    def __init__(self, max_slots: int):
        self._condition = Condition(Lock())
        self._max_slots = 1
        self._external_slots = 0
        self._active = 0
        self.configure(max_slots, external_slots=0)

    def configure(self, max_slots: int, *, external_slots: int | None = None) -> None:
        if type(max_slots) is not int or max_slots < 1:
            raise ValueError("max_slots must be a positive integer")
        with self._condition:
            self._max_slots = max_slots
            if external_slots is not None:
                if type(external_slots) is not int or external_slots < 0:
                    raise ValueError("external_slots must be a nonnegative integer")
                self._external_slots = external_slots
            self._condition.notify_all()

    def set_external_slots(self, count: int) -> None:
        if type(count) is not int or count < 0:
            raise ValueError("external slot count must be a nonnegative integer")
        with self._condition:
            self._external_slots = count
            self._condition.notify_all()

    @property
    def capacity(self) -> int:
        with self._condition:
            return max(0, self._max_slots - self._external_slots)

    @property
    def active(self) -> int:
        with self._condition:
            return self._active

    @property
    def available(self) -> int:
        with self._condition:
            return max(0, self._max_slots - self._external_slots - self._active)

    def snapshot(self) -> dict:
        with self._condition:
            return {
                "max_slots": self._max_slots,
                "external_slots": self._external_slots,
                "capacity": max(0, self._max_slots - self._external_slots),
                "active": self._active,
                "available": max(0, self._max_slots - self._external_slots - self._active),
            }

    @contextmanager
    def slot(self, ready_check=None):
        while True:
            if ready_check is not None:
                ready_check()
            with self._condition:
                if self._active < max(0, self._max_slots - self._external_slots):
                    self._active += 1
                    break
                self._condition.wait(timeout=0.5)
        try:
            yield
        finally:
            with self._condition:
                self._active -= 1
                self._condition.notify_all()
