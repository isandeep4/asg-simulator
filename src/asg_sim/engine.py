"""The control loop.

Each tick compares what the group should look like with what is actually running and
takes one safe step towards it:

    commands -> observe -> reconcile -> housekeeping -> publish snapshot

The engine is the only thing that changes state. The API thread only queues commands
and reads snapshots, so the engine itself is single-threaded and deterministic.
"""

from __future__ import annotations

import copy
import itertools
import logging
import queue
import secrets
import threading
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .clock import Clock
from .config import Config
from .drivers.base import ContainerState, Driver, LaunchError, ObservedInstance
from .model import (
    Activity,
    ActivityStatus,
    GroupState,
    Instance,
    LifecycleState,
    iso,
)

log = logging.getLogger(__name__)

BACKOFF_START = 10.0  # seconds before retrying after the first failed launch
BACKOFF_MAX = 300.0
TERMINATED_RETENTION = 60.0  # seconds a terminated instance stays visible in describe
MAX_ACTIVITIES = 1000


class CommandError(Exception):
    """A command was rejected, e.g. desired capacity above maxSize."""


class UnknownGroup(CommandError):
    pass


@dataclass
class SetDesiredCapacity:
    group: str
    desired: int
    future: Future = field(default_factory=Future)


ActivityListener = Callable[[str, Activity], None]


def random_instance_id() -> str:
    return "i-" + secrets.token_hex(9)[:17]


