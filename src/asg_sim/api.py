"""Small local HTTP API that the CLI talks to.

It never changes engine state directly: reads come from the snapshot the engine
publishes after each tick, and changes are queued as commands.
"""

from __future__ import annotations

import json
import re
import threading
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional, Tuple

from .engine import CommandError, Engine, UnknownGroup

COMMAND_TIMEOUT = 5.0  # seconds to wait for the engine to apply a command

_GROUP = re.compile(r"^/groups/([^/]+)$")
_ACTIVITIES = re.compile(r"^/groups/([^/]+)/activities$")
_DESIRED = re.compile(r"^/groups/([^/]+)/desired$")


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: Tuple[str, int], engine: Engine) -> None:
        self.engine = engine
        super().__init__(address, _Handler)

    @property
    def port(self) -> int:
        return self.server_address[1]


class _Handler(BaseHTTPRequestHandler):
    server: ApiServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass  # keep the `asg run` terminal for activities only

    def do_GET(self) -> None:  # noqa: N802
        engine = self.server.engine
        path = self.path.split("?", 1)[0].rstrip("/")

        if path == "/groups":
            return self._send(200, {"groups": engine.group_names()})

        m = _GROUP.match(path)
        if m:
            snap = engine.snapshot(m.group(1))
            return self._send(200, snap) if snap else self._not_found(m.group(1))

        m = _ACTIVITIES.match(path)
        if m:
            acts = engine.activities(m.group(1))
            if acts is None:
                return self._not_found(m.group(1))
            return self._send(200, {"activities": acts})

        self._send(404, {"error": f"no such endpoint: GET {path}"})

    def do_PUT(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0].rstrip("/")
        m = _DESIRED.match(path)
        if not m:
            return self._send(404, {"error": f"no such endpoint: PUT {path}"})

        body, error = self._read_json()
        if error:
            return self._send(400, {"error": error})
        desired = body.get("desiredCapacity") if isinstance(body, dict) else None
        if not isinstance(desired, int) or isinstance(desired, bool) or desired < 0:
            return self._send(400, {"error": "body must be {\"desiredCapacity\": <non-negative integer>}"})

        future = self.server.engine.set_desired_capacity(m.group(1), desired)
        try:
            future.result(timeout=COMMAND_TIMEOUT)
        except UnknownGroup:
            return self._not_found(m.group(1))
        except CommandError as e:
            return self._send(400, {"error": str(e)})
        except FutureTimeout:
            return self._send(503, {"error": "the engine did not apply the change in time"})
        self._send(200, {"autoScalingGroupName": m.group(1), "desiredCapacity": desired})

    def _read_json(self) -> Tuple[Optional[object], Optional[str]]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(length) or b"null"), None
        except (ValueError, json.JSONDecodeError):
            return None, "body is not valid JSON"

    def _not_found(self, group: str) -> None:
        self._send(404, {"error": f"group {group} not found"})

    def _send(self, status: int, body: object) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def start_api(engine: Engine, port: int, host: str = "127.0.0.1") -> ApiServer:
    """Start the API in a background thread. Port 0 picks a free port."""
    server = ApiServer((host, port), engine)
    threading.Thread(target=server.serve_forever, name="asg-api", daemon=True).start()
    return server
