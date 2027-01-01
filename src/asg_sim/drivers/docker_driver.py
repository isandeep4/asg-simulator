"""Runs each instance as a real Docker container."""

from __future__ import annotations

import logging
import os
from typing import List, Optional

import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound

from ..config import LaunchTemplate
from .base import (
    LABEL_AZ,
    LABEL_GROUP,
    LABEL_INSTANCE_ID,
    LABEL_LAUNCHED_AT,
    LABEL_PORT,
    LABEL_TEMPLATE_VERSION,
    ContainerState,
    Driver,
    LaunchError,
    LaunchResult,
    ObservedInstance,
)

log = logging.getLogger(__name__)

NETWORK = "asg-sim"
STOP_TIMEOUT = 10  # seconds between SIGTERM and SIGKILL, like an EC2 shutdown

_STATES = {
    "created": ContainerState.STARTING,
    "running": ContainerState.RUNNING,
    "paused": ContainerState.RUNNING,  # frozen but present; M2's ELB check will notice
    "restarting": ContainerState.EXITED,
    "removing": ContainerState.EXITED,
    "exited": ContainerState.EXITED,
    "dead": ContainerState.EXITED,
}


class DriverUnavailable(Exception):
    """Docker cannot be reached."""


def connect() -> docker.DockerClient:
    """Connect to Docker, also trying Docker Desktop's per-user socket on macOS."""
    candidates = [None, f"unix://{os.path.expanduser('~/.docker/run/docker.sock')}"]
    for base_url in candidates:
        try:
            client = docker.from_env() if base_url is None else docker.DockerClient(base_url=base_url)
            client.ping()
            return client
        except DockerException:
            continue
    raise DriverUnavailable(
        "cannot connect to Docker. Is Docker Desktop running? (`docker ps` should work)"
    )


class DockerDriver(Driver):
    def __init__(self, client: Optional[docker.DockerClient] = None) -> None:
        self.client = client or connect()
        self._ensure_network()

    def launch(
        self,
        group: str,
        instance_id: str,
        az: str,
        template: LaunchTemplate,
        launched_at: float,
    ) -> LaunchResult:
        port_key = f"{template.port}/tcp"
        env = dict(template.env)
        env.update(
            {
                "INSTANCE_ID": instance_id,
                "AWS_AVAILABILITY_ZONE": az,
                "ASG_NAME": group,
                "LAUNCH_TEMPLATE_VERSION": str(template.version),
                "PORT": str(template.port),
            }
        )
        labels = {
            LABEL_GROUP: group,
            LABEL_INSTANCE_ID: instance_id,
            LABEL_AZ: az,
            LABEL_TEMPLATE_VERSION: str(template.version),
            LABEL_LAUNCHED_AT: repr(launched_at),
            LABEL_PORT: str(template.port),
        }
        # create + start rather than run: run would try to pull a missing image from a
        # registry, which is slow and hides the real problem (the image was not built).
        try:
            container = self.client.containers.create(
                template.image,
                command=template.command,
                name=f"asg-{group}-{instance_id}",
                detach=True,
                network=NETWORK,
                nano_cpus=int(template.cpus * 1e9),
                mem_limit=template.memory,
                environment=env,
                labels=labels,
                # On macOS the host cannot reach container IPs, so publish the app port
                # on a random localhost port and read the mapping back.
                ports={port_key: ("127.0.0.1", None)},
                restart_policy={"Name": "no"},  # crashes must stay visible to the ASG
            )
        except ImageNotFound:
            raise LaunchError(
                f"image {template.image} not found locally; build or pull it first"
            ) from None
        except APIError as e:
            raise LaunchError(f"docker could not create the container: {e.explanation or e}") from None

        try:
            container.start()
            container.reload()
        except APIError as e:
            self._remove_quietly(container.id)
            raise LaunchError(f"docker could not start the container: {e.explanation or e}") from None

        return LaunchResult(driver_ref=container.id, endpoint=_endpoint(container.attrs, template.port))

    def terminate(self, driver_ref: str) -> None:
        try:
            container = self.client.containers.get(driver_ref)
        except NotFound:
            return
        try:
            if container.status == "running":
                container.stop(timeout=STOP_TIMEOUT)
            container.remove(force=True)
        except NotFound:
            pass

    def list(self, group: str) -> List[ObservedInstance]:
        result = []
        containers = self.client.containers.list(all=True, filters={"label": f"{LABEL_GROUP}={group}"})
        for c in containers:
            labels = c.labels or {}
            try:
                port = int(labels.get(LABEL_PORT, "0"))
                observed = ObservedInstance(
                    driver_ref=c.id,
                    instance_id=labels[LABEL_INSTANCE_ID],
                    az=labels[LABEL_AZ],
                    template_version=int(labels[LABEL_TEMPLATE_VERSION]),
                    launched_at=float(labels[LABEL_LAUNCHED_AT]),
                    state=_STATES.get(c.status, ContainerState.EXITED),
                    endpoint=_endpoint(c.attrs, port) if port else None,
                )
            except (KeyError, ValueError):
                log.warning("ignoring container %s: its asg-sim labels are incomplete", c.name)
                continue
            result.append(observed)
        return result

    # Clean-up helpers for `asg run --clean` and `asg down`

    def remove_group(self, group: str) -> int:
        return self._remove_matching(f"{LABEL_GROUP}={group}")

    def remove_all(self) -> int:
        return self._remove_matching(LABEL_GROUP)

    def remove_network(self) -> None:
        for network in self.client.networks.list(names=[NETWORK]):
            try:
                network.remove()
            except APIError as e:
                log.warning("could not remove network %s: %s", NETWORK, e.explanation or e)

    def _remove_matching(self, label_filter: str) -> int:
        containers = self.client.containers.list(all=True, filters={"label": label_filter})
        for c in containers:
            self._remove_quietly(c.id)
        return len(containers)

    def _remove_quietly(self, container_id: str) -> None:
        try:
            self.client.containers.get(container_id).remove(force=True)
        except NotFound:
            pass

    def _ensure_network(self) -> None:
        if not self.client.networks.list(names=[NETWORK]):
            self.client.networks.create(NETWORK, driver="bridge", labels={LABEL_GROUP: ""})


def _endpoint(attrs: dict, port: int) -> Optional[str]:
    ports = (attrs.get("NetworkSettings") or {}).get("Ports") or {}
    bindings = ports.get(f"{port}/tcp")
    if not bindings:
        return None
    return f"http://127.0.0.1:{bindings[0]['HostPort']}"
