"""Tiny HTTP app used as the workload on each simulated instance.

Standard library only, so the image stays small.

    GET  /                     instance id, zone, template version, app version
    GET  /health               200, or 500 after POST /admin/sick (or with FAIL_HEALTH=1)
    POST /admin/sick           make /health fail
    POST /admin/well           make /health pass again
    POST /burn-cpu?pct=90&seconds=120
                               keep about pct% of one CPU busy for that long
    GET  /metrics              Prometheus text format

Environment:
    PORT           port to listen on (default 8080)
    CRASH_AFTER    exit after this many seconds, to test replacement
    FAIL_HEALTH=1  never healthy, to test what happens when new instances stay unhealthy
"""

import json
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("PORT", "8080"))
INFO = {
    "instanceId": os.environ.get("INSTANCE_ID", "unknown"),
    "availabilityZone": os.environ.get("AWS_AVAILABILITY_ZONE", "unknown"),
    "autoScalingGroupName": os.environ.get("ASG_NAME", "unknown"),
    "launchTemplateVersion": os.environ.get("LAUNCH_TEMPLATE_VERSION", "unknown"),
    "appVersion": os.environ.get("APP_VERSION", "unknown"),
}

state = {"sick": os.environ.get("FAIL_HEALTH") == "1", "requests": 0, "burn_until": 0.0, "burn_pct": 0}
lock = threading.Lock()
STARTED = time.time()


def burn_loop():
    """Busy for pct% of every 100 ms window while a burn is active."""
    while True:
        with lock:
            active = time.time() < state["burn_until"]
            pct = state["burn_pct"]
        if not active or pct <= 0:
            time.sleep(0.1)
            continue
        busy_until = time.perf_counter() + 0.1 * pct / 100
        while time.perf_counter() < busy_until:
            pass
        time.sleep(0.1 * (100 - pct) / 100)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self._count()
        path = urlparse(self.path).path
        if path == "/":
            self._json(200, INFO)
        elif path == "/health":
            with lock:
                sick = state["sick"]
            self._json(500 if sick else 200, {"status": "unhealthy" if sick else "ok"})
        elif path == "/metrics":
            self._metrics()
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        self._count()
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path == "/admin/sick":
            with lock:
                state["sick"] = True
            self._json(200, {"status": "unhealthy"})
        elif url.path == "/admin/well":
            with lock:
                state["sick"] = False
            self._json(200, {"status": "ok"})
        elif url.path == "/burn-cpu":
            try:
                pct = max(0, min(100, int(query.get("pct", ["90"])[0])))
                seconds = max(0.0, float(query.get("seconds", ["60"])[0]))
            except ValueError:
                return self._json(400, {"error": "pct and seconds must be numbers"})
            with lock:
                state["burn_pct"] = pct
                state["burn_until"] = time.time() + seconds
            self._json(200, {"burning": pct, "seconds": seconds})
        else:
            self._json(404, {"error": "not found"})

    def _count(self):
        with lock:
            state["requests"] += 1

    def _metrics(self):
        with lock:
            burning = state["burn_pct"] if time.time() < state["burn_until"] else 0
            requests = state["requests"]
            sick = state["sick"]
        lines = [
            "# TYPE process_cpu_seconds_total counter",
            f"process_cpu_seconds_total {time.process_time():.3f}",
            "# TYPE testapp_requests_total counter",
            f"testapp_requests_total {requests}",
            "# TYPE testapp_burn_target_percent gauge",
            f"testapp_burn_target_percent {burning}",
            "# TYPE testapp_healthy gauge",
            f"testapp_healthy {0 if sick else 1}",
            "# TYPE testapp_uptime_seconds gauge",
            f"testapp_uptime_seconds {time.time() - STARTED:.1f}",
        ]
        body = ("\n".join(lines) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    # As PID 1 in a container, Python ignores SIGTERM by default, so `docker stop` would
    # wait the full timeout. Exit straight away instead, like a well-behaved service.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    crash_after = os.environ.get("CRASH_AFTER")
    if crash_after:
        timer = threading.Timer(float(crash_after), lambda: os._exit(1))
        timer.daemon = True
        timer.start()

    threading.Thread(target=burn_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"test app {INFO['instanceId']} ({INFO['availabilityZone']}) listening on {PORT}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
