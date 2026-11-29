from collections import Counter
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread
from time import sleep

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "truenas-release-http.py"
PRIVATE = "private-fixture-content"
HOME = (
    '<!doctype html><title>交易研究系统 · 市场环境</title><div id="app"></div>'
    '<script type="module" src="/assets/index-build.js"></script>'
).encode()
HEALTH = b'{"status":"ok"}'
NORMAL_RESPONSES = {
    "/": (200, "text/html; charset=utf-8", HOME),
    "/api/health": (200, "application/json", HEALTH),
}
EXPECTED_GETS = Counter({("GET", "/"): 1, ("GET", "/api/health"): 1})


@pytest.fixture
def http_server():
    @contextmanager
    def serve(overrides):
        responses = NORMAL_RESPONSES | overrides
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def parse_request(self):
                if not super().parse_request():
                    return False
                requests.append((self.command, self.path, dict(self.headers.items())))
                return True

            def do_GET(self):
                response = responses.get(self.path)
                if callable(response):
                    response(self)
                elif response is not None:
                    status, content_type, body = response
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}", requests
            finally:
                server.shutdown()
                worker.join()

    with ExitStack() as stack:
        def start(overrides=None):
            return stack.enter_context(serve(overrides or {}))

        yield start


def run_check(lan, tailscale=None, *, timeout=2):
    args = [sys.executable, str(SCRIPT), "--lan-base-url", lan, "--timeout-seconds", str(timeout)]
    if tailscale is not None:
        args.extend(["--tailscale-base-url", tailscale])
    result = subprocess.run(args, capture_output=True, text=True, timeout=4, check=False)
    assert result.stderr == ""
    assert PRIVATE not in result.stdout
    assert len(result.stdout.splitlines()) == 1
    return result.returncode, json.loads(result.stdout)


def test_lan_and_tailscale_only_make_direct_gets(http_server, monkeypatch):
    lan, lan_requests = http_server()
    tailscale, tailscale_requests = http_server()
    proxy, proxy_requests = http_server()
    monkeypatch.setenv("HTTP_PROXY", proxy)
    monkeypatch.setenv("http_proxy", proxy)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")

    code, results = run_check(lan + "/", tailscale)

    assert code == 0
    for entry, requests in (("lan", lan_requests), ("tailscale", tailscale_requests)):
        assert results[entry] == {
            "status": "passed",
            "checks": {
                probe: {"status": "passed", "http_status": 200, "reason": None}
                for probe in ("home", "health")
            },
        }
        assert Counter((method, path) for method, path, _ in requests) == EXPECTED_GETS
        assert all(
            not {"authorization", "cookie", "proxy-authorization"} & set(map(str.lower, headers))
            for _, _, headers in requests
        )
    assert proxy_requests == []


@pytest.mark.parametrize("tailscale", [None, ""])
def test_unconfigured_tailscale_is_reported(http_server, tailscale):
    lan, _ = http_server()

    code, results = run_check(lan, tailscale)

    assert code == 0
    assert results["lan"]["status"] == "passed"
    assert results["tailscale"] == {"status": "not_configured", "checks": {}}


@pytest.mark.parametrize("failed_entry", ["lan", "tailscale"])
def test_any_configured_entry_failure_fails_the_invocation(http_server, failed_entry):
    good, good_requests = http_server()
    bad, bad_requests = http_server(overrides={"/": (200, "text/html", PRIVATE.encode())})
    urls = {"lan": good, "tailscale": good, failed_entry: bad}

    code, results = run_check(**urls)

    assert code == 1
    assert results[failed_entry] == {
        "status": "failed",
        "checks": {
            "home": {"status": "failed", "http_status": 200, "reason": "unexpected_response"},
            "health": {"status": "passed", "http_status": 200, "reason": None},
        },
    }
    assert all(Counter((method, path) for method, path, _ in r) == EXPECTED_GETS
               for r in (good_requests, bad_requests))
    assert [entry["status"] for entry in results.values()].count("passed") == 1


@pytest.mark.parametrize(
    ("status", "content_type", "body", "reason"),
    [
        (503, "application/json", PRIVATE.encode(), "http_status"),
        (200, "application/json", b'{"status":"degraded"}', "unexpected_response"),
        (200, "application/json", b'[{"status":"ok"}]', "unexpected_response"),
        (200, "application/json", HEALTH + PRIVATE.encode(), "unexpected_response"),
        (200, "text/html", HEALTH, "unexpected_response"),
        (200, "application/json", b"x" * (64 * 1024 + 1), "response_too_large"),
    ],
)
def test_health_reports_safe_failure_reasons(http_server, status, content_type, body, reason):
    lan, _ = http_server(overrides={"/api/health": (status, content_type, body)})

    code, results = run_check(lan)

    assert code == 1
    assert results["lan"]["checks"]["health"] == {
        "status": "failed", "http_status": status, "reason": reason,
    }


def test_transport_disconnect_is_an_entry_failure(http_server):
    lan, _ = http_server(overrides={"/api/health": None})

    code, results = run_check(lan)

    assert code == 1
    assert results["lan"]["checks"]["health"] == {
        "status": "failed", "http_status": None, "reason": "transport_error",
    }


def test_redirect_does_not_probe_the_destination(http_server):
    def redirect(handler):
        handler.send_response(302)
        handler.send_header("Location", destination_url + "/" + PRIVATE)
        handler.end_headers()

    destination_url, destination_requests = http_server()
    lan, _ = http_server(overrides={"/": redirect})

    code, results = run_check(lan)

    assert code == 1
    assert results["lan"]["checks"]["home"] == {
        "status": "failed", "http_status": 302, "reason": "http_status",
    }
    assert destination_requests == []


@pytest.mark.parametrize("secret_url", [f"http://{PRIVATE}@127.0.0.1", f"http://127.0.0.1?{PRIVATE}"])
def test_invalid_origin_is_not_echoed(http_server, secret_url):
    lan, _ = http_server()

    code, results = run_check(lan, secret_url)

    assert code == 1
    assert results["lan"]["status"] == "passed"
    assert results["tailscale"]["status"] == "failed"
    for check in results["tailscale"]["checks"].values():
        assert check == {"status": "failed", "http_status": None, "reason": "invalid_base_url"}


def test_stream_without_content_length_is_size_bounded(http_server):
    def large_response(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.end_headers()
        handler.wfile.write(b"x" * (64 * 1024 + 1))

    lan, _ = http_server(overrides={"/api/health": large_response})

    code, results = run_check(lan)

    assert code == 1
    assert results["lan"]["checks"]["health"]["reason"] == "response_too_large"


def test_streaming_bytes_cannot_extend_the_probe_deadline(http_server):
    def slow_response(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "200")
        handler.end_headers()
        try:
            for _ in range(200):
                handler.wfile.write(b" ")
                sleep(0.025)
        except (BrokenPipeError, ConnectionResetError):
            pass

    lan, _ = http_server(overrides={"/api/health": slow_response})

    code, results = run_check(lan, timeout=0.5)

    assert code == 1
    assert results["lan"]["checks"]["home"]["status"] == "passed"
    assert results["lan"]["checks"]["health"]["reason"] == "timeout"
