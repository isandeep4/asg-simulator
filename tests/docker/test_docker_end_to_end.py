"""End-to-end tests with real containers. Run with: pytest -m docker

They build the test app image, so the first run needs to download python:3.12-alpine.
"""

from __future__ import annotations

import json
import secrets
import time
import urllib.request
from pathlib import Path

import pytest

from asg_sim.clock import RealClock
from asg_sim.config import parse_config
from asg_sim.drivers.base import LABEL_AZ, LABEL_GROUP, ContainerState
from asg_sim.engine import Engine

pytestmark = pytest.mark.docker

IMAGE = "asg-sim/test-app:v1"
TESTAPP = Path(__file__).resolve().parents[2] / "testapp"


@pytest.fixture(scope="module")
def driver():
    from asg_sim.drivers.docker_driver import DockerDriver, DriverUnavailable

    try:
        d = DockerDriver()
    except DriverUnavailable as e:
        pytest.skip(str(e))
    d.client.images.build(path=str(TESTAPP), tag=IMAGE, rm=True)
    return d


@pytest.fixture
def group(driver):
    name = f"pytest-{secrets.token_hex(3)}"
    yield name
    driver.remove_group(name)


def make_engine(driver, group, desired=2):
    config = parse_config(
        {
            "groups": [
                {
                    "autoScalingGroupName": group,
                    "minSize": 0,
                    "maxSize": 4,
                    "desiredCapacity": desired,
                    "availabilityZones": ["a", "b"],
                    "launchTemplate": {"image": IMAGE, "cpus": 0.25, "memory": "64m"},
                }
            ]
        }
    )
    return Engine(config, driver, RealClock())


def tick_until(engine, condition, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        engine.tick()
        if condition():
            return
        time.sleep(0.5)
    raise AssertionError("condition not met in time")


def get_json(url):
    deadline = time.time() + 10
    while True:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                return resp.status, json.loads(resp.read())
        except OSError:
            if time.time() > deadline:
                raise
            time.sleep(0.3)


def in_service(engine, group):
    return [i for i in engine.groups[group].active_instances() if i.lifecycle.value == "InService"]


def test_launch_labels_port_mapping_and_app(driver, group):
    engine = make_engine(driver, group)
    tick_until(engine, lambda: len(in_service(engine, group)) == 2)

    containers = driver.client.containers.list(filters={"label": f"{LABEL_GROUP}={group}"})
    assert len(containers) == 2
    assert sorted(c.labels[LABEL_AZ] for c in containers) == ["a", "b"]

    inst = in_service(engine, group)[0]
    assert inst.endpoint.startswith("http://127.0.0.1:")
    status, info = get_json(inst.endpoint + "/")
    assert status == 200
    assert info["instanceId"] == inst.instance_id
    assert info["availabilityZone"] == inst.az
    status, _ = get_json(inst.endpoint + "/health")
    assert status == 200


def test_killed_container_is_replaced(driver, group):
    engine = make_engine(driver, group)
    tick_until(engine, lambda: len(in_service(engine, group)) == 2)
    victim = in_service(engine, group)[0]

    driver.client.containers.get(victim.driver_ref).kill()
    tick_until(
        engine,
        lambda: len(in_service(engine, group)) == 2
        and victim.instance_id not in {i.instance_id for i in in_service(engine, group)},
    )

    remaining = {o.instance_id for o in driver.list(group)}
    assert victim.instance_id not in remaining  # the exited container was removed


def test_restarted_engine_adopts_containers(driver, group):
    first = make_engine(driver, group)
    tick_until(first, lambda: len(in_service(first, group)) == 2)
    ids = {i.instance_id for i in in_service(first, group)}

    second = make_engine(driver, group)
    second.tick()

    assert {i.instance_id for i in in_service(second, group)} == ids
    assert all(o.state == ContainerState.RUNNING for o in driver.list(group))
    assert {o.instance_id for o in driver.list(group)} == ids


def test_missing_image_fails_the_launch(driver, group):
    config = parse_config(
        {
            "groups": [
                {
                    "autoScalingGroupName": group,
                    "minSize": 1,
                    "maxSize": 1,
                    "availabilityZones": ["a"],
                    "launchTemplate": {"image": "asg-sim/does-not-exist:v0"},
                }
            ]
        }
    )
    engine = Engine(config, driver, RealClock())
    engine.tick()
    act = engine.groups[group].activities[0]
    assert act.status.value == "Failed"
    assert "not found locally" in act.status_message
    assert driver.list(group) == []  # no half-created container left behind
