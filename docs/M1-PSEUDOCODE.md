# M1 pseudocode: Capacity

M1 scope (from the README roadmap): config, model, clock, engine loop, FakeDriver,
DockerDriver, AZ balancing, activity log, CLI `run / describe / set-desired / activities`.

Not in M1: health checks, grace period, metrics, scaling policies, instance refresh.
So in M1 an instance becomes InService as soon as its container is running. If a container
disappears or exits, M1 simply forgets it and launches a new one. Proper health handling
comes in M2.

---

## 1. Config (`config.py`)

```
STRUCTURE Config
    tickInterval      = 1 second
    apiPort           = 8765
    groups            = list of GroupConfig

STRUCTURE GroupConfig
    autoScalingGroupName
    minSize
    maxSize
    desiredCapacity
    availabilityZones          e.g. [a, b, c]
    launchTemplate             (image, port, cpus, memory, env, version)

FUNCTION load_config(path)
    data = read YAML file at path
    config = parse data into Config, filling in defaults
    FOR each group in config.groups
        CHECK minSize >= 0
        CHECK minSize <= maxSize
        CHECK desiredCapacity is between minSize and maxSize
        CHECK availabilityZones is not empty and has no duplicates
        CHECK group names are unique
    IF any check fails: stop with a clear error naming the field
    RETURN config
```

## 2. Model (`model.py`)

```
ENUM LifecycleState: Pending, InService, Terminating, Terminated

STRUCTURE Instance
    instance_id          "i-" + 17 random hex characters
    az
    template_version
    lifecycle
    launched_at          time from the clock
    driver_ref           container id
    endpoint             "http://127.0.0.1:<port>"

STRUCTURE Activity
    activity_id
    description          "Launching a new EC2 instance: i-0abc..."
    cause                "At 12:00:03Z a user request ... changing the desired capacity from 2 to 4"
    status               InProgress | Successful | Failed
    start_time
    end_time

STRUCTURE GroupState
    config               the GroupConfig
    desired_capacity
    instances            map of instance_id -> Instance
    activities           list of Activity, newest first
    next_launch_allowed  time (used for backoff after failed launches)
    launch_failures      count of failures in a row
```

## 3. Clock (`clock.py`)

```
INTERFACE Clock
    now()             -> seconds
    sleep(seconds)

RealClock
    now()             = system time
    sleep(seconds)    = really wait

FakeClock
    current = 0
    now()             = current
    sleep(seconds)    = current += seconds      (no real waiting)
    advance(seconds)  = current += seconds
```

## 4. Driver interface (`drivers/base.py`)

```
INTERFACE Driver
    launch(group_name, instance_id, az, template) -> (driver_ref, endpoint)
    terminate(driver_ref)
    list(group_name) -> list of ObservedInstance

STRUCTURE ObservedInstance
    driver_ref
    instance_id, az, template_version, launched_at    (read back from labels)
    state                running | starting | exited
    endpoint
```

## 5. FakeDriver (`drivers/fake_driver.py`)

```
FakeDriver(clock)
    containers           = map driver_ref -> fake container
    start_delay          = 0 seconds
    failures_to_inject   = 0

    launch(group, id, az, template)
        IF failures_to_inject > 0
            failures_to_inject -= 1
            RAISE LaunchError("injected failure")
        ref = new id
        containers[ref] = { group, id, az, version, launched_at = clock.now(),
                            ready_at = clock.now() + start_delay }
        RETURN (ref, "http://fake/" + id)

    terminate(ref)
        remove containers[ref]

    list(group)
        FOR each container in this group
            state = running IF clock.now() >= ready_at ELSE starting
            (or exited, if the test called crash())
        RETURN those

    // Test helpers
    crash(instance_id)          mark its container as exited
    remove(instance_id)         delete it, as if someone ran docker rm
    fail_next_launches(n)       failures_to_inject = n
```

## 6. DockerDriver (`drivers/docker_driver.py`)

