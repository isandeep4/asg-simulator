"""M1 scenarios: capacity, zones, replacement, backoff, adoption.

Each test drives the engine with a FakeDriver and a FakeClock, so simulated minutes take
milliseconds.
"""

from __future__ import annotations

from concurrent.futures import Future

import pytest

from asg_sim.engine import CommandError
from asg_sim.model import ActivityStatus, LifecycleState
from tests.conftest import Sim, make_config


def test_starts_with_desired_capacity_spread_over_zones(sim_factory):
    sim = sim_factory(desiredCapacity=3)

    sim.tick()
    assert [i.lifecycle for i in sim.active()] == [LifecycleState.PENDING] * 3
    assert sim.az_counts() == {"a": 1, "b": 1, "c": 1}

    sim.tick()  # containers are running now
    assert len(sim.in_service()) == 3
    launches = sim.activities("launch")
    assert [a.status for a in launches] == [ActivityStatus.SUCCESSFUL] * 3


def test_desired_capacity_defaults_to_min_size(sim_factory):
    sim = sim_factory(minSize=2, desiredCapacity=None)
    sim.tick(2)
    assert len(sim.in_service()) == 2


def test_set_desired_scales_out_and_balances_zones(sim_factory):
    sim = sim_factory(desiredCapacity=2)
    sim.tick(2)

    future = sim.set_desired(5)
    future.result(timeout=0)  # accepted
    assert sim.state.desired_capacity == 5
    assert len(sim.active()) == 5
    assert sim.az_counts() == {"a": 2, "b": 2, "c": 1}

    sim.tick()
    assert len(sim.in_service()) == 5
    cause = sim.activities("launch")[-1].cause
    assert "user request explicitly set group desired capacity changing the desired capacity from 2 to 5" in cause
    assert "increasing the capacity from 2 to 5" in cause


def test_set_desired_scales_in_from_biggest_zone_oldest_first(sim_factory):
    sim = sim_factory(desiredCapacity=4)
    sim.tick(2)
    # launched in order: 1->a, 2->b, 3->c, 4->a
    assert sim.az_counts() == {"a": 2, "b": 1, "c": 1}

    sim.set_desired(2)

    # zone a was biggest, so its oldest (1) goes first; then all zones tie at 1 and the
    # oldest overall (2, in b) goes
    assert sim.driver.terminated == ["i-00000000000000001", "i-00000000000000002"]
    assert sorted(i.instance_id for i in sim.active()) == ["i-00000000000000003", "i-00000000000000004"]
    assert sim.az_counts() == {"a": 1, "b": 0, "c": 1}
    assert "shrinking the capacity from 4 to 2" in sim.activities("terminate")[0].cause


@pytest.mark.parametrize("value, word", [(7, "above max value 6"), (0, "below min value 1")])
def test_desired_outside_min_max_is_rejected(sim_factory, value, word):
    sim = sim_factory(desiredCapacity=2)
    sim.tick(2)

    future: Future = sim.set_desired(value)

    with pytest.raises(CommandError, match=word):
        future.result(timeout=0)
    assert sim.state.desired_capacity == 2
    assert len(sim.active()) == 2


def test_setting_the_same_desired_capacity_changes_nothing(sim_factory):
    sim = sim_factory(desiredCapacity=2)
    sim.tick(2)
    before = len(sim.state.activities)

    sim.set_desired(2).result(timeout=0)

    assert len(sim.state.activities) == before


def test_removed_container_is_replaced_in_the_same_zone(sim_factory):
    sim = sim_factory(desiredCapacity=3)
    sim.tick(2)
    lost = sim.in_service()[1]  # the one in zone b

    sim.driver.remove(lost.instance_id)
    sim.tick()

    assert lost.lifecycle == LifecycleState.TERMINATED
    assert len(sim.active()) == 3
    assert sim.az_counts() == {"a": 1, "b": 1, "c": 1}
    terminate = sim.activities("terminate")[-1]
    assert terminate.instance_id == lost.instance_id
    assert "container was removed outside the simulator" in terminate.cause
    newest_launch = sim.activities("launch")[-1]
    assert "increasing the capacity from 2 to 3" in newest_launch.cause

    sim.tick()
    assert len(sim.in_service()) == 3


def test_crashed_container_is_cleaned_up_and_replaced(sim_factory):
    sim = sim_factory(desiredCapacity=2)
    sim.tick(2)
    crashed = sim.in_service()[0]

    sim.driver.crash(crashed.instance_id)
    sim.tick(2)

    assert crashed.instance_id in sim.driver.terminated  # the exited container was removed
    assert len(sim.in_service()) == 2
    assert crashed.instance_id not in {i.instance_id for i in sim.active()}


def test_pending_instance_stays_pending_until_its_container_runs():
    sim = Sim(make_config(desiredCapacity=1))
    sim.driver.start_delay = 5

    sim.tick()
    assert sim.active()[0].lifecycle == LifecycleState.PENDING
    sim.tick(4)
    assert sim.active()[0].lifecycle == LifecycleState.PENDING
    assert sim.activities("launch")[0].status == ActivityStatus.IN_PROGRESS
    sim.tick()
    assert sim.active()[0].lifecycle == LifecycleState.IN_SERVICE
    assert sim.activities("launch")[0].status == ActivityStatus.SUCCESSFUL


def test_failed_launches_back_off_exponentially(sim_factory):
    sim = sim_factory(desiredCapacity=1)
    sim.driver.fail_next_launches(3, "image not found")

    sim.run_for(80)

    attempt_times = [t - sim.clock.start for t, _, _ in sim.driver.launch_attempts]
    assert attempt_times == [0, 10, 30, 70]  # gaps of 10, 20, 40 seconds
    launches = sim.activities("launch")
    assert [a.status for a in launches] == [ActivityStatus.FAILED] * 3 + [ActivityStatus.SUCCESSFUL]
    assert "image not found" in launches[0].status_message
    assert "Retrying in 10 seconds" in launches[0].status_message
    assert len(sim.in_service()) == 1


