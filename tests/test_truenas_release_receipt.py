import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest


HELPER = Path(__file__).resolve().parents[1] / "scripts" / "truenas-release-receipt.py"
COMMIT = "a" * 40
DIGEST = "sha256:" + "b" * 64
IMAGE = "localhost:5000/a-stock/dashboard:20261129-113017-abcdef0"
SENSITIVE = "postgresql://operator:hunter2@postgres/app?secret=raw-business-response"


def run(command, *args, input_text=None, env=None):
    clean_env = {name: value for name, value in os.environ.items() if not name.startswith("TRUENAS_RECEIPT_")}
    clean_env.update(env or {})
    return subprocess.run(
        [sys.executable, str(HELPER), command, *map(str, args)],
        env=clean_env,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=5,
    )


def parse_receipt(result):
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert len(result.stdout.splitlines()) == 1
    assert SENSITIVE not in result.stdout
    return json.loads(result.stdout)


@pytest.fixture
def log_paths(tmp_path):
    if os.name != "posix":
        pytest.skip("private release logs require POSIX file modes")
    repo = tmp_path / "repo"
    repo.mkdir()
    base = tmp_path / "external logs"
    base.mkdir(mode=0o700)
    return repo, base


def init_log(repo, base):
    result = run("init-log", "--repo-root", repo, "--log-root", base)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return Path(result.stdout.strip())


