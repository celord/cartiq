"""A fake APScheduler: records the job registry, never starts a clock.

The worker registers its schedule through ``add_job`` and blocks on
``start()``. Tests inspect ``jobs`` (trigger objects are the real
APScheduler ones, so their fire times can be computed from a fixed
datetime — an injectable clock) and call the wrapped job bodies through
``run()``, so scheduling behaviour is tested without real sleeps.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakeJob:
    id: str
    func: Callable[[], Any]
    trigger: Any
    options: dict[str, Any] = field(default_factory=dict)


class FakeScheduler:
    def __init__(self):
        self.jobs: dict[str, FakeJob] = {}
        self.start_calls = 0

    def add_job(self, func, trigger=None, *, id=None, **options):
        self.jobs[id] = FakeJob(id=id, func=func, trigger=trigger, options=options)

    def start(self):
        self.start_calls += 1

    def run(self, job_id: str):
        """Execute one wrapped job body the way the real scheduler would."""
        self.jobs[job_id].func()
