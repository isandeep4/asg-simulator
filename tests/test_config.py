from __future__ import annotations

import pytest

from asg_sim.config import ConfigError, load_config, parse_config

BASE = {
    "autoScalingGroupName": "web",
    "minSize": 1,
    "maxSize": 4,
    "availabilityZones": ["a", "b"],
    "launchTemplate": {"image": "asg-sim/test-app:v1"},
}


def config_with(**overrides):
    group = dict(BASE)
    group.update(overrides)
    return {"groups": [group]}


def test_example_config_loads():
    config = load_config("examples/asg.yaml")
    group = config.groups[0]
    assert group.name == "web"
    assert (group.min_size, group.max_size, group.initial_desired) == (1, 6, 2)
    assert group.launch_template.cpus == 0.5


def test_defaults():
    config = parse_config(config_with())
    assert config.tick_interval == 1
    assert config.api_port == 8765
    group = config.groups[0]
    assert group.initial_desired == 1  # minSize when desiredCapacity is left out
    assert group.launch_template.version == 1
    assert group.launch_template.port == 8080


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"minSize": 5}, "minSize (5) must not be greater than maxSize (4)"),
        ({"desiredCapacity": 9}, "desiredCapacity (9) must be between minSize (1) and maxSize (4)"),
        ({"availabilityZones": ["a", "a"]}, "availabilityZones has duplicates"),
        ({"availabilityZones": []}, "groups.0.availabilityZones"),
        ({"minsize": 1}, "groups.0.minsize: Extra inputs are not permitted"),
        ({"autoScalingGroupName": "has space"}, "groups.0.autoScalingGroupName"),
    ],
)
def test_invalid_configs_name_the_problem(overrides, message):
    with pytest.raises(ConfigError) as err:
        parse_config(config_with(**overrides))
    assert message in str(err.value)


def test_group_names_must_be_unique():
    with pytest.raises(ConfigError, match="must be unique"):
        parse_config({"groups": [BASE, BASE]})


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "nope.yaml")


def test_bad_yaml(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("groups: [unclosed")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(path)