```
DockerDriver
    on start: create the docker network "asg-sim" if it does not exist

    launch(group, id, az, template)
        container = docker run, detached
            image           template.image
            name            "asg-" + group + "-" + id
            network         "asg-sim"
            cpus, memory    from template
            env             template.env + INSTANCE_ID=id + AWS_AVAILABILITY_ZONE=az
            ports           template.port -> 127.0.0.1:<random free port>
            restart policy  "no"   (a crash must stay visible)
            labels          asg-sim.group=group
                            asg-sim.instance-id=id
                            asg-sim.az=az
                            asg-sim.template-version=template.version
                            asg-sim.launched-at=now
        host_port = read the port mapping back from docker
        RETURN (container.id, "http://127.0.0.1:" + host_port)
        IF docker fails (image missing, etc): RAISE LaunchError(message)

    terminate(ref)
        docker stop ref, 10 second timeout     (SIGTERM, then SIGKILL)
        docker rm ref
        IF container already gone: ignore

    list(group)
        containers = docker ps --all --filter label=asg-sim.group=group
        RETURN each as ObservedInstance, built from its labels and state
```

## 7. Engine (`engine.py`)

### Start-up

```
FUNCTION start_engine(config, driver, clock)
    FOR each group config
        state = new GroupState(desired = group.desiredCapacity)
        adopt_existing(state)
    START api server in a background thread (it only puts commands on the queue)
    LOOP forever
        tick()
        clock.sleep(config.tickInterval)

FUNCTION adopt_existing(state)
    FOR each observed in driver.list(state.name)
        IF observed.state is running
            add Instance from its labels, lifecycle = InService
            log "Adopted existing instance i-..."
        ELSE
            driver.terminate(observed.driver_ref)       // clean up dead leftovers
```

### The tick

```
FUNCTION tick()
    apply_commands()
    FOR each group state
        observe(state)
        reconcile(state)
        finish_activities(state)
```

### Step 1: commands from the API

```
FUNCTION apply_commands()
    WHILE command queue is not empty
        cmd = take next command
        IF cmd is SetDesiredCapacity(group, n)
            IF n < minSize or n > maxSize
                cmd.reply(error "must be between min and max")      // like AWS: rejected, not clamped
            ELSE
                old = state.desired_capacity
                state.desired_capacity = n
                state.pending_cause = "a user request explicitly set group desired capacity
                                       changing the desired capacity from old to n"
                cmd.reply(ok)
```

### Step 2: observe

```
FUNCTION observe(state)
    observed = driver.list(state.name), as a map by instance_id

    FOR each instance in state.instances
        seen = observed[instance.instance_id]
        IF seen is missing OR seen.state is exited
            // M1: just forget it. M2 will do proper health replacement.
            IF seen exists: driver.terminate(seen.driver_ref)
            instance.lifecycle = Terminated
            log activity "Instance i-... was removed outside the simulator"
        ELSE IF instance is Pending AND seen.state is running
            instance.lifecycle = InService

    FOR each seen in observed that is not in state.instances
        adopt it (same as start-up)        // e.g. engine restarted
```

### Step 3: reconcile

```
FUNCTION reconcile(state)
    active = instances that are Pending or InService
    difference = state.desired_capacity - count(active)

    IF difference > 0
        IF clock.now() < state.next_launch_allowed: RETURN      // backing off after failures
        REPEAT difference times
            az = choose_az_for_launch(state)
            launch_instance(state, az)

    ELSE IF difference < 0
        REPEAT -difference times
            victim = choose_instance_to_terminate(state)
            terminate_instance(state, victim)

    ELSE
        rebalance_azs(state)
```

### Launching and terminating

```
FUNCTION launch_instance(state, az)
    id = new instance id
    activity = start activity "Launching a new EC2 instance: " + id, cause = state.pending_cause
    TRY
        (ref, endpoint) = driver.launch(state.name, id, az, template)
        add Instance(id, az, template.version, lifecycle = Pending,
                     launched_at = clock.now(), ref, endpoint)
        activity.status = InProgress        // becomes Successful when InService
        state.launch_failures = 0
    ON LaunchError e
        activity.status = Failed, with e.message
        state.launch_failures += 1
        backoff = min(10 * 2^(launch_failures - 1), 300) seconds     // 10, 20, 40 ... 300
        state.next_launch_allowed = clock.now() + backoff

FUNCTION terminate_instance(state, instance, cause)
    activity = start activity "Terminating EC2 instance: " + id, cause
    instance.lifecycle = Terminating
    driver.terminate(instance.driver_ref)
    instance.lifecycle = Terminated
    activity.status = Successful
```

### AZ choice (simple version for M1; full termination policies come in M3)