def test_backoff_is_capped_at_five_minutes(sim_factory):
    sim = sim_factory(desiredCapacity=1)
    sim.driver.fail_next_launches(100)

    sim.run_for(1500)

    gaps = [b[0] - a[0] for a, b in zip(sim.driver.launch_attempts, sim.driver.launch_attempts[1:])]
    assert gaps[:6] == [10, 20, 40, 80, 160, 300]
    assert set(gaps[6:]) == {300}


def test_a_failed_launch_does_not_try_the_rest_in_the_same_tick(sim_factory):
    sim = sim_factory(desiredCapacity=3)
    sim.driver.fail_next_launches(1)

    sim.tick()

    assert len(sim.driver.launch_attempts) == 1


def test_restarted_engine_adopts_running_containers():
    sim = Sim(make_config(desiredCapacity=3))
    sim.tick(2)
    ids = sorted(i.instance_id for i in sim.in_service())
    attempts_before = len(sim.driver.launch_attempts)

    sim.engine = sim.new_engine()  # like stopping and starting `asg run`
    sim.tick()

    assert sorted(i.instance_id for i in sim.in_service()) == ids
    assert len(sim.driver.launch_attempts) == attempts_before  # nothing new launched
    assert [a.status for a in sim.activities("adopt")] == [ActivityStatus.SUCCESSFUL] * 3


def test_adopted_extra_containers_are_scaled_in():
    sim = Sim(make_config(desiredCapacity=1))
    for n, az in enumerate(["a", "b", "c"], start=1):
        sim.driver.add_running("web", f"i-old{n}", az, launched_at=sim.clock.now() - 100 + n)

    sim.tick()

    assert len(sim.active()) == 1
    assert sorted(sim.driver.terminated) == ["i-old1", "i-old2"]  # the oldest go first


def test_exited_leftover_containers_are_removed_not_adopted():
    sim = Sim(make_config(desiredCapacity=1))
    sim.driver.add_running("web", "i-dead", "a")
    sim.driver.crash("i-dead")

    sim.tick()

    assert "i-dead" in sim.driver.terminated
    assert not sim.activities("adopt")


def test_zones_are_rebalanced_launching_before_terminating():
    sim = Sim(make_config(desiredCapacity=3))
    for n in range(1, 4):
        sim.driver.add_running("web", f"i-a{n}", "a", launched_at=sim.clock.now() - 10 + n)

    lowest_in_service = 3
    for _ in range(10):
        sim.tick()
        lowest_in_service = min(lowest_in_service, len(sim.in_service()))
        assert len(sim.active()) <= 4  # at most one above desired while rebalancing

    assert sim.az_counts() == {"a": 1, "b": 1, "c": 1}
    assert lowest_in_service >= 3  # capacity never dropped
    assert sim.driver.terminated == ["i-a1", "i-a2"]  # oldest in the crowded zone first
    assert "balancing the group's zones" in sim.activities("launch")[0].cause


def test_instances_in_a_zone_no_longer_configured_are_moved():
    sim = Sim(make_config(desiredCapacity=2, availabilityZones=["a", "b"]))
    sim.driver.add_running("web", "i-in-a", "a")
    sim.driver.add_running("web", "i-in-z", "z")

    sim.tick(4)

    assert sim.az_counts() == {"a": 1, "b": 1}
    assert sim.driver.terminated == ["i-in-z"]


def test_changing_desired_during_rebalance_abandons_it():
    sim = Sim(make_config(desiredCapacity=3))
    for n in range(1, 4):
        sim.driver.add_running("web", f"i-a{n}", "a")
    sim.tick()  # adopts, starts a rebalance launch into b
    first_rebalancer = sim.state.rebalance_instance_id
    assert first_rebalancer is not None

    sim.set_desired(4)

    # The extra instance now simply counts towards the new desired capacity of 4. Zones
    # are still uneven (a:3, b:1), so a new rebalance starts in the same tick.
    assert first_rebalancer in {i.instance_id for i in sim.active()}
    assert sim.state.rebalance_instance_id != first_rebalancer
    assert "desired capacity from 3 to 4" not in sim.activities("launch")[-1].cause
    sim.tick(10)
    assert len(sim.active()) == 4
    assert sim.az_counts() == {"a": 2, "b": 1, "c": 1}


def test_scale_to_zero_and_back(sim_factory):
    sim = sim_factory(minSize=0, desiredCapacity=2)
    sim.tick(2)

    sim.set_desired(0)
    assert sim.active() == []

    sim.set_desired(1)
    sim.tick()
    assert len(sim.in_service()) == 1


def test_terminated_instances_disappear_after_a_minute(sim_factory):
    sim = sim_factory(desiredCapacity=2)
    sim.tick(2)
    sim.set_desired(1)
    assert len(sim.state.instances) == 2  # one Terminated, still visible

    sim.run_for(61)

    assert len(sim.state.instances) == 1


def test_snapshot_reflects_the_last_tick(sim_factory):
    sim = sim_factory(desiredCapacity=2)
    sim.tick(2)

    snap = sim.engine.snapshot("web")

    assert snap["desiredCapacity"] == 2
    assert [i["lifecycleState"] for i in snap["instances"]] == ["InService", "InService"]
    assert snap["azCounts"] == {"a": 1, "b": 1, "c": 0}
    assert sim.engine.snapshot("nope") is None
    acts = sim.engine.activities("web")
    assert acts[0]["statusCode"] == "Successful"
    assert acts[0]["startTime"].startswith("2026-01-01T00:00")
