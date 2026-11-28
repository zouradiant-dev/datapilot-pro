"""Bounded in-process request admission for an explicitly configured host."""

from threading import Lock
from time import monotonic

from pydantic import BaseModel, ConfigDict, Field


class RequestRatePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    window_seconds: int = Field(ge=1, le=300)
    ingress_per_window: int = Field(ge=1, le=50_000)
    bootstrap_per_window: int = Field(ge=1, le=5_000)
    subject_per_window: int = Field(ge=1, le=10_000)
    max_subjects: int = Field(ge=1, le=10_000)


class RequestLimiter:
    def __init__(self, policy, *, clock=monotonic):
        self.policy = policy
        self.clock = clock
        self.lock = Lock()
        self.window = -1
        self.ingress = self.bootstrap = 0
        self.subjects = {}

    def _refresh(self):
        window = int(self.clock() // self.policy.window_seconds)
        if window != self.window:
            self.window = window
            self.ingress = self.bootstrap = 0
            self.subjects.clear()

    def allow_ingress(self, *, bootstrap):
        with self.lock:
            self._refresh()
            if self.ingress >= self.policy.ingress_per_window or (
                bootstrap and self.bootstrap >= self.policy.bootstrap_per_window
            ):
                return False
            self.ingress += 1
            self.bootstrap += int(bootstrap)
            return True

    def allow_subject(self, subject):
        with self.lock:
            self._refresh()
            count = self.subjects.get(subject, 0)
            if count >= self.policy.subject_per_window or (
                not count and len(self.subjects) >= self.policy.max_subjects
            ):
                return False
            self.subjects[subject] = count + 1
            return True