def test_private_log_is_unique_and_only_accepts_progress_events(log_paths):
    repo, base = log_paths
    log_path = init_log(repo, base)
    assert log_path.is_absolute()
    assert log_path.parent.parent == base.resolve()
    assert init_log(repo, base) != log_path
    assert stat.S_IMODE(log_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600

    options = ("--repo-root", repo, "--log-path", log_path, "--stage", "build")
    assert run("log-event", *options, "--event", "start", input_text=SENSITIVE).returncode == 0
    assert run("log-event", *options, "--event", "passed", "--elapsed-ms", "28").returncode == 0
    for arguments in (("--event", SENSITIVE), ("--event", "failed", "--output", SENSITIVE)):
        rejected = run("log-event", *options, *arguments)
        assert rejected.returncode == 2
        assert not rejected.stdout
        assert SENSITIVE not in rejected.stderr

    contents = log_path.read_text()
    assert SENSITIVE not in contents
    records = [json.loads(line) for line in contents.splitlines()]
    assert all(set(record) == {"timestamp", "stage", "event", "elapsed_ms"} for record in records)
    assert [(item["stage"], item["event"], item["elapsed_ms"]) for item in records] == [
        ("build", "start", None), ("build", "passed", 28),
    ]


def test_log_creation_rejects_repo_paths_and_unsafe_external_parent(log_paths):
    repo, base = log_paths
    inside = repo / "inside"
    inside.mkdir()
    alias = base / "alias"
    alias.symlink_to(inside, target_is_directory=True)
    writable = base / "writable"
    writable.mkdir()
    writable.chmod(0o777)
    for path in (repo, inside, alias, writable):
        result = run("init-log", "--repo-root", repo, "--log-root", path)
        assert result.returncode == 2
        assert not result.stdout
        assert str(path) not in result.stderr
    assert list(inside.iterdir()) == []
    assert list(writable.iterdir()) == []


def test_log_append_rejects_file_substitution_and_unsafe_modes(log_paths):
    repo, base = log_paths
    target = base / "untouched.txt"
    target.write_text("untouched\n")
    target.chmod(0o600)

    def try_append(log_path):
        return run("log-event", "--repo-root", repo, "--log-path", log_path, "--stage", "build", "--event", "failed")

    path = init_log(repo, base)
    path.chmod(0o644)
    assert try_append(path).returncode == 2
    path.chmod(0o600)
    path.parent.chmod(0o755)
    assert try_append(path).returncode == 2
    path.parent.chmod(0o700)
    path.unlink()
    path.symlink_to(target)
    assert try_append(path).returncode == 2
    path.unlink()
    path.hardlink_to(target)
    assert try_append(path).returncode == 2
    assert target.read_text() == "untouched\n"
    rejected_path = parse_receipt(run("receipt", "--repo-root", repo, "--log-path", path, "--exit-code", "1"))
    assert rejected_path["log_path"] is None


@pytest.mark.parametrize(
    ("exit_code", "failure_stage", "reason", "write_state", "revision", "last_duration", "lan"),
    [
        (0, None, None, "written", "8", "acceptance", "passed"),
        (3, "build", "stage_failed", "not_written", None, "build", None),
        (1, "helm", "helm_write_failed", "unknown", "7", "helm", None),
        (1, "acceptance", "http_acceptance_failed", "written", "8", "acceptance", "failed"),
    ],
)
def test_terminal_receipt_describes_success_and_failure_stages(
    log_paths, exit_code, failure_stage, reason, write_state, revision, last_duration, lan,
):
    repo, base = log_paths
    log_path = init_log(repo, base)
    args = ["--repo-root", repo, "--log-path", log_path, "--exit-code", exit_code, "--write-state", write_state,
            "--commit", COMMIT, "--image", IMAGE, "--total-ms", 180, "--duration", "preflight=0",
            "--duration", f"{last_duration}=50"]
    if failure_stage:
        args.extend(["--failure-stage", failure_stage, "--reason", reason])
    if last_duration != "build":
        args.extend(["--path", "image_only", "--manifest-digest", DIGEST, "--archive-bytes", 30_000,
                     "--helm-revision", revision])
    if lan:
        args.extend(["--acceptance", f"lan={lan}", "--acceptance", "tailscale=not_configured"])
    receipt = parse_receipt(run("receipt", *args, input_text=SENSITIVE, env={"PGPASSWORD": SENSITIVE}))
    assert receipt["schema_version"] == 1
    assert receipt["status"] == ("failed" if exit_code else "passed")
    assert receipt["exit_code"] == exit_code
    assert receipt["failure_stage"] == failure_stage
    assert receipt["reason"] == reason
    assert receipt["write_state"] == write_state
    assert receipt["commit"] == COMMIT
    assert receipt["image"] == IMAGE
    assert receipt["path"] == ("image_only" if revision else None)
    assert receipt["manifest_digest"] == (DIGEST if revision else None)
    assert receipt["helm_revision"] == (int(revision) if revision else None)
    assert receipt["archive_bytes"] == (30_000 if revision else None)
    assert receipt["total_ms"] == 180
    assert receipt["durations_ms"]["preflight"] == 0
    assert receipt["durations_ms"][last_duration] == 50
    assert receipt["durations_ms"]["transfer"] is None
    assert receipt["acceptance"]["lan"] == lan
    assert receipt["acceptance"]["postgres"] is None
    assert receipt["log_path"] == str(log_path)


def test_receipt_supports_environment_and_command_line_precedence():
    result = run("receipt", "--total-ms", "10", "--duration", "build=0", env={
        "TRUENAS_RECEIPT_EXIT_CODE": "1",
        "TRUENAS_RECEIPT_FAILURE_STAGE": "build",
        "TRUENAS_RECEIPT_WRITE_STATE": "not_written",
        "TRUENAS_RECEIPT_TOTAL_MS": "20",
        "TRUENAS_RECEIPT_DURATION_PREFLIGHT_MS": "5",
        "TRUENAS_RECEIPT_DURATION_BUILD_MS": "4",
        "TRUENAS_RECEIPT_ACCEPTANCE_READY_POD": "unknown",
        "TRUENAS_RECEIPT_ARCHIVE_BYTES": "",
    })
    receipt = parse_receipt(result)
    assert receipt["failure_stage"] == "build"
    assert receipt["reason"] == "stage_failed"
    assert receipt["total_ms"] == 10
    assert receipt["durations_ms"]["build"] == 0
    assert receipt["durations_ms"]["preflight"] == 5
    assert receipt["acceptance"]["ready_pod"] == "unknown"
    assert receipt["archive_bytes"] is None
    assert receipt["log_path"] is None


def test_receipt_can_ignore_inherited_receipt_variables():
    receipt = parse_receipt(run("receipt", "--no-env", "--exit-code", "0", env={
        "TRUENAS_RECEIPT_REASON": SENSITIVE,
        "TRUENAS_RECEIPT_DURATION_PREFLIGHT_MS": SENSITIVE,
        "TRUENAS_RECEIPT_ACCEPTANCE_READY_POD": "passed",
    }))
    assert receipt["status"] == "passed"
    assert receipt["reason"] is None
    assert receipt["durations_ms"]["preflight"] is None
    assert receipt["acceptance"]["ready_pod"] is None


@pytest.mark.parametrize("option", [
    "--failure-stage", "--reason", "--path", "--commit", "--image", "--manifest-digest", "--helm-revision",
    "--archive-bytes", "--write-state", "--total-ms", "--extra-output",
])
def test_rejected_receipt_metadata_is_never_echoed(option):
    result = run("receipt", "--exit-code", "1", option, SENSITIVE)
    assert result.returncode == 2
    assert result.stdout == ""
    assert SENSITIVE not in result.stderr


def test_http_projection_preserves_only_known_probe_metadata(tmp_path):
    evidence = tmp_path / "http.json"
    body = {
        "lan": {"status": "failed", "checks": {
            "home": {"status": "passed", "http_status": 200, "reason": None, "body": SENSITIVE},
            "health": {"status": "failed", "http_status": 502, "reason": "http_status", "url": SENSITIVE},
        }},
        "tailscale": {"status": "not_configured", "checks": {}},
        "environment": SENSITIVE,
    }
    evidence.write_text(json.dumps(body))
    args = ("--exit-code", "1", "--failure-stage", "acceptance", "--http-evidence", evidence)
    receipt = parse_receipt(run("receipt", *args))
    assert receipt["acceptance"]["lan"] == "failed"
    assert receipt["acceptance"]["tailscale"] == "not_configured"
    assert receipt["http_acceptance"]["lan"]["checks"]["health"] == {
        "status": "failed", "http_status": 502, "reason": "http_status",
    }
    assert set(receipt["http_acceptance"]) == {"lan", "tailscale"}
    assert run("receipt", *args, "--acceptance", "lan=passed").returncode == 2
    body["lan"]["checks"]["health"]["reason"] = SENSITIVE
    evidence.write_text(json.dumps(body))
    assert parse_receipt(run("receipt", *args))["http_acceptance"] is None
    evidence.write_text(" " * 8192 + json.dumps(body))
    assert parse_receipt(run("receipt", *args))["http_acceptance"] is None
