"""The API and CLI against a running engine (FakeDriver, real threads, no Docker)."""

from __future__ import annotations

import json
import threading
import time
import urllib.request

import pytest
from click.testing import CliRunner

from asg_sim.api import start_api
from asg_sim.cli import main
from asg_sim.clock import RealClock
from asg_sim.config import parse_config
from asg_sim.drivers.fake_driver import FakeDriver
from asg_sim.engine import Engine


@pytest.fixture
def running_engine():
    config = parse_config(
        {
            "tickInterval": 0.02,
            "groups": [
                {
                    "autoScalingGroupName": "web",
                    "minSize": 1,
                    "maxSize": 5,
                    "desiredCapacity": 2,
                    "availabilityZones": ["a", "b"],
                    "launchTemplate": {"image": "img"},
                }
            ],
        }
    )
    clock = RealClock()
    engine = Engine(config, FakeDriver(clock), clock)
    server = start_api(engine, port=0)
    stop = threading.Event()
    thread = threading.Thread(target=engine.run, args=(stop,), daemon=True)
    thread.start()
    api = f"http://127.0.0.1:{server.port}"
    wait_for(lambda: in_service(api) == 2)
    yield api
    stop.set()
    thread.join(timeout=2)
    server.shutdown()


def get(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read())


def in_service(api):
    return sum(i["lifecycleState"] == "InService" for i in get(f"{api}/groups/web")["instances"])


def wait_for(condition, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def cli(api, *args):
    return CliRunner().invoke(main, ["--api", api, *args])


def test_describe(running_engine):
    result = cli(running_engine, "describe")
    assert result.exit_code == 0, result.output
    assert "web  min 1  max 5  desired 2  zones a:1  b:1" in result.output
    assert result.output.count("InService") == 2


def test_set_desired_and_activities(running_engine):
    result = cli(running_engine, "set-desired", "4")
    assert result.exit_code == 0, result.output
    assert "desired capacity set to 4" in result.output
    wait_for(lambda: in_service(running_engine) == 4)

    result = cli(running_engine, "activities", "-n", "2")
    assert result.exit_code == 0, result.output
    assert result.output.count("Launching a new EC2 instance") == 2
    assert "changing the desired capacity from 2 to 4" in result.output


def test_set_desired_above_max_is_an_error(running_engine):
    result = cli(running_engine, "set-desired", "9")
    assert result.exit_code != 0
    assert "above max value 5" in result.output


def test_unknown_group_is_404(running_engine):
    result = cli(running_engine, "describe", "-g", "nope")
    assert result.exit_code != 0
    assert "group nope not found" in result.output


def test_bad_body_is_400(running_engine):
    req = urllib.request.Request(
        f"{running_engine}/groups/web/desired", data=b'{"desiredCapacity": "three"}', method="PUT"
    )
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 400


def test_engine_not_running_message():
    result = cli("http://127.0.0.1:1", "describe")
    assert result.exit_code != 0
    assert "engine not running" in result.output
