#!/usr/bin/env python3
"""Check STAC collections, items, and search and serve Prometheus metrics."""

from datetime import datetime, timezone
from collections import Counter
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import random
from threading import Lock, Thread
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen


def log(message, **fields):
    print(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "message": message, **fields}), flush=True)


def integer_setting(name, default, minimum=1):
    try:
        value = int(os.environ.get(name, default))
        if value >= minimum:
            return value
    except ValueError:
        pass
    log(f"Invalid {name}; using {default}")
    return default


BASE_URL = os.environ.get("STAC_BASE_URL", "https://eoapi.develop-v2.eoepca.org/stac").rstrip("/")
ITEMS_LIMIT = integer_setting("SYNTHETIC_API_CHECK_ITEMS_LIMIT", 3)
SEARCH_LIMIT = integer_setting("SYNTHETIC_API_CHECK_SEARCH_LIMIT", 3)
LARGE_ITEMS_LIMIT = integer_setting("SYNTHETIC_API_CHECK_LARGE_ITEMS_LIMIT", 100)
LARGE_SEARCH_LIMIT = integer_setting("SYNTHETIC_API_CHECK_LARGE_SEARCH_LIMIT", 10)
LARGE_EVERY = integer_setting("SYNTHETIC_API_CHECK_LARGE_EVERY", 10)
COLLECTION_COUNT = integer_setting("SYNTHETIC_API_CHECK_COLLECTION_COUNT", 3)
INTERVAL_SECONDS = integer_setting("SYNTHETIC_API_CHECK_INTERVAL_SECONDS", 60)
JITTER_SECONDS = min(integer_setting("SYNTHETIC_API_CHECK_JITTER_SECONDS", 10, 0),
                     INTERVAL_SECONDS - 1)
REQUEST_TIMEOUT = integer_setting("SYNTHETIC_API_CHECK_TIMEOUT_SECONDS", 10)
METRICS_PORT = integer_setting("SYNTHETIC_API_CHECK_METRICS_PORT", 8000)


class Metrics:
    buckets = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)

    def __init__(self):
        self.lock = Lock()
        self.requests = Counter()
        self.response_bytes = Counter()
        self.features = Counter()
        self.durations = {}
        self.cycles = Counter({(scenario, result): 0
                               for scenario in ("small", "large")
                               for result in ("success", "failure")})
        self.cycle_success = 0
        self.consecutive_failures = 0
        self.last_cycle = 0
        self.last_success = 0

    def observe_request(self, operation, scenario, status, result, phases, size, features):
        with self.lock:
            self.requests[operation, scenario, str(status), result] += 1
            self.response_bytes[operation, scenario] += size
            self.features[operation, scenario] += features
            for phase, duration in phases.items():
                # These labels have fixed values; collection IDs stay in logs.
                key = (operation, scenario, phase)
                total, count, buckets = self.durations.setdefault(
                    key, [0.0, 0, [0] * len(self.buckets)])
                for index, boundary in enumerate(self.buckets):
                    buckets[index] += int(duration <= boundary)
                self.durations[key] = [total + duration, count + 1, buckets]

    def finish_cycle(self, success, scenario):
        with self.lock:
            self.cycles[scenario, "success" if success else "failure"] += 1
            self.cycle_success = int(success)
            self.consecutive_failures = 0 if success else self.consecutive_failures + 1
            self.last_cycle = time.time()
            if success:
                self.last_success = self.last_cycle

    def render(self):
        lines = []

        def metric(name, kind, description):
            lines.extend((f"# HELP {name} {description}", f"# TYPE {name} {kind}"))
            return name

        with self.lock:
            name = metric("stac_synthetic_requests_total", "counter", "Completed request attempts.")
            for (operation, scenario, status, result), count in sorted(self.requests.items()):
                lines.append(f'{name}{{operation="{operation}",scenario="{scenario}",status="{status}",result="{result}"}} {count}')
            name = metric("stac_synthetic_request_duration_seconds", "histogram", "Request phase duration.")
            for (operation, scenario, phase), (total, count, buckets) in sorted(self.durations.items()):
                labels = f'operation="{operation}",scenario="{scenario}",phase="{phase}"'
                for boundary, value in zip(self.buckets, buckets):
                    lines.append(f'{name}_bucket{{{labels},le="{boundary}"}} {value}')
                lines.extend((f'{name}_bucket{{{labels},le="+Inf"}} {count}',
                              f'{name}_sum{{{labels}}} {total}', f'{name}_count{{{labels}}} {count}'))
            for suffix, description, values in (
                ("response_bytes_total", "Received response body bytes.", self.response_bytes),
                ("features_total", "Received STAC features, including repeated items.", self.features),
            ):
                name = metric(f"stac_synthetic_{suffix}", "counter", description)
                for (operation, scenario), count in sorted(values.items()):
                    lines.append(f'{name}{{operation="{operation}",scenario="{scenario}"}} {count}')
            name = metric("stac_synthetic_cycles_total", "counter", "Completed check cycles.")
            for (scenario, result), count in sorted(self.cycles.items()):
                lines.append(f'{name}{{scenario="{scenario}",result="{result}"}} {count}')
            for suffix, description, value in (
                ("cycle_success", "Whether the last completed cycle passed.", self.cycle_success),
                ("consecutive_failures", "Consecutive failed check cycles.", self.consecutive_failures),
                ("last_cycle_timestamp_seconds", "Unix time of the last completed cycle.", self.last_cycle),
                ("last_success_timestamp_seconds", "Unix time of the last successful cycle.", self.last_success),
            ):
                name = metric(f"stac_synthetic_{suffix}", "gauge", description)
                lines.append(f"{name} {value}")
        return ("\n".join(lines) + "\n").encode()


