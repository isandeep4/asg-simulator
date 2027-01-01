"""The interface between the engine and whatever runs instances.

The engine only ever asks a driver to launch, terminate and list. It cannot tell whether
it is talking to Docker or to the in-memory FakeDriver used in tests.
"""

from __future__ import annotations

import abc
import enum
from dataclasses import dataclass
from typing import List, Optional

from ..config import LaunchTemplate

# Container labels. They are the record of what each container is, so a restarted
# engine can adopt the containers that are already running.
LABEL_GROUP = "asg-sim.group"
LABEL_INSTANCE_ID = "asg-sim.instance-id"
LABEL_AZ = "asg-sim.az"
LABEL_TEMPLATE_VERSION = "asg-sim.template-version"
LABEL_LAUNCHED_AT = "asg-sim.launched-at"
LABEL_PORT = "asg-sim.port"


class LaunchError(Exception):
    """The instance could not be launched, e.g. the image does not exist."""


class ContainerState(str, enum.Enum):
    STARTING = "starting"
    RUNNING = "running"
    EXITED = "exited"


@dataclass(frozen=True)
class LaunchResult:
    driver_ref: str
    endpoint: Optional[str]


@dataclass(frozen=True)
class ObservedInstance:
    driver_ref: str
    instance_id: str
    az: str
    template_version: int
    launched_at: float
    state: ContainerState
    endpoint: Optional[str]


class Driver(abc.ABC):
    @abc.abstractmethod
    def launch(
        self,
        group: str,
        instance_id: str,
        az: str,
        template: LaunchTemplate,
        launched_at: float,
    ) -> LaunchResult:
        """Start an instance. Raise LaunchError if it cannot be started."""

    @abc.abstractmethod
    def terminate(self, driver_ref: str) -> None:
        """Stop and remove an instance. Do nothing if it is already gone."""

    @abc.abstractmethod
    def list(self, group: str) -> List[ObservedInstance]:
        """Every instance of the group that exists, including exited ones."""
