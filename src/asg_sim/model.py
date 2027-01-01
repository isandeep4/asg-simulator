"""Data types shared by the engine, API and CLI."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .config import GroupConfig


class LifecycleState(str, enum.Enum):
    PENDING = "Pending"
    IN_SERVICE = "InService"
    TERMINATING = "Terminating"
    TERMINATED = "Terminated"


# Instances in these states count towards desired capacity.
ACTIVE_STATES = (LifecycleState.PENDING, LifecycleState.IN_SERVICE)


class ActivityStatus(str, enum.Enum):
    IN_PROGRESS = "InProgress"
    SUCCESSFUL = "Successful"
    FAILED = "Failed"
    CANCELLED = "Cancelled"


def iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Instance:
    instance_id: str
    az: str
    template_version: int
    lifecycle: LifecycleState
    launched_at: float
    launch_seq: int  # tie-breaker for "oldest" when launch times are equal
    driver_ref: str
    endpoint: Optional[str] = None
    in_service_at: Optional[float] = None
    terminated_at: Optional[float] = None

    @property
    def active(self) -> bool:
        return self.lifecycle in ACTIVE_STATES

    def to_dict(self) -> dict:
        return {
            "instanceId": self.instance_id,
            "availabilityZone": self.az,
            "lifecycleState": self.lifecycle.value,
            "launchTemplateVersion": self.template_version,
            "launchTime": iso(self.launched_at),
            "endpoint": self.endpoint,
        }


@dataclass
class Activity:
    activity_id: str
    description: str
    cause: str
    status: ActivityStatus
    start_time: float
    end_time: Optional[float] = None
    status_message: str = ""
    instance_id: Optional[str] = None
    kind: str = ""  # "launch", "terminate" or "adopt"

    def to_dict(self) -> dict:
        return {
            "activityId": self.activity_id,
            "description": self.description,
            "cause": self.cause,
            "statusCode": self.status.value,
            "statusMessage": self.status_message,
            "startTime": iso(self.start_time),
            "endTime": iso(self.end_time),
        }


@dataclass
class GroupState:
    config: GroupConfig
    desired_capacity: int
    instances: Dict[str, Instance] = field(default_factory=dict)
    activities: List[Activity] = field(default_factory=list)  # newest first
    launch_failures: int = 0
    next_launch_allowed: float = 0.0
    # Why capacity is changing, e.g. "a user request ... from 2 to 4". Added to the cause
    # of each launch or termination until the group reaches desired capacity.
    capacity_cause: Optional[str] = None
    # The extra instance launched to rebalance zones, while it is starting.
    rebalance_instance_id: Optional[str] = None

    @property
    def name(self) -> str:
        return self.config.name

    def active_instances(self) -> List[Instance]:
        return sorted((i for i in self.instances.values() if i.active), key=lambda i: i.launch_seq)

    def az_counts(self) -> Dict[str, int]:
        """Active instances per configured zone, in config order, zones with 0 included."""
        counts = {az: 0 for az in self.config.availability_zones}
        for inst in self.active_instances():
            if inst.az in counts:
                counts[inst.az] += 1
        return counts

    def to_dict(self) -> dict:
        return {
            "autoScalingGroupName": self.name,
            "minSize": self.config.min_size,
            "maxSize": self.config.max_size,
            "desiredCapacity": self.desired_capacity,
            "availabilityZones": list(self.config.availability_zones),
            "launchTemplate": {
                "image": self.config.launch_template.image,
                "version": self.config.launch_template.version,
            },
            "instances": [
                i.to_dict() for i in sorted(self.instances.values(), key=lambda i: i.launch_seq)
            ],
            "azCounts": self.az_counts(),
        }
