"""In-memory driver for tests. Nothing real is started."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from ..clock import Clock
from ..config import LaunchTemplate
from .base import ContainerState, Driver, LaunchError, LaunchResult, ObservedInstance


@dataclass
class FakeContainer:
    ref: str
    group: str
    instance_id: str
    az: str
    template_version: int
    launched_at: float
    ready_at: float
    exited: bool = False


class FakeDriver(Driver):
    def __init__(self, clock: Clock, start_delay: float = 0.0) -> None:
        self.clock = clock
        self.start_delay = start_delay
        self.containers: Dict[str, FakeContainer] = {}
        self.launch_attempts: List[Tuple[float, str, str]] = []  # (time, instance_id, az)
        self.terminated: List[str] = []  # instance ids, in order
        self._failures_to_inject = 0
        self._failure_message = "injected failure"
        self._refs = itertools.count(1)

    # Driver interface

    def launch(
        self,
        group: str,
        instance_id: str,
        az: str,
        template: LaunchTemplate,
        launched_at: float,
    ) -> LaunchResult:
        self.launch_attempts.append((self.clock.now(), instance_id, az))
        if self._failures_to_inject > 0:
            self._failures_to_inject -= 1
            raise LaunchError(self._failure_message)
        ref = self._add(group, instance_id, az, template.version, launched_at)
        return LaunchResult(driver_ref=ref, endpoint=f"http://fake/{instance_id}")

    def terminate(self, driver_ref: str) -> None:
        container = self.containers.pop(driver_ref, None)
        if container is not None:
            self.terminated.append(container.instance_id)

    def list(self, group: str) -> List[ObservedInstance]:
        now = self.clock.now()
        result = []
        for c in self.containers.values():
            if c.group != group:
                continue
            if c.exited:
                state = ContainerState.EXITED
            elif now >= c.ready_at:
                state = ContainerState.RUNNING
            else:
                state = ContainerState.STARTING
            result.append(
                ObservedInstance(
                    driver_ref=c.ref,
                    instance_id=c.instance_id,
                    az=c.az,
                    template_version=c.template_version,
                    launched_at=c.launched_at,
                    state=state,
                    endpoint=f"http://fake/{c.instance_id}",
                )
            )
        return result

    # Test helpers

    def crash(self, instance_id: str) -> None:
        """The container exits, like `docker kill`."""
        self._find(instance_id).exited = True

    def remove(self, instance_id: str) -> None:
        """The container disappears, like `docker rm -f`."""
        del self.containers[self._find(instance_id).ref]

    def fail_next_launches(self, n: int, message: str = "injected failure") -> None:
        self._failures_to_inject = n
        self._failure_message = message

    def add_running(
        self,
        group: str,
        instance_id: str,
        az: str,
        template_version: int = 1,
        launched_at: Optional[float] = None,
    ) -> None:
        """A container that already exists, e.g. left over from an earlier engine run."""
        when = self.clock.now() if launched_at is None else launched_at
        ref = self._add(group, instance_id, az, template_version, when)
        self.containers[ref].ready_at = when

    def running_ids(self, group: str) -> List[str]:
        return [o.instance_id for o in self.list(group) if o.state == ContainerState.RUNNING]

    def _add(self, group: str, instance_id: str, az: str, version: int, launched_at: float) -> str:
        ref = f"fake-{next(self._refs)}"
        self.containers[ref] = FakeContainer(
            ref=ref,
            group=group,
            instance_id=instance_id,
            az=az,
            template_version=version,
            launched_at=launched_at,
            ready_at=self.clock.now() + self.start_delay,
        )
        return ref

    def _find(self, instance_id: str) -> FakeContainer:
        for c in self.containers.values():
            if c.instance_id == instance_id:
                return c
        raise KeyError(f"no fake container for {instance_id}")