class Engine:
    def __init__(
        self,
        config: Config,
        driver: Driver,
        clock: Clock,
        *,
        on_activity: Optional[ActivityListener] = None,
        id_factory: Callable[[], str] = random_instance_id,
    ) -> None:
        self.config = config
        self.driver = driver
        self.clock = clock
        self.on_activity = on_activity
        self._new_id = id_factory
        self.groups: Dict[str, GroupState] = {
            g.name: GroupState(config=g, desired_capacity=g.initial_desired) for g in config.groups
        }
        self._commands: "queue.Queue[SetDesiredCapacity]" = queue.Queue()
        self._launch_seq = itertools.count(1)
        self._activity_seq = itertools.count(1)
        self._lock = threading.Lock()
        self._snapshots: Dict[str, dict] = {}
        self._activity_snapshots: Dict[str, List[dict]] = {}
        self._publish()

    # ------------------------------------------------------------------ public API

    def tick(self) -> None:
        self._apply_commands()
        for state in self.groups.values():
            self._observe(state)
            self._reconcile(state)
            self._housekeep(state)
        self._publish()

    def run(self, stop: threading.Event) -> None:
        """Tick until `stop` is set. Errors in one tick are logged, the loop goes on."""
        while not stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad tick must not kill the engine
                log.exception("tick failed; retrying on the next tick")
            stop.wait(self.config.tick_interval)

    def set_desired_capacity(self, group: str, desired: int) -> Future:
        """Queue a change. The future resolves when the next tick applies it."""
        cmd = SetDesiredCapacity(group, desired)
        self._commands.put(cmd)
        return cmd.future

    # Thread-safe reads for the API: copies made at the end of the last tick.

    def group_names(self) -> List[str]:
        return list(self.groups)

    def snapshot(self, group: str) -> Optional[dict]:
        with self._lock:
            snap = self._snapshots.get(group)
            return copy.deepcopy(snap) if snap is not None else None

    def activities(self, group: str) -> Optional[List[dict]]:
        with self._lock:
            acts = self._activity_snapshots.get(group)
            return list(acts) if acts is not None else None

    # ------------------------------------------------------------------ step 1: commands

    def _apply_commands(self) -> None:
        while True:
            try:
                cmd = self._commands.get_nowait()
            except queue.Empty:
                return
            try:
                self._set_desired(cmd.group, cmd.desired)
            except CommandError as e:
                cmd.future.set_exception(e)
            else:
                cmd.future.set_result(None)

    def _set_desired(self, group: str, desired: int) -> None:
        state = self.groups.get(group)
        if state is None:
            raise UnknownGroup(f"group {group} not found")
        cfg = state.config
        # Like AWS SetDesiredCapacity: out-of-range values are rejected, not clamped.
        if desired > cfg.max_size:
            raise CommandError(
                f"New SetDesiredCapacity value {desired} is above max value {cfg.max_size} "
                f"for the AutoScalingGroup."
            )
        if desired < cfg.min_size:
            raise CommandError(
                f"New SetDesiredCapacity value {desired} is below min value {cfg.min_size} "
                f"for the AutoScalingGroup."
            )
        old = state.desired_capacity
        if desired == old:
            return
        state.desired_capacity = desired
        state.capacity_cause = (
            f"At {iso(self.clock.now())} a user request explicitly set group desired capacity "
            f"changing the desired capacity from {old} to {desired}."
        )
        # A zone rebalance in progress is abandoned: its extra instance just becomes a
        # normal member, and reconcile sorts out the new capacity.
        state.rebalance_instance_id = None

    # ------------------------------------------------------------------ step 2: observe

    def _observe(self, state: GroupState) -> None:
        now = self.clock.now()
        observed = {o.instance_id: o for o in self.driver.list(state.name)}

        for inst in list(state.instances.values()):
            seen = observed.pop(inst.instance_id, None)

            if inst.lifecycle == LifecycleState.TERMINATED:
                if seen is not None:  # a container we terminated came back or was left over
                    self.driver.terminate(seen.driver_ref)
                continue

            if inst.lifecycle == LifecycleState.TERMINATING:
                # An earlier terminate failed. Try again.
                if seen is not None:
                    self.driver.terminate(seen.driver_ref)
                self._mark_terminated(inst, now)
                continue

            if seen is None or seen.state == ContainerState.EXITED:
                # M1 has no health checks yet: a container that is gone or has stopped is
                # simply taken out of the group, and reconcile launches a replacement.
                if seen is not None:
                    self.driver.terminate(seen.driver_ref)
                self._instance_lost(state, inst, "was removed" if seen is None else "stopped")
                continue

            if inst.lifecycle == LifecycleState.PENDING and seen.state == ContainerState.RUNNING:
                inst.lifecycle = LifecycleState.IN_SERVICE
                inst.in_service_at = now
                inst.endpoint = seen.endpoint or inst.endpoint

        # Containers we do not know about: left over from an earlier engine run.
        for seen in observed.values():
            if seen.state == ContainerState.EXITED:
                self.driver.terminate(seen.driver_ref)
            else:
                self._adopt(state, seen)

    def _adopt(self, state: GroupState, seen: ObservedInstance) -> None:
        now = self.clock.now()
        running = seen.state == ContainerState.RUNNING
        state.instances[seen.instance_id] = Instance(
            instance_id=seen.instance_id,
            az=seen.az,
            template_version=seen.template_version,
            lifecycle=LifecycleState.IN_SERVICE if running else LifecycleState.PENDING,
            launched_at=seen.launched_at,
            launch_seq=next(self._launch_seq),
            driver_ref=seen.driver_ref,
            endpoint=seen.endpoint,
            in_service_at=now if running else None,
        )
        act = self._start_activity(
            state,
            f"Adopting existing EC2 instance: {seen.instance_id}",
            f"At {iso(now)} the simulator found a container for instance {seen.instance_id} "
            f"in zone {seen.az} that it was not tracking, and added it to the group.",
            instance_id=seen.instance_id,
            kind="adopt",
        )
        self._finish_activity(state, act, ActivityStatus.SUCCESSFUL)

    def _instance_lost(self, state: GroupState, inst: Instance, what_happened: str) -> None:
        now = self.clock.now()
        self._cancel_launch_activity(state, inst, "Instance stopped before it came into service.")
        act = self._start_activity(
            state,
            f"Terminating EC2 instance: {inst.instance_id}",
            f"At {iso(now)} an instance was taken out of service because its container "
            f"{what_happened} outside the simulator.",
            instance_id=inst.instance_id,
            kind="terminate",
        )
        self._mark_terminated(inst, now)
        if state.rebalance_instance_id == inst.instance_id:
            state.rebalance_instance_id = None
        self._finish_activity(state, act, ActivityStatus.SUCCESSFUL)

    # ------------------------------------------------------------------ step 3: reconcile

    def _reconcile(self, state: GroupState) -> None:
        now = self.clock.now()
        active = state.active_instances()

        rebalancer = state.instances.get(state.rebalance_instance_id or "")
        if rebalancer is not None and not rebalancer.active:
            state.rebalance_instance_id = rebalancer = None

        # Rebalancing launches first and terminates second. Once the extra instance is in
        # service, take one out of the biggest zone.
        if rebalancer is not None and rebalancer.lifecycle == LifecycleState.IN_SERVICE:
            state.rebalance_instance_id = None
            victim = self._choose_instance_to_terminate(state, exclude=rebalancer.instance_id)
            if victim is not None:
                self._terminate(
                    state,
                    victim,
                    f"At {iso(now)} an instance was taken out of service to aid in balancing "
                    f"the group's zones.",
                )
            return

        # While the rebalancing instance is starting, the group may be one above desired.
        target = state.desired_capacity + (1 if rebalancer is not None else 0)
        difference = target - len(active)

        if difference > 0:
            if now < state.next_launch_allowed:
                return  # backing off after failed launches
            cause = self._with_capacity_cause(
                state,
                f"At {iso(now)} an instance was started in response to a difference between "
                f"desired and actual capacity, increasing the capacity from {len(active)} to "
                f"{state.desired_capacity}.",
            )
            for _ in range(difference):
                if self._launch(state, self._choose_az_for_launch(state), cause) is None:
                    break  # don't hammer a failing launch; the backoff decides the next try
        elif difference < 0:
            cause = self._with_capacity_cause(
                state,
                f"At {iso(now)} an instance was taken out of service in response to a "
                f"difference between desired and actual capacity, shrinking the capacity from "
                f"{len(active)} to {state.desired_capacity}.",
            )
            for _ in range(-difference):
                victim = self._choose_instance_to_terminate(state)
                if victim is None:
                    break
                self._terminate(state, victim, cause)
        elif rebalancer is None and self._needs_rebalance(state) and now >= state.next_launch_allowed:
            state.rebalance_instance_id = self._launch(
                state,
                self._choose_az_for_launch(state),
                f"At {iso(now)} an instance was launched to aid in balancing the group's zones.",
            )

        if len(state.active_instances()) == state.desired_capacity and state.rebalance_instance_id is None:
            state.capacity_cause = None

    def _with_capacity_cause(self, state: GroupState, cause: str) -> str:
        return f"{state.capacity_cause} {cause}" if state.capacity_cause else cause

    # Zone choices. M1 uses a simple rule; the full AWS termination policies come in M3.

    def _choose_az_for_launch(self, state: GroupState) -> str:
        counts = state.az_counts()
        zones = state.config.availability_zones
        return min(zones, key=lambda az: (counts[az], zones.index(az)))

    def _choose_instance_to_terminate(
        self, state: GroupState, exclude: Optional[str] = None
    ) -> Optional[Instance]:
        candidates = [i for i in state.active_instances() if i.instance_id != exclude]
        if not candidates:
            return None
        zones = set(state.config.availability_zones)
        # Instances in a zone that is no longer configured go first.
        outside = [i for i in candidates if i.az not in zones]
        if outside:
            pool = outside
        else:
            counts = state.az_counts()
            biggest = max(counts[i.az] for i in candidates)
            pool = [i for i in candidates if counts[i.az] == biggest]
        return min(pool, key=lambda i: (i.launched_at, i.launch_seq))

    def _needs_rebalance(self, state: GroupState) -> bool:
        zones = set(state.config.availability_zones)
        if any(i.az not in zones for i in state.active_instances()):
            return True
        counts = state.az_counts().values()
        return max(counts) - min(counts) > 1

    # Launch and terminate

    def _launch(self, state: GroupState, az: str, cause: str) -> Optional[str]:
        """Returns the new instance id, or None if the launch failed."""
        now = self.clock.now()
        instance_id = self._new_id()
        template = state.config.launch_template
        act = self._start_activity(
            state,
            f"Launching a new EC2 instance: {instance_id}",
            cause,
            instance_id=instance_id,
            kind="launch",
        )
        try:
            result = self.driver.launch(state.name, instance_id, az, template, launched_at=now)
        except LaunchError as e:
            state.launch_failures += 1
            backoff = min(BACKOFF_START * 2 ** (state.launch_failures - 1), BACKOFF_MAX)
            state.next_launch_allowed = now + backoff
            self._finish_activity(
                state,
                act,
                ActivityStatus.FAILED,
                f"{str(e).rstrip('.')}. Retrying in {backoff:.0f} seconds.",
            )
            return None

        state.instances[instance_id] = Instance(
            instance_id=instance_id,
            az=az,
            template_version=template.version,
            lifecycle=LifecycleState.PENDING,
            launched_at=now,
            launch_seq=next(self._launch_seq),
            driver_ref=result.driver_ref,
            endpoint=result.endpoint,
        )
        state.launch_failures = 0
        # The activity stays InProgress until the instance is InService (see _housekeep).
        return instance_id

    def _terminate(self, state: GroupState, inst: Instance, cause: str) -> None:
        now = self.clock.now()
        self._cancel_launch_activity(state, inst, "Instance was terminated before it came into service.")
        act = self._start_activity(
            state,
            f"Terminating EC2 instance: {inst.instance_id}",
            cause,
            instance_id=inst.instance_id,
            kind="terminate",
        )
        inst.lifecycle = LifecycleState.TERMINATING
        try:
            self.driver.terminate(inst.driver_ref)
        except Exception as e:  # noqa: BLE001 - retried by _observe on the next tick
            self._finish_activity(state, act, ActivityStatus.FAILED, f"{str(e).rstrip('.')}. Retrying on the next tick.")
            return
        self._mark_terminated(inst, now)
        self._finish_activity(state, act, ActivityStatus.SUCCESSFUL)

    @staticmethod
    def _mark_terminated(inst: Instance, now: float) -> None:
        inst.lifecycle = LifecycleState.TERMINATED
        inst.terminated_at = now

    # ------------------------------------------------------------------ step 4: housekeeping

    def _housekeep(self, state: GroupState) -> None:
        now = self.clock.now()
        for act in state.activities:
            if act.status != ActivityStatus.IN_PROGRESS or act.kind != "launch":
                continue
            inst = state.instances.get(act.instance_id or "")
            if inst is not None and inst.lifecycle == LifecycleState.IN_SERVICE:
                self._finish_activity(state, act, ActivityStatus.SUCCESSFUL)

        for instance_id, inst in list(state.instances.items()):
            if (
                inst.lifecycle == LifecycleState.TERMINATED
                and inst.terminated_at is not None
                and now - inst.terminated_at >= TERMINATED_RETENTION
            ):
                del state.instances[instance_id]

        del state.activities[MAX_ACTIVITIES:]

    # ------------------------------------------------------------------ activities

    def _start_activity(
        self,
        state: GroupState,
        description: str,
        cause: str,
        *,
        instance_id: Optional[str],
        kind: str,
    ) -> Activity:
        act = Activity(
            activity_id=f"{next(self._activity_seq):08d}-{secrets.token_hex(4)}",
            description=description,
            cause=cause,
            status=ActivityStatus.IN_PROGRESS,
            start_time=self.clock.now(),
            instance_id=instance_id,
            kind=kind,
        )
        state.activities.insert(0, act)
        self._notify(state, act)
        return act

    def _finish_activity(
        self,
        state: GroupState,
        act: Activity,
        status: ActivityStatus,
        message: str = "",
    ) -> None:
        act.status = status
        act.status_message = message
        act.end_time = self.clock.now()
        self._notify(state, act)

    def _cancel_launch_activity(self, state: GroupState, inst: Instance, message: str) -> None:
        for act in state.activities:
            if (
                act.kind == "launch"
                and act.instance_id == inst.instance_id
                and act.status == ActivityStatus.IN_PROGRESS
            ):
                self._finish_activity(state, act, ActivityStatus.CANCELLED, message)

    def _notify(self, state: GroupState, act: Activity) -> None:
        if self.on_activity is not None:
            try:
                self.on_activity(state.name, act)
            except Exception:  # noqa: BLE001 - a broken listener must not break the engine
                log.exception("activity listener failed")

    # ------------------------------------------------------------------ snapshots

    def _publish(self) -> None:
        snapshots = {name: state.to_dict() for name, state in self.groups.items()}
        activities = {
            name: [a.to_dict() for a in state.activities] for name, state in self.groups.items()
        }
        with self._lock:
            self._snapshots = snapshots
            self._activity_snapshots = activities
