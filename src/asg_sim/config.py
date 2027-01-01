"""Load and validate asg.yaml.

Field names in YAML follow the AWS Auto Scaling API (camelCase). In Python they are
snake_case: ``minSize`` in YAML is ``min_size`` here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic.alias_generators import to_camel


class ConfigError(Exception):
    """The config file is missing, is not valid YAML, or breaks a rule."""


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",  # a typo such as "minsize" is an error, not silently ignored
        frozen=True,
    )


class LaunchTemplate(_Model):
    image: str = Field(min_length=1)
    version: int = Field(1, ge=1)
    port: int = Field(8080, ge=1, le=65535)
    cpus: float = Field(0.5, gt=0)
    memory: str = "128m"
    env: Dict[str, str] = Field(default_factory=dict)
    command: Optional[List[str]] = None


class GroupConfig(_Model):
    # Docker container names allow only these characters, and the name is part of them.
    auto_scaling_group_name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
    min_size: int = Field(ge=0)
    max_size: int = Field(ge=0)
    desired_capacity: Optional[int] = Field(None, ge=0)
    availability_zones: List[str] = Field(min_length=1)
    launch_template: LaunchTemplate

    @model_validator(mode="after")
    def _check_sizes_and_zones(self) -> "GroupConfig":
        if self.min_size > self.max_size:
            raise ValueError(f"minSize ({self.min_size}) must not be greater than maxSize ({self.max_size})")
        if self.desired_capacity is not None and not (
            self.min_size <= self.desired_capacity <= self.max_size
        ):
            raise ValueError(
                f"desiredCapacity ({self.desired_capacity}) must be between "
                f"minSize ({self.min_size}) and maxSize ({self.max_size})"
            )
        if len(set(self.availability_zones)) != len(self.availability_zones):
            raise ValueError(f"availabilityZones has duplicates: {self.availability_zones}")
        return self

    @property
    def name(self) -> str:
        return self.auto_scaling_group_name

    @property
    def initial_desired(self) -> int:
        """Like AWS: when desiredCapacity is left out, the group starts at minSize."""
        return self.min_size if self.desired_capacity is None else self.desired_capacity


class Config(_Model):
    tick_interval: float = Field(1.0, gt=0)
    api_port: int = Field(8765, ge=0, le=65535)
    groups: List[GroupConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_unique_names(self) -> "Config":
        names = [g.name for g in self.groups]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"autoScalingGroupName must be unique, repeated: {duplicates}")
        return self

    def group(self, name: str) -> GroupConfig:
        for g in self.groups:
            if g.name == name:
                return g
        raise KeyError(name)


def parse_config(data: object) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("config must be a YAML mapping with a 'groups' list")
    try:
        return Config.model_validate(data)
    except ValidationError as e:
        raise ConfigError(_format_errors(e)) from None


def load_config(path: Union[str, Path]) -> Config:
    path = Path(path)
    try:
        text = path.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{path} is not valid YAML: {e}") from None
    try:
        return parse_config(data)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None


def _format_errors(error: ValidationError) -> str:
    lines = ["invalid config:"]
    for err in error.errors():
        location = ".".join(str(part) for part in err["loc"]) or "(top level)"
        message = err["msg"].removeprefix("Value error, ")
        lines.append(f"  {location}: {message}")
    return "\n".join(lines)
