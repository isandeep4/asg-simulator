# ASG Simulator

A local simulator of **AWS EC2 Auto Scaling Groups** that runs on your laptop with Docker.
Each "instance" is a Docker container. A Python engine implements the ASG control loop
(scaling policies, health replacement and instance refresh), so you can watch and test
ASG behaviour without an AWS account or Kubernetes.

> **This is a model of ASG behaviour, not AWS itself.** It is built to learn, prototype
> platform logic and test application elasticity. Check exact AWS timings and edge cases
> against the real service before relying on them.

## What it simulates

| AWS ASG feature | Status | Notes |
|---|---|---|
| Min / max / desired capacity | Done (M1) | Desired outside `[min, max]` is rejected, as in AWS |
| Availability zone balancing | Done (M1) | Zones are labels (`a`, `b`, `c`) on containers; rebalancing launches before it terminates |
| Launch templates + versions | Done (M1) | Image, env, command, version number |
| EC2 health checks | Planned (M2) | Container state: running / exited / restarting |
| ELB health checks | Planned (M2) | HTTP poll of `/health` on each instance |
| Health check grace period | Planned (M2) | New instances are not health-checked until it expires |
| Unhealthy instance replacement | Planned (M2) | Terminate first, then launch a replacement |
| Target tracking scaling | Planned (M3) | e.g. keep average CPU at 50% |
| Step scaling | Planned (M3) | Alarm thresholds + evaluation periods |
| Simple scaling + cooldown | Planned (M3) | |
| Default instance warmup | Planned (M3) | New instances are left out of metrics while warming up |
| Termination policies | Planned (M3) | Default: AZ balance → oldest template → oldest instance |
| Scale-in protection | Planned (M3) | Per instance |
| Instance refresh | Planned (M4) | Min/max healthy %, checkpoints, skip matching, rollback |
| Scaling activities log | Done (M1) | Like `DescribeScalingActivities` |
| Lifecycle hooks | Later | `Pending:Wait` / `Terminating:Wait` |
| Warm pools, mixed instances, Spot | Out of scope | |

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how it works.

## Prerequisites

- **Docker Desktop** running (`docker ps` works).
- **Python 3.9+**. The macOS system Python (3.9) works.
- Optional: [`hey`](https://github.com/rakyll/hey) or [`k6`](https://k6.io) for load
  generation (`brew install hey`).

## Quick start

```bash
cd asg-simulator
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Build the test application image (exposes /health, /burn-cpu, /metrics)
docker build -t asg-sim/test-app:v1 testapp/

# Start the engine with the example config (runs in the foreground, logs activities)
asg run examples/asg.yaml
```

In a second terminal:

```bash
asg describe                   # instances, zones, state, template version, endpoint
asg activities                 # scaling activity history
asg set-desired 4              # like aws autoscaling set-desired-capacity
docker kill asg-web-<instance-id>   # simulate a crashed instance → watch replacement
curl http://127.0.0.1:<port>/  # talk to an instance (port from asg describe)
```

Stop the engine with Ctrl-C. Containers keep running and the next `asg run` adopts
them. `asg down` removes them.

Coming in later milestones:

```bash
asg sick <instance-id>         # M2: make /health fail → watch ELB-style replacement
asg load --cpu 90 --for 120s   # M3: make instances busy → watch target tracking scale out
asg start-refresh --min-healthy 75   # M4
```

## Running the tests

```bash
pytest                 # fast scenario tests using FakeDriver + fake clock (no Docker)
pytest -m docker       # slower end-to-end tests that start real containers
```

The scenario tests read like specs, for example:

- *"With target 50% CPU and load at 90% on 2 instances, desired becomes 4 after the
  evaluation period, and not before."*
- *"A killed instance is replaced within one tick after the grace period, and the
  activity log records the termination and the launch."*
- *"An instance refresh with minHealthyPercentage 75 on 4 instances never has fewer
  than 3 InService instances."*

## Project layout

```
asg-simulator/
├── README.md
├── pyproject.toml
├── docs/
│   └── ARCHITECTURE.md
├── examples/
│   └── asg.yaml              # example ASG definition
├── src/asg_sim/
│   ├── config.py             # loads and validates asg.yaml
│   ├── model.py              # Instance, LifecycleState, Activity, LaunchTemplate
│   ├── clock.py              # RealClock / FakeClock
│   ├── engine.py             # the control loop (tick)
│   ├── health.py             # EC2 + ELB health checks, grace period
│   ├── policies/
│   │   ├── target_tracking.py
│   │   ├── step.py
│   │   └── simple.py
│   ├── termination.py        # termination policy + scale-in protection
│   ├── refresh.py            # instance refresh state machine
│   ├── metrics.py            # metric collection + rolling windows
│   ├── drivers/
│   │   ├── base.py           # Driver interface
│   │   ├── docker_driver.py  # real containers
│   │   └── fake_driver.py    # in-memory, for tests
│   ├── api.py                # small local HTTP API the CLI talks to
│   └── cli.py                # `asg` command
├── testapp/                  # tiny HTTP app used as the "instance" workload
│   ├── Dockerfile
│   └── app.py
└── tests/
    ├── scenarios/            # FakeDriver + FakeClock behaviour tests
    └── docker/               # end-to-end tests with real containers
```

## Roadmap

| Milestone | Scope |
|---|---|
| **M1: Capacity** | Config, model, engine loop, FakeDriver, DockerDriver, AZ balancing, activity log, CLI `run / describe / set-desired / activities` |
| **M2: Health** | EC2 + ELB health checks, grace period, unhealthy replacement, `asg sick` |
| **M3: Scaling** | Metrics, target tracking, step, simple, cooldowns, warmup, termination policies, scale-in protection, `asg load` |
| **M4: Instance refresh** | Batches by min/max healthy %, warmup gating, checkpoints, skip matching, rollback |
| **M5: Extras** | Lifecycle hooks, a simple load balancer in front of instances (e.g. Traefik), web dashboard |

## Mapping to the platform "ASG type"

The simulator's `asg.yaml` uses the same field names as the AWS Auto Scaling API
(`minSize`, `maxSize`, `desiredCapacity`, `healthCheckGracePeriod`, …). A platform
type for real AWS (a Crossplane Composition or a Terraform module) can take the same
inputs, so one definition can be tried locally first and then deployed to AWS.
