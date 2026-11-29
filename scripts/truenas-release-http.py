#!/usr/bin/env python3
"""Check the Dashboard home and health contracts for a TrueNAS release."""

import argparse
import json
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from queue import Empty, SimpleQueue
import ssl
from threading import Thread
from time import monotonic
from urllib.parse import urlsplit


MAX_RESPONSE_BYTES = 64 * 1024
PROBES = {"home": "/", "health": "/api/health"}
HOME_TITLE = "<title>交易研究系统 · 市场环境</title>".encode()


class ArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        # argparse errors can interpolate CLI values containing credentials.
        self.exit(2, "Invalid HTTP check arguments. See --help.\n")


def parse_base_url(value):
    if any(ord(char) < 33 or ord(char) == 127 or char in "\\?#@" for char in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.path in {"", "/"}:
            return url.scheme, url.hostname, url.port
    except ValueError:
        pass
    return None


def check_result(reason=None, http_status=None):
    return {
        "status": "failed" if reason else "passed",
        "http_status": http_status,
        "reason": reason,
    }


def matches_contract(probe, content_type, body):
    if probe == "home":
        return content_type == "text/html" and HOME_TITLE in body and b'<div id="app">' in body
    if content_type != "application/json":
        return False
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False
    return isinstance(payload, dict) and payload.get("status") == "ok"


def probe_url(origin, probe, timeout):
    scheme, hostname, port = origin
    connection = None
    status = None
    try:
        if scheme == "https":
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            connection = HTTPSConnection(hostname, port, timeout=timeout, context=context)
        else:
            connection = HTTPConnection(hostname, port, timeout=timeout)
        connection.request("GET", PROBES[probe])
        with connection.getresponse() as response:
            status = response.status
            if status != HTTPStatus.OK:
                return check_result("http_status", status)
            if response.length is not None and response.length > MAX_RESPONSE_BYTES:
                return check_result("response_too_large", status)
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                return check_result("response_too_large", status)
            if response.length:
                return check_result("transport_error", status)
            if not matches_contract(probe, response.headers.get_content_type(), body):
                return check_result("unexpected_response", status)
    except TimeoutError:
        return check_result("timeout", status)
    except (HTTPException, OSError, ValueError):
        return check_result("transport_error", status)
    finally:
        if connection is not None:
            connection.close()
    return check_result(http_status=status)


def run_probe(origin, probe, timeout, result):
    result.put(probe_url(origin, probe, timeout))


def collect_results(base_urls, timeout):
    entries = {}
    pending = []
    deadline = monotonic() + timeout
    for entry, base_url in base_urls.items():
        if entry == "tailscale" and not base_url:
            entries[entry] = {"status": "not_configured", "checks": {}}
            continue
        origin = parse_base_url(base_url)
        checks = {}
        entries[entry] = {"status": "passed", "checks": checks}
        for probe in PROBES:
            if origin is None:
                checks[probe] = check_result("invalid_base_url")
                continue
            # Socket timeouts limit idle I/O. Daemon workers also let the CLI
            # enforce a wall-clock limit through DNS and slow streaming bodies.
            result = SimpleQueue()
            Thread(target=run_probe, args=(origin, probe, timeout, result), daemon=True).start()
            pending.append((checks, probe, result))

    for checks, probe, result in pending:
        try:
            checks[probe] = result.get(timeout=max(0, deadline - monotonic()))
        except Empty:
            checks[probe] = check_result("timeout")
    for entry in entries.values():
        if any(check["status"] == "failed" for check in entry["checks"].values()):
            entry["status"] = "failed"
    return entries


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--lan-base-url", required=True, help="HTTP(S) LAN origin")
    parser.add_argument("--tailscale-base-url", help="optional HTTP(S) Tailscale origin")
    parser.add_argument("--timeout-seconds", type=float, default=5, help="per-probe deadline (default: 5)")
    args = parser.parse_args()
    if not 0 < args.timeout_seconds <= 30:
        parser.error("Timeout must be positive and at most 30 seconds.")

    results = collect_results(
        {"lan": args.lan_base_url, "tailscale": args.tailscale_base_url}, args.timeout_seconds
    )
    print(json.dumps(results, separators=(",", ":")))
    return int(any(entry["status"] == "failed" for entry in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