METRICS = Metrics()


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        body = METRICS.render()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def request(name, path, payload=None, *, scenario, collection_id=None, requested_limit=None):
    body = json.dumps(payload).encode() if payload is not None else None
    req = Request(BASE_URL + path, data=body,
                  headers={"Content-Type": "application/json", "User-Agent": "stac-synthetic-check"})
    started = time.monotonic()
    phases = {}
    status = size = features = 0
    result = "transport_error"
    try:
        with urlopen(req, timeout=REQUEST_TIMEOUT) as response:
            status = response.status
            phases["headers"] = time.monotonic() - started
            received_headers = time.monotonic()
            content = response.read()
            phases["body"] = time.monotonic() - received_headers
            size = len(content)
        result = "http_error"
        if not 200 <= status < 300:
            raise ValueError(f"{name}: expected HTTP 2xx, received {status}")
        result = "invalid_response"
        decode_started = time.monotonic()
        try:
            document = json.loads(content)
        finally:
            phases["decode"] = time.monotonic() - decode_started
        if not isinstance(document, dict):
            raise ValueError(f"{name}: expected a JSON object")
        key = "collections" if name == "collections" else "features"
        values = array(document, key)
        features = len(values) if key == "features" else 0
        result = "success"
        return document
    except HTTPError as error:
        status = error.code
        result = "http_error"
        phases["headers"] = time.monotonic() - started
        error.close()
        raise ValueError(f"{name}: HTTP {error.code}") from error
    finally:
        phases["total"] = time.monotonic() - started
        METRICS.observe_request(name, scenario, status, result, phases, size, features)
        log("STAC request complete", operation=name, scenario=scenario,
            collection_id=collection_id, requested_limit=requested_limit,
            method=req.get_method(), status=status,
            result=result, response_bytes=size, features=features,
            **{f"{phase}_seconds": round(duration, 6) for phase, duration in phases.items()})


def array(document, key):
    value = document.get(key)
    if not isinstance(value, list):
        raise ValueError(f"Expected a JSON array in {key}")
    return value


def log_items(name, document):
    count = len(array(document, "features"))
    log(f"{name}: returned={count} matched={document.get('numberMatched', 'unknown')}")


def run_cycle(cycle_number, scenario):
    collections = array(request("collections", "/collections", scenario=scenario), "collections")
    log(f"collections: returned={len(collections)}")
    candidates = sorted({entry["id"] for entry in collections
                         if isinstance(entry, dict) and isinstance(entry.get("id"), str)
                         and entry["id"]})[:COLLECTION_COUNT]
    if not candidates:
        raise ValueError("No valid public collection IDs were returned")
    collection_id = candidates[(cycle_number - 1) % len(candidates)]
    items_limit = LARGE_ITEMS_LIMIT if scenario == "large" else ITEMS_LIMIT
    search_limit = LARGE_SEARCH_LIMIT if scenario == "large" else SEARCH_LIMIT
    log("STAC collection selected", cycle=cycle_number, scenario=scenario,
        collection_id=collection_id, items_limit=items_limit, search_limit=search_limit)
    path = f"/collections/{quote(collection_id, safe='')}/items?limit={items_limit}"
    log_items("items", request("items", path, scenario=scenario,
                              collection_id=collection_id, requested_limit=items_limit))
    payload = {"limit": search_limit, "collections": [collection_id]}
    log_items("search", request("search", "/search", payload, scenario=scenario,
                               collection_id=collection_id, requested_limit=search_limit))


def main():
    server = ThreadingHTTPServer(("0.0.0.0", METRICS_PORT), MetricsHandler)
    Thread(target=server.serve_forever, daemon=True).start()
    log(f"Starting synthetic API check against {BASE_URL}")
    # Spread the first requests when both replicas start during a rollout.
    time.sleep(random.uniform(0, INTERVAL_SECONDS))
    cycle_number = 0
    while True:
        cycle_number += 1
        scenario = "large" if cycle_number % LARGE_EVERY == 0 else "small"
        success = False
        started = time.monotonic()
        try:
            run_cycle(cycle_number, scenario)
        except (OSError, HTTPException, ValueError) as error:
            log(f"Check failed: {error}", cycle=cycle_number, scenario=scenario)
        else:
            success = True
            log("Synthetic API check cycle complete")
        METRICS.finish_cycle(success, scenario)
        elapsed = time.monotonic() - started
        log("STAC cycle complete", cycle=cycle_number, scenario=scenario,
            success=success, duration_seconds=round(elapsed, 6))
        interval = INTERVAL_SECONDS + random.uniform(-JITTER_SECONDS, JITTER_SECONDS)
        time.sleep(max(1, interval - elapsed))


if __name__ == "__main__":
    main()
