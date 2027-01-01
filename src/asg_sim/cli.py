"""The `asg` command."""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
import urllib.error
import urllib.request
from datetime import datetime
from typing import List, Optional, Sequence

import click

from .clock import RealClock
from .config import ConfigError, load_config
from .model import Activity

DEFAULT_API = "http://127.0.0.1:8765"


# ---------------------------------------------------------------------- API client


class ApiError(click.ClickException):
    pass


def _api_url(ctx: click.Context) -> str:
    return ctx.obj["api"]


def _request(api: str, method: str, path: str, body: Optional[dict] = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(api + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            message = json.loads(e.read()).get("error", e.reason)
        except ValueError:
            message = e.reason
        raise ApiError(message) from None
    except (urllib.error.URLError, ConnectionError):
        raise ApiError(f"engine not running at {api}; start it with: asg run <config.yaml>") from None


def _resolve_group(api: str, group: Optional[str]) -> str:
    if group:
        return group
    groups = _request(api, "GET", "/groups")["groups"]
    if len(groups) == 1:
        return groups[0]
    raise click.UsageError(f"the engine runs several groups, choose one with -g: {', '.join(groups)}")


# ---------------------------------------------------------------------- output helpers


def _table(headers: Sequence[str], rows: List[Sequence[object]]) -> str:
    cells = [[str(h) for h in headers]] + [["" if c is None else str(c) for c in r] for r in rows]
    widths = [max(len(row[i]) for row in cells) for i in range(len(headers))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in cells]
    return "\n".join(lines)


_STATUS_COLOURS = {"Successful": "green", "Failed": "red", "Cancelled": "yellow", "InProgress": "cyan"}


def _print_activity(group: str, act: Activity) -> None:
    """Live activity output for `asg run`."""
    if act.status.value == "InProgress" and act.kind != "launch":
        return  # terminations and adoptions finish in the same tick; print the result only
    when = datetime.now().strftime("%H:%M:%S")
    status = click.style(f"{act.status.value:<10}", fg=_STATUS_COLOURS.get(act.status.value))
    line = f"{when}  [{group}] {status} {act.description}"
    if act.status_message:
        line += f"  ({act.status_message})"
    click.echo(line)


# ---------------------------------------------------------------------- commands


@click.group()
@click.option(
    "--api",
    default=lambda: os.environ.get("ASG_API", DEFAULT_API),
    show_default=DEFAULT_API,
    help="URL of a running engine's API (or set ASG_API).",
)
@click.pass_context
def main(ctx: click.Context, api: str) -> None:
    """Local simulator of AWS EC2 Auto Scaling Groups."""
    ctx.ensure_object(dict)
    ctx.obj["api"] = api.rstrip("/")


@main.command()
@click.argument("config_path", type=click.Path(dir_okay=False))
@click.option("--clean", is_flag=True, help="Remove the groups' existing containers first.")
@click.option("--port", type=int, default=None, help="API port (default: apiPort from the config, 8765).")
@click.option("-v", "--verbose", is_flag=True, help="Show debug logging.")
def run(config_path: str, clean: bool, port: Optional[int], verbose: bool) -> None:
    """Start the engine with CONFIG_PATH and run until Ctrl-C."""
    from .api import start_api
    from .drivers.docker_driver import DockerDriver, DriverUnavailable
    from .engine import Engine

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        config = load_config(config_path)
    except ConfigError as e:
        raise click.ClickException(str(e)) from None
    try:
        driver = DockerDriver()
    except DriverUnavailable as e:
        raise click.ClickException(str(e)) from None

    if clean:
        for g in config.groups:
            removed = driver.remove_group(g.name)
            click.echo(f"Removed {removed} existing container(s) of group {g.name}.")

    engine = Engine(config, driver, RealClock(), on_activity=_print_activity)
    api_port = config.api_port if port is None else port
    try:
        server = start_api(engine, api_port)
    except OSError as e:
        raise click.ClickException(f"cannot listen on 127.0.0.1:{api_port}: {e.strerror}") from None

    for g in config.groups:
        click.echo(
            f"Group {g.name}: min {g.min_size}, max {g.max_size}, desired {g.initial_desired}, "
            f"zones {', '.join(g.availability_zones)}, image {g.launch_template.image}"
        )
    click.echo(f"API on http://127.0.0.1:{server.port}. Press Ctrl-C to stop.\n")

    stop = threading.Event()
    # `kill <pid>` (SIGTERM) stops the engine the same way as Ctrl-C.
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        engine.run(stop)
    except KeyboardInterrupt:
        stop.set()
    finally:
        server.shutdown()
    click.echo("\nStopped. Containers are left running and are adopted by the next `asg run`; "
               "remove them with `asg down`.")


@main.command()
@click.option("-g", "--group", help="Group name (optional when the engine runs one group).")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
@click.pass_context
def describe(ctx: click.Context, group: Optional[str], as_json: bool) -> None:
    """Show the group and its instances (like describe-auto-scaling-groups)."""
    api = _api_url(ctx)
    name = _resolve_group(api, group)
    snap = _request(api, "GET", f"/groups/{name}")
    if as_json:
        click.echo(json.dumps(snap, indent=2))
        return
    zones = "  ".join(f"{az}:{n}" for az, n in snap["azCounts"].items())
    click.echo(
        f"{snap['autoScalingGroupName']}  min {snap['minSize']}  max {snap['maxSize']}  "
        f"desired {snap['desiredCapacity']}  zones {zones}  "
        f"template {snap['launchTemplate']['image']} v{snap['launchTemplate']['version']}\n"
    )
    rows = [
        (i["instanceId"], i["availabilityZone"], i["lifecycleState"], i["launchTemplateVersion"],
         i["launchTime"], i["endpoint"])
        for i in snap["instances"]
    ]
    if rows:
        click.echo(_table(["INSTANCE", "AZ", "STATE", "VERSION", "LAUNCHED", "ENDPOINT"], rows))
    else:
        click.echo("No instances.")


@main.command("set-desired")
@click.argument("capacity", type=click.IntRange(min=0))
@click.option("-g", "--group", help="Group name (optional when the engine runs one group).")
@click.pass_context
def set_desired(ctx: click.Context, capacity: int, group: Optional[str]) -> None:
    """Set the desired capacity (like set-desired-capacity)."""
    api = _api_url(ctx)
    name = _resolve_group(api, group)
    _request(api, "PUT", f"/groups/{name}/desired", {"desiredCapacity": capacity})
    click.echo(f"{name}: desired capacity set to {capacity}")


@main.command()
@click.option("-g", "--group", help="Group name (optional when the engine runs one group).")
@click.option("-n", "--limit", type=click.IntRange(min=1), default=20, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
@click.pass_context
def activities(ctx: click.Context, group: Optional[str], limit: int, as_json: bool) -> None:
    """Show recent scaling activities, newest first (like describe-scaling-activities)."""
    api = _api_url(ctx)
    name = _resolve_group(api, group)
    acts = _request(api, "GET", f"/groups/{name}/activities")["activities"][:limit]
    if as_json:
        click.echo(json.dumps(acts, indent=2))
        return
    if not acts:
        click.echo("No activities yet.")
        return
    for a in acts:
        status = click.style(f"{a['statusCode']:<10}", fg=_STATUS_COLOURS.get(a["statusCode"]))
        click.echo(f"{a['startTime']}  {status} {a['description']}")
        click.echo(f"    Cause: {a['cause']}")
        if a["statusMessage"]:
            click.echo(f"    Status: {a['statusMessage']}")


@main.command()
@click.option("-g", "--group", help="Only this group (default: every simulator container).")
@click.option("--force", is_flag=True, help="Go ahead even if the engine is still running.")
@click.pass_context
def down(ctx: click.Context, group: Optional[str], force: bool) -> None:
    """Remove the simulator's containers (and its network, when removing everything)."""
    from .drivers.docker_driver import DockerDriver, DriverUnavailable

    if not force:
        try:
            _request(_api_url(ctx), "GET", "/groups")
        except ApiError:
            pass  # engine not running: safe to go ahead
        else:
            raise click.ClickException(
                "the engine is still running and would launch replacements; "
                "stop it first (Ctrl-C) or use --force"
            )
    try:
        driver = DockerDriver()
    except DriverUnavailable as e:
        raise click.ClickException(str(e)) from None
    if group:
        removed = driver.remove_group(group)
        click.echo(f"Removed {removed} container(s) of group {group}.")
    else:
        removed = driver.remove_all()
        driver.remove_network()
        click.echo(f"Removed {removed} container(s) and the asg-sim network.")


if __name__ == "__main__":
    main()
