# Architecture

This document describes how the ASG Simulator works: the main parts, the control loop,
the instance lifecycle and how each feature maps onto them. It is the design for the
milestones in the [README](../README.md#roadmap).

## Goals and non-goals

**Goals**

- Behave like an AWS EC2 Auto Scaling Group closely enough to learn from it, prototype platform
  logic and test application elasticity.
- Make every timing rule testable without waiting. A scenario that takes 15 minutes in
  AWS should run in milliseconds in a test.
- Need nothing beyond Docker and Python, with few dependencies.
- Use the AWS Auto Scaling API's field names in config and output.

**Non-goals**

- Matching AWS exactly. Where AWS behaviour is undocumented or depends on timing, we pick
  a simple rule and write it down (see [Known differences](#known-differences-from-aws)).
- Running at scale. The target is 1 to 20 instances on a laptop.
- Calling AWS APIs, or acting as a mock endpoint for the AWS SDK. That could come later.

## Overview

```
            ┌──────────────┐   HTTP (localhost:8765)   ┌───────────────────────────────┐
  you ────► │  asg (CLI)   │ ────────────────────────► │  API (api.py)                 │
            └──────────────┘                           │    reads snapshots,           │
                                                       │    queues commands            │
                                                       └──────────────┬────────────────┘
                                                                      │ command queue
                                                                      ▼
┌──────────┐    ┌──────────────────────────────────────────────────────────────────────┐
│ asg.yaml │──► │  Engine (engine.py): one tick every tickInterval                     │
└──────────┘    │                                                                      │
                │  observe → health → metrics → policies → refresh → reconcile → log   │
                │                                                                      │
                │  GroupState: instances, desired, cooldowns, alarms, refresh, log     │
                └───────┬──────────────────────────────┬───────────────────────────────┘
                        │ Driver interface             │ Clock interface
              ┌─────────┴─────────┐          ┌─────────┴─────────┐
              │ DockerDriver      │          │ RealClock         │
              │ FakeDriver (test) │          │ FakeClock (test)  │
              └─────────┬─────────┘          └───────────────────┘
                        ▼
          Docker containers on network "asg-sim"
          (testapp: /health, /burn-cpu, /metrics)
```

Everything runs in one process. The engine owns all state. The API thread never changes
state directly: it puts commands on a queue, and the engine applies them at the start of
the next tick. This keeps the engine single-threaded and deterministic.

## Core design principles

1. **Reconcile, don't script.** Each tick compares the desired state with what is running
   and takes the smallest safe step towards it. AWS works this way too, and it makes
   crash recovery and restarts free: the next tick fixes whatever is wrong.
2. **Time is injected.** No module calls `time.time()` or `sleep()`. Everything reads
   `clock.now()`. Tests use `FakeClock.advance(seconds)`.
3. **Infrastructure is injected.** The engine only talks to a `Driver`. `FakeDriver` keeps
   instances in memory and lets tests set CPU, crash instances or fail health checks.
4. **Pure decision functions.** Policy, termination and refresh logic are plain functions
   (state in, decision out) with no I/O, so they can be unit-tested in isolation.
5. **Everything visible goes in the activity log.** Each launch, termination, capacity
   change and refresh step is an `Activity`, as in `DescribeScalingActivities`.

## Components

| Module | Responsibility |
|---|---|
| `config.py` | Load `asg.yaml`, validate with pydantic, apply defaults. Field names follow the AWS API. |
| `model.py` | Data types: `Instance`, `LifecycleState`, `HealthStatus`, `LaunchTemplate`, `Activity`, `GroupState`. |
| `clock.py` | `Clock` protocol, `RealClock`, `FakeClock`. |
| `engine.py` | The tick loop. Calls the other modules in a fixed order and applies their decisions through the driver. |
| `health.py` | EC2 checks (container state) and ELB checks (HTTP `/health`), grace period, unhealthy marking. |
| `metrics.py` | Collect per-instance CPU, keep rolling windows, compute group aggregates, leave out warming-up instances. |
| `policies/` | Target tracking, step and simple scaling. Each returns an optional new desired capacity plus a reason. |
| `termination.py` | Pick which instances to terminate on scale-in, and which AZ to launch into on scale-out. |
| `refresh.py` | Instance refresh state machine. |
| `drivers/` | `Driver` interface, Docker and fake implementations. |
| `api.py` | Local HTTP API (stdlib `http.server` + JSON) on `127.0.0.1:8765`. |
| `cli.py` | `asg` command (click). Talks to the API, except `asg run`, which starts the engine. |

Dependencies: `pydantic`, `pyyaml`, `docker` (Docker SDK), `click`. The CLI uses the
standard library for HTTP and plain-text tables. Dev: `pytest`. Python 3.9+.

## Data model

```python
class LifecycleState(Enum):
    PENDING = "Pending"              # container starting, inside grace period
    PENDING_WAIT = "Pending:Wait"    # lifecycle hook (M5)
    IN_SERVICE = "InService"
    TERMINATING = "Terminating"
    TERMINATING_WAIT = "Terminating:Wait"  # lifecycle hook (M5)
    TERMINATED = "Terminated"

class HealthStatus(Enum):
    HEALTHY = "Healthy"
    UNHEALTHY = "Unhealthy"

@dataclass
class Instance:
    instance_id: str              # "i-" + 17 hex chars, like EC2
    az: str                       # "a", "b", "c"
    template_version: int
    lifecycle: LifecycleState
    health: HealthStatus
    launched_at: float            # clock time
    in_service_at: float | None   # set when it leaves Pending
    protected_from_scale_in: bool
    driver_ref: str               # container id
    endpoint: str | None          # "http://127.0.0.1:<port>"

@dataclass
class Activity:
    activity_id: str
    description: str              # "Launching a new EC2 instance: i-0abc..."
    cause: str                    # "At 12:00:03 a user request ... changing desired capacity from 2 to 4"
    status: str                   # InProgress | Successful | Failed | Cancelled
    start_time: float
    end_time: float | None
```

`GroupState` holds the config, `desired_capacity`, the list of instances, cooldown and alarm
state for each policy, the active instance refresh (if any) and the activity log.

### Lifecycle

```
          launch
            │
            ▼
        Pending ──(grace period over and healthy, or container up when no grace period)──► InService
            │                                                                │
            │ container exits / fails to start                               │ unhealthy, scale-in,
            ▼                                                                │ refresh replacement
       Terminating ◄─────────────────────────────────────────────────────────┘
            │  stop container (SIGTERM, then SIGKILL after 10s)
            ▼
        Terminated  (kept in the log, removed from describe after 60s)
```

An instance counts towards desired capacity while it is `Pending` or `InService`. It is
counted as "healthy" for refresh and replacement maths only when `InService` and `Healthy`.

## The tick

`tickInterval` defaults to 1 second. Each tick runs these steps in order. Each step reads
and updates `GroupState`. Steps 3 to 6 never launch or terminate anything: they return
decisions that the engine applies in step 7.

1. **Commands.** Apply queued API commands: set desired, start or cancel a refresh, set
   protection, mark an instance unhealthy (`SetInstanceHealth`).
2. **Observe.** `driver.list(group)` gives what is actually running. Containers the engine
   did not expect are adopted (see [Restart and adoption](#restart-and-adoption)). Instances
   whose container has disappeared are marked unhealthy.
3. **Health** (`health.py`).
   - EC2 check: the container state is not `running` → unhealthy.
   - ELB check (if `healthCheckType: ELB`): `GET /health` with a 2s timeout. AWS's target
     group thresholds are used: `unhealthyThreshold` failures in a row → unhealthy.
   - Instances still inside `healthCheckGracePeriod` are not checked.
   - `Pending` instances that pass and are out of the grace period move to `InService`.
4. **Metrics** (`metrics.py`). Collect CPU for each `InService` instance and add it to a
   rolling window. Leave out instances inside `defaultInstanceWarmup`.
5. **Policies** (`policies/`). Each policy evaluates its alarms against the metric windows
   and may propose a new desired capacity. Rules for combining them:
   - If several policies propose a change, the **largest** capacity wins (as in AWS).
   - The result is clamped to `[minSize, maxSize]`.
   - Simple scaling respects its cooldown. Target tracking and step scaling use warmup
     instead of cooldown.
   - Policies do not run while an instance refresh is replacing instances, unless the
     config says otherwise.
6. **Refresh** (`refresh.py`). If a refresh is active, advance its state machine (see
   [Instance refresh](#instance-refresh-m4)). It returns instances to replace in this tick.
7. **Reconcile** (`engine.py`), in this order:
   1. Terminate `Unhealthy` instances (terminate first, then launch: AWS's default for
      health replacement).
   2. Apply the refresh's terminations and launches.
   3. Compare `count(Pending + InService)` with `desired`:
      - too few → launch the difference, one AZ at a time, choosing the AZ with the
        fewest instances;
      - too many → choose victims with `termination.py` and terminate them.
   4. **AZ rebalancing.** If the AZs differ by more than one instance, launch in the
      smallest AZ first, then terminate in the largest. This is limited to one instance
      per tick, and capacity may go up to 10% above desired while it happens (as in AWS).
8. **Log.** Close finished activities and print new ones to the `asg run` terminal.

Driver calls that fail (for example an image that does not exist) give a `Failed`
activity. The next tick tries again with exponential backoff: 10s, 20s, 40s, up to 5
minutes, which is roughly how AWS behaves when launches fail.

## Health checks (M2)

| Setting | Default | Meaning |
|---|---|---|
| `healthCheckType` | `EC2` | `EC2` = container state only. `ELB` = container state + HTTP check. |
| `healthCheckGracePeriod` | `300` | Seconds after launch before checks start. |
| `elb.path` | `/health` | Path that is polled. |
| `elb.interval` | `10` | Seconds between polls (each instance is polled every N seconds, not every tick). |
| `elb.unhealthyThreshold` | `2` | Failures in a row before unhealthy. |
| `elb.healthyThreshold` | `2` | Successes in a row before a `Pending` instance is healthy. |

`asg sick <id>` calls `POST /admin/sick` on the test app, so its `/health` starts returning
500. That way the ELB check fails for a real reason. `asg set-health <id> Unhealthy` matches
`SetInstanceHealth` and skips the check entirely.

## Metrics (M3)

The metric is **average CPU utilisation** for the group, as a percentage of each
container's CPU limit.

- Each container starts with a CPU limit (`--cpus`, default `0.5`), so a single busy loop
  shows up as 100% and laptop size does not matter.
- `DockerDriver` reads CPU from the Docker stats API (one sample per instance per
  `metrics.interval`, default 5s) and works out the percentage from the change in CPU time.
- `FakeDriver` returns whatever CPU the test set.
- Windows are sized for the longest alarm. A "period" is `metrics.period` seconds (60 in
  AWS, can be shortened for demos), and each period's value is the average of its samples.
- Later, `ALBRequestCountPerTarget` can come from the load balancer in M5.

## Scaling policies (M3)

### Target tracking

Behaves like the two CloudWatch alarms AWS creates for you:

- **High alarm**: metric > target for 3 periods in a row → scale out.
- **Low alarm**: metric < target × 0.9 for 15 periods in a row → scale in.
- New capacity = `ceil(current_in_service × metric / target)`.
- Scale-in only removes one step at a time and is turned off if `disableScaleIn: true`.
- Instances inside warmup are left out of the metric but count towards current capacity,
  so the group does not scale out again for the same load.

### Step scaling

Each alarm has a threshold, a comparison and `evaluationPeriods`. When it fires, the step
that matches how far the metric is beyond the threshold decides the change
(`ChangeInCapacity`, `ExactCapacity` or `PercentChangeInCapacity`, with
`minAdjustmentMagnitude`). It can fire again after each period while the alarm stays on,
but instances still warming up count as already added.

### Simple scaling

Same alarm, a single adjustment, then nothing until `cooldown` (default
`defaultCooldown`, 300s) has passed since the activity finished.

## Termination policy and scale-in protection (M3)

When choosing which instance to terminate, `termination.py` applies these rules in order
(the AWS default policy):

1. Leave out instances with scale-in protection. If every instance is protected, do not
   scale in, and log that.
2. Pick the AZ with the most instances. If there is a tie, use all of the tied AZs.
3. In those AZs, prefer instances on the oldest launch template version.
4. Then prefer instances closest to the next billing hour. The simulator uses "oldest
   launch time" as the stand-in, which is how most people think of it.
5. If there is still a tie, choose at random (seeded in tests).

You can also set `terminationPolicies` to `OldestInstance`, `NewestInstance`,
`OldestLaunchTemplate` or `Default`, and the policies are applied in that order.

Protection only stops **scale-in**. Protected instances are still replaced when they are
unhealthy and still replaced by a refresh, as in AWS.

## Instance refresh (M4)

```
           start
             │
             ▼
  ┌──► InProgress ──── batch done & checkpoint reached ───► Paused (checkpointDelay) ──┐
  │          │                                                                         │
  │          ├── every instance on the new version ──► Successful                      │
  │          ├── cancel ──────────────────────────────► Cancelled                      │
  │          └── replacements fail N times ─┬─► Failed                                 │
  │                                         └─► RollbackInProgress ─► RollbackSuccessful
  └────────────────────────────────────────────────────────────────────────────────────┘
```

On each tick while `InProgress`:

1. **Targets**: instances whose template version differs from the target. With
   `skipMatching: false`, every instance that existed when the refresh started.
2. **Room** (capacity = desired):
   - `min_healthy = ceil(desired × minHealthyPercentage / 100)`
   - `max_total = floor(desired × maxHealthyPercentage / 100)` (default 100)
3. If `max_total > desired` (**launch before terminate**): launch up to
   `max_total − current` replacements, and terminate the same number of old instances once
   the replacements are `InService` and out of warmup.
4. Otherwise (**terminate first**): terminate up to `healthy_in_service − min_healthy`
   old instances (at least 1, as in AWS, even if that dips below the minimum when
   `desired` is small), and let reconcile launch their replacements.
5. A replacement is done when it is `InService`, healthy and out of `instanceWarmup`.
6. `checkpointPercentages`: when the share of instances replaced reaches the next
   checkpoint, pause for `checkpointDelay`.
7. **Rollback** (`autoRollback: true`): if a replacement fails `maxFailedReplacements`
   times in a row (default 3), set the target back to the previous template version and
   run the same algorithm in reverse.

Changing desired capacity during a refresh is allowed. The refresh re-reads `desired`
each tick.

## Drivers

```python
class Driver(Protocol):
    def launch(self, group: str, instance_id: str, az: str,
               template: LaunchTemplate) -> LaunchResult: ...   # container id, endpoint
    def terminate(self, driver_ref: str, grace_seconds: int = 10) -> None: ...
    def list(self, group: str) -> list[ObservedInstance]: ...  # state, labels, endpoint
    def cpu_percent(self, driver_ref: str) -> float | None: ...
```

### DockerDriver

- Containers run on a user-defined bridge network `asg-sim`, named
  `asg-<group>-<instance_id>`.
- **Labels are the source of truth** for adoption: `asg-sim.group`,
  `asg-sim.instance-id`, `asg-sim.az`, `asg-sim.template-version`,
  `asg-sim.launched-at`.
- The AZ is also passed to the app as the `AWS_AVAILABILITY_ZONE` env var, together with
  `INSTANCE_ID`, so the app can report which "instance" it is.
- **macOS networking**: on Docker Desktop the host cannot reach container IPs. Each
  container publishes its app port to a random host port on `127.0.0.1`, and the driver
  reads the mapping back, so the endpoint is `http://127.0.0.1:<port>`.
- Restart policy is `no`: a container that crashes stays exited, so the EC2 check sees it
  and the ASG replaces it. Docker must not hide crashes by restarting containers itself.

### FakeDriver

Keeps instances in a dict. Tests can call `crash(id)`, `set_cpu(id, pct)`,
`set_health(id, ok)`, `fail_next_launches(n)` and `set_start_delay(seconds)`. Launches move
to `running` after the start delay, measured with the shared `FakeClock`.

## Restart and adoption

Engine state is in memory only. When `asg run` starts:

1. It lists containers with `asg-sim.group=<name>`.
2. It adopts each running container as `InService` and rebuilds its `Instance` from the
   labels. Adopted instances skip the grace period, but they are health-checked straight
   away.
3. It removes exited containers.
4. It sets desired capacity to the config value (clamped). Reconcile then scales up or down.

`asg run --clean` removes all containers in the group first. `asg down` removes the
containers and the network.

## API and CLI

The API listens on `127.0.0.1:8765` only. Responses are JSON. Shapes follow the AWS API
where one exists (for example `AutoScalingGroups[0].Instances`).

| Method and path | CLI | AWS equivalent |
|---|---|---|
| `GET /groups/{g}` | `asg describe` | `DescribeAutoScalingGroups` |
| `GET /groups/{g}/activities` | `asg activities` | `DescribeScalingActivities` |
| `PUT /groups/{g}/desired` | `asg set-desired N` | `SetDesiredCapacity` |
| `PUT /groups/{g}/instances/{id}/health` | `asg set-health` | `SetInstanceHealth` |
| `PUT /groups/{g}/instances/{id}/protection` | `asg protect / unprotect` | `SetInstanceProtection` |
| `POST /groups/{g}/refresh` | `asg start-refresh` | `StartInstanceRefresh` |
| `DELETE /groups/{g}/refresh` | `asg cancel-refresh` | `CancelInstanceRefresh` |
| `GET /groups/{g}/refresh` | `asg refreshes` | `DescribeInstanceRefreshes` |
| `PUT /groups/{g}/template` | `asg set-template` | `CreateLaunchTemplateVersion` + update group |
| `POST /groups/{g}/load` | `asg load` | n/a: calls `/burn-cpu` on each instance |
| `POST /groups/{g}/instances/{id}/sick` | `asg sick` | n/a: makes the app's `/health` fail |

When a config has one group, the CLI uses it by default. Otherwise use `-g <name>`.

## Configuration

```yaml
tickInterval: 1          # seconds
groups:
  - autoScalingGroupName: web
    minSize: 1
    maxSize: 6
    desiredCapacity: 2
    availabilityZones: [a, b, c]
    healthCheckType: ELB
    healthCheckGracePeriod: 30      # shorter than AWS's 300 so demos move along
    defaultInstanceWarmup: 30
    defaultCooldown: 60
    terminationPolicies: [Default]
    launchTemplate:
      version: 1
      image: asg-sim/test-app:v1
      port: 8080
      cpus: 0.5
      memory: 128m
      env: {LOG_LEVEL: info}
    elb: {path: /health, interval: 5, unhealthyThreshold: 2, healthyThreshold: 2}
    metrics: {interval: 5, period: 15}   # 15s "periods" instead of 60s for demos
    scalingPolicies:
      - policyName: cpu50
        policyType: TargetTrackingScaling
        targetTrackingConfiguration:
          predefinedMetricType: ASGAverageCPUUtilization
          targetValue: 50
    instanceRefreshDefaults:
      minHealthyPercentage: 90
      maxHealthyPercentage: 100
      instanceWarmup: 30
      skipMatching: true
      autoRollback: true
```

Any duration can be given in seconds, so demos can run faster than AWS. Defaults are the
AWS values. The example config shortens them, and says so in comments.

## Test app

`testapp/app.py` is a stdlib-only Python HTTP server (no dependencies, small image):

| Endpoint | Behaviour |
|---|---|
| `GET /health` | 200, or 500 after `/admin/sick` |
| `GET /` | instance id, AZ and template version (useful behind a load balancer) |
| `POST /burn-cpu?pct=90&seconds=120` | busy-loop worker that keeps CPU near `pct` |
| `POST /admin/sick`, `POST /admin/well` | change health |
| `GET /metrics` | Prometheus text: CPU and requests |
| env `CRASH_AFTER=<s>` | exit after N seconds, to test replacement loops |
| env `FAIL_HEALTH=1` | never healthy, to test refresh rollback |

## Testing strategy

| Layer | Tooling | What it covers |
|---|---|---|
| Unit | pytest | Pure functions: termination order, target tracking maths, refresh batch sizes, config validation |
| Scenario | pytest + `FakeDriver` + `FakeClock` | Behaviour over time, written as specs (see README). Helper: `sim.run_for(seconds)` ticks the engine while advancing the fake clock. |
| Docker | `pytest -m docker` | Real containers: launch, kill, CPU reading, port mapping, adoption after restart. Kept short, and skipped if Docker is not running. |

Each scenario test checks the activity log as well as the final state, because the log
is the user-facing contract.

## Known differences from AWS

Written down so nobody mistakes them for AWS behaviour:

- Alarm evaluation is driven by ticks, not by CloudWatch. There is no metric publishing
  delay and no missing-data handling (missing samples are ignored).
- "Closest to the next billing hour" is replaced by "oldest launch time".
- AZ rebalancing is limited to one instance per tick.
- Zones are labels. There is no zone failure or capacity shortage (it could be added to
  `FakeDriver` as fault injection).
- Launch failure backoff follows the documented pattern, but the exact intervals are a guess.
- State is not durable. Activity history is lost when the engine restarts.

## Open questions

1. **Web dashboard (M5)**: server-rendered with htmx, or a small single page reading the
   same API? Leaning towards htmx, to avoid a JS build step.
2. **Load balancer (M5)**: Traefik with the Docker provider (finds containers by label),
   or a tiny Python reverse proxy that the engine controls (easier to model target group
   deregistration delay)? Leaning towards our own proxy, for that control.
3. **Several groups**: the config already allows a list. Should M1 support more than one
   group, or reject more than one until it is needed?