```
FUNCTION count_by_az(state)
    RETURN for each configured AZ: number of Pending + InService instances in it
           (AZs with zero instances included)

FUNCTION choose_az_for_launch(state)
    counts = count_by_az(state)
    RETURN the AZ with the lowest count
           (ties: the first in config order, so tests are predictable)

FUNCTION choose_instance_to_terminate(state)
    counts = count_by_az(state)
    biggest = AZs with the highest count
    candidates = active instances in those AZs
    RETURN the candidate with the oldest launched_at

FUNCTION rebalance_azs(state)
    counts = count_by_az(state)
    IF max(counts) - min(counts) <= 1: RETURN          // balanced enough
    // Launch first, then terminate, one instance per tick (AWS launches before terminating)
    IF there is no rebalance launch still Pending
        launch_instance(state, AZ with the lowest count), cause = "rebalancing"
    ELSE IF that launch is now InService
        terminate_instance(state, oldest instance in the AZ with the highest count),
                           cause = "rebalancing"
```

### Activity bookkeeping

```
FUNCTION finish_activities(state)
    FOR each InProgress launch activity
        IF its instance is InService: status = Successful, end_time = now
    remove Terminated instances from state.instances 60 seconds after termination
    keep only the last 1000 activities
    print new or changed activities to the terminal
```

## 8. API (`api.py`)

```
HTTP server on 127.0.0.1:apiPort, JSON in and out

GET  /groups/{g}
    RETURN snapshot: name, min, max, desired, and per instance:
           id, az, lifecycle, template version, endpoint
    (snapshot is copied by the engine at the end of each tick, so reads are safe)

GET  /groups/{g}/activities
    RETURN state.activities, newest first

PUT  /groups/{g}/desired   body {"desiredCapacity": n}
    put SetDesiredCapacity on the queue
    wait for the engine's reply (max 5 seconds)
    RETURN 200, or 400 with the error

Unknown group -> 404
```

## 9. CLI (`cli.py`)

```
asg run <config.yaml> [--clean]
    config = load_config(path)
    IF --clean: remove all containers with label asg-sim.group = each group
    start_engine(config, DockerDriver(), RealClock())
    Ctrl-C: stop the loop, leave containers running (they are adopted next time)

asg describe [-g group]
    GET /groups/{g}, print a table:
    INSTANCE       AZ   STATE       VERSION   ENDPOINT
    i-0a1b2c...    a    InService   1         http://127.0.0.1:52011

asg set-desired <n> [-g group]
    PUT /groups/{g}/desired, print "ok" or the error

asg activities [-g group] [--limit 20]
    GET /groups/{g}/activities, print time, status, description, cause

asg down [-g group]
    remove all containers of the group and the asg-sim network

When the config has one group, -g is optional.
If the API is not reachable: print "engine not running, start it with asg run".
```

## 10. Scenario tests for M1 (FakeDriver + FakeClock)

```
test starts with desired capacity
    config: min 1, max 6, desired 3, AZs a b c
    tick
    -> 3 instances, one in each AZ, all Pending
    tick (containers now running)
    -> all InService, 3 Successful launch activities

test set desired scales out and balances AZs
    start with 2, set desired 5, tick
    -> 5 instances, AZ counts are 2/2/1

test set desired scales in from the biggest AZ, oldest first
    start with 4 (a:2, b:1, c:1), set desired 2
    -> the oldest instance in a is terminated first, then the balance is kept

test desired outside min/max is rejected
    set desired 10 with max 6 -> error, desired unchanged

test a removed container is replaced
    3 running, driver.remove(one), tick
    -> back to 3, activity log shows the removal and a new launch

test failed launches back off
    driver.fail_next_launches(3), desired 1
    -> launch attempts at t=0, 10, 30, 70 (10s, 20s, 40s gaps), the 4th succeeds

test restart adopts existing containers
    run engine with 3 instances, throw the engine away, start a new one on the same driver
    -> it adopts the 3, launches nothing

test AZ rebalancing
    a:3, b:0, c:0 with desired 3 (e.g. adopted that way)
    tick repeatedly -> ends at 1/1/1, never fewer than 3 InService along the way
```

Docker tests (`pytest -m docker`): launch 2 real containers, check the labels and port
mapping, `docker kill` one and see it replaced, restart the engine and see adoption.
