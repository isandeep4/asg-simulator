from __future__ import annotations

import itertools
from typing import Dict, List, Optional

import pytest

from asg_sim.clock import FakeClock
from asg_sim.config import Config, parse_config
from asg_sim.drivers.fake_driver import FakeDriver
from asg_sim.engine import Engine
from asg_sim.model import Activity, GroupState, Instance, LifecycleState


def make_config(**group_overrides) -> Config:
    group = {
        "autoScalingGroupName": "web",
        "minSize": 1,
        "maxSize": 6,
        "desiredCapacity": 2,
        "availabilityZones": ["a", "b", "c"],
        "launchTemplate": {"image": "asg-sim/test-app:v1"},
    }
    group.update(group_overrides)
    return parse_config({"tickInterval": 1, "groups": [group]})


class Sim:
    """An engine wired to a FakeDriver and a FakeClock, with helpers for scenario tests."""

    def __init__(self, config: Config, driver: Optional[FakeDriver] = None, clock: Optional[FakeClock] = None):
        self.config = config
        self.clock = clock or FakeClock()
        self.driver = driver or FakeDriver(self.clock)
        self._ids = itertools.count(1)
        self.engine = self.new_engine()

    def new_engine(self) -> Engine:
        """A fresh engine on the same driver and clock, as after `asg run` is restarted."""
        return Engine(self.config, self.driver, self.clock, id_factory=self._next_id)

    def _next_id(self) -> str:
        return f"i-{next(self._ids):017d}"

    # time

    def tick(self, n: int = 1) -> None:
        for _ in range(n):
            self.engine.tick()
            self.clock.advance(self.config.tick_interval)

    def run_for(self, seconds: float) -> None:
        self.tick(int(seconds / self.config.tick_interval))

    # commands

    def set_desired(self, n: int):
        future = self.engine.set_desired_capacity("web", n)
        self.tick()
        return future

    # views

    @property
    def state(self) -> GroupState:
        return self.engine.groups["web"]

    def active(self) -> List[Instance]:
        return self.state.active_instances()

    def in_service(self) -> List[Instance]:
        return [i for i in self.active() if i.lifecycle == LifecycleState.IN_SERVICE]

    def az_counts(self) -> Dict[str, int]:
        return self.state.az_counts()

    def activities(self, kind: Optional[str] = None) -> List[Activity]:
        """Oldest first, which reads better in assertions."""
        acts = list(reversed(self.state.activities))
        return [a for a in acts if kind is None or a.kind == kind]


@pytest.fixture
def sim_factory():
    def factory(**group_overrides) -> Sim:
        return Sim(make_config(**group_overrides))

    return factory
