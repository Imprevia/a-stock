#!/usr/bin/env python3
"""Create private TrueNAS progress logs and emit a typed release receipt."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile


STAGES = ("preflight", "build", "local_smoke", "archive", "transfer", "import", "helm", "acceptance")
CHECKS = (
    "stored_release", "live_release", "ready_pod", "postgres", "alembic", "pvc",
    "secret", "jobs", "cronjobs", "lan", "tailscale",
)
CHECK_STATUSES = {"passed", "failed", "unknown", "not_configured"}
RELEASE_PATHS = {"image_only", "first_install", "migration", "configuration"}
WRITE_STATES = {"not_written", "unknown", "written"}
FAILURE_REASONS = {
    "stage_failed", "log_unavailable", "authorization_failed", "source_unverified",
    "baseline_unverified", "migration_unverified", "write_precondition_failed",
    "helm_failed", "acceptance_failed", "interrupted", "source_or_preflight_failed",
    "release_evidence_conflict", "drift_before_write", "helm_write_failed",
    "release_readback_failed", "http_acceptance_failed",
}
EVENTS = {"start", "passed", "failed"}
ENV_PREFIX = "TRUENAS_RECEIPT_"
LOG_NAME = "release.log"
LOG_DIRECTORY = re.compile(r"truenas-release-[0-9a-f]{32}")
REPO_ROOT = Path(__file__).resolve().parents[1]
SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
IMAGE_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE = re.compile(
    rf"(?:[a-zA-Z0-9]+(?:[.\-][a-zA-Z0-9]+)*(?::[0-9]{{1,5}})?/)?"
    rf"(?:{IMAGE_COMPONENT}/)*{IMAGE_COMPONENT}:[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}}"
)
MAX_INTEGER = (1 << 63) - 1
MAX_HTTP_EVIDENCE_BYTES = 8192
HTTP_FAILURE_REASONS = {
    "invalid_base_url", "http_status", "response_too_large", "transport_error",
    "unexpected_response", "timeout",
}


class ReceiptError(Exception):
    """An error message made exclusively from fixed diagnostic text."""


class ArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "Invalid release receipt arguments. See --help.\n")


def option(args, field):
    value = getattr(args, field)
    if value is None and not args.no_env:
        value = os.environ.get(ENV_PREFIX + field.upper())
    return value or None


def enum_value(value, allowed, field):
    if value is not None and value not in allowed:
        raise ReceiptError(f"Invalid {field}.")
    return value


def integer_value(value, field, minimum=0, maximum=MAX_INTEGER):
    if value is None:
        return None
    if len(value) <= 19 and re.fullmatch(r"[0-9]+", value):
        number = int(value)
        if minimum <= number <= maximum:
            return number
    raise ReceiptError(f"Invalid {field}.")


def identifier_value(value, pattern, field):
    if value is not None and (len(value) > 384 or not pattern.fullmatch(value)):
        raise ReceiptError(f"Invalid {field}.")
    return value


def named_options(arguments, names, env_pattern, use_env):
    values = {
        name: os.environ.get(ENV_PREFIX + env_pattern.format(name.upper())) if use_env else None
        for name in names
    }
    seen = set()
    for argument in arguments:
        name, separator, value = argument.partition("=")
        if not separator or not value or name not in values or name in seen:
            raise ReceiptError("Invalid or repeated named option.")
        seen.add(name)
        values[name] = value
    return {name: value or None for name, value in values.items()}


def json_line(value):
    return json.dumps(value, separators=(",", ":")) + "\n"


def external_directory(directory, repo_root):
    directory = Path(directory).resolve(strict=True)
    root = Path(repo_root).resolve(strict=True)
    if not root.is_dir() or any(directory.is_relative_to(repo) for repo in (root, REPO_ROOT)):
        raise ReceiptError("Release log must be outside the repository.")
    if any(ord(character) < 32 or ord(character) == 127 for character in str(directory)):
        raise ReceiptError("Invalid release log directory.")
    return directory


@contextmanager
def open_log_directory(directory):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory.anchor, flags)
    try:
        for part in (None, *directory.parts[1:]):
            if part is not None:
                child_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child_fd
            info = os.fstat(fd)
            # A root- or user-owned sticky directory (such as /tmp) protects our own entries.
            if info.st_uid not in {0, os.geteuid()} or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise ReceiptError("Unsafe release log directory.")
        yield fd
    finally:
        os.close(fd)


def initialize_log(repo_root, log_root):
    base = external_directory(log_root or tempfile.gettempdir(), repo_root)
    with open_log_directory(base) as base_fd:
        name = "truenas-release-" + secrets.token_hex(16)
        os.mkdir(name, 0o700, dir_fd=base_fd)
        directory_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base_fd)
        try:
            os.fchmod(directory_fd, 0o700)
            fd = os.open(
                LOG_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd,
            )
            os.close(fd)
        finally:
            os.close(directory_fd)
    return base / name / LOG_NAME


@contextmanager
def open_private_log(path, repo_root, flags):
    requested = Path(path)
    if not requested.is_absolute() or requested.name != LOG_NAME:
        raise ReceiptError("Invalid release log path.")
    directory = external_directory(requested.parent, repo_root)
    if not LOG_DIRECTORY.fullmatch(directory.name):
        raise ReceiptError("Invalid release log directory.")
    with open_log_directory(directory) as directory_fd:
        directory_info = os.fstat(directory_fd)
        if directory_info.st_uid != os.geteuid() or stat.S_IMODE(directory_info.st_mode) != 0o700:
            raise ReceiptError("Release log directory is not private.")
        fd = os.open(LOG_NAME, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                raise ReceiptError("Release log file is not private.")
            yield fd, directory / LOG_NAME
        finally:
            os.close(fd)


def verified_log_path(path, repo_root):
    if path is None or os.name != "posix":
        return None
    try:
        with open_private_log(path, repo_root, os.O_RDONLY) as (_, resolved):
            return str(resolved)
    except (OSError, ValueError, RuntimeError, ReceiptError):
        return None


def append_event(args, repo_root):
    path = option(args, "log_path")
    stage = enum_value(option(args, "stage"), STAGES, "stage")
    event = enum_value(option(args, "event"), EVENTS, "event")
    elapsed_ms = integer_value(option(args, "elapsed_ms"), "elapsed_ms")
    if path is None or stage is None or event is None:
        raise ReceiptError("Log path, stage and event are required.")
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "stage": stage,
        "event": event,
        "elapsed_ms": elapsed_ms,
    }
    if event == "failed":
        entry["reason"] = enum_value(option(args, "reason"), FAILURE_REASONS, "reason") or "stage_failed"
    record = json_line(entry).encode("ascii")
    with open_private_log(path, repo_root, os.O_WRONLY | os.O_APPEND) as (fd, _):
        if os.write(fd, record) != len(record):
            raise ReceiptError("Incomplete release log write.")


def project_http_evidence(raw):
    result = {}
    for name in ("lan", "tailscale"):
        entry = raw[name]
        status, entry_checks = entry["status"], entry["checks"]
        if name == "tailscale" and status == "not_configured" and entry_checks == {}:
            result[name] = {"status": status, "checks": {}}
            continue
        checks = {}
        for probe in ("home", "health"):
            check = entry_checks[probe]
            probe_status, code, reason = check["status"], check["http_status"], check["reason"]
            if code is not None and (type(code) is not int or not 100 <= code <= 599):
                raise ValueError
            if probe_status == "passed" and code == 200 and reason is None:
                checks[probe] = {"status": probe_status, "http_status": code, "reason": None}
            elif probe_status == "failed" and reason in HTTP_FAILURE_REASONS:
                checks[probe] = {"status": probe_status, "http_status": code, "reason": reason}
            else:
                raise ValueError
        derived_status = "failed" if any(check["status"] == "failed" for check in checks.values()) else "passed"
        if status != derived_status:
            raise ValueError
        result[name] = {"status": status, "checks": checks}
    return result


def http_evidence(path):
    if path is None:
        return None
    try:
        evidence_flags = getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | evidence_flags)) as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return None
            raw = source.read(MAX_HTTP_EVIDENCE_BYTES + 1)
        if len(raw) <= MAX_HTTP_EVIDENCE_BYTES:
            return project_http_evidence(json.loads(raw))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        pass
    return None


def make_receipt(args, repo_root):
    exit_code = integer_value(option(args, "exit_code"), "exit_code", maximum=255)
    if exit_code is None:
        raise ReceiptError("Exit code is required.")
    failure_stage = enum_value(option(args, "failure_stage"), STAGES, "failure_stage")
    reason = enum_value(option(args, "reason"), FAILURE_REASONS, "reason")
    if exit_code == 0 and (failure_stage is not None or reason is not None):
        raise ReceiptError("Successful receipt has failure metadata.")
    durations = named_options(args.duration, STAGES, "DURATION_{}_MS", not args.no_env)
    checks = named_options(args.acceptance, CHECKS, "ACCEPTANCE_{}", not args.no_env)
    acceptance = {name: enum_value(value, CHECK_STATUSES, name) for name, value in checks.items()}
    http = http_evidence(option(args, "http_evidence"))
    if http is not None:
        for name, entry in http.items():
            if acceptance[name] not in {None, entry["status"]}:
                raise ReceiptError("Conflicting HTTP acceptance metadata.")
            acceptance[name] = entry["status"]
    return {
        "schema_version": 1,
        "status": "failed" if exit_code else "passed",
        "exit_code": exit_code,
        "path": enum_value(option(args, "path"), RELEASE_PATHS, "path"),
        "failure_stage": failure_stage,
        "reason": (reason or "stage_failed") if exit_code else None,
        "write_state": enum_value(option(args, "write_state"), WRITE_STATES, "write_state") or "unknown",
        "commit": identifier_value(option(args, "commit"), SHA, "commit"),
        "image": identifier_value(option(args, "image"), IMAGE, "image"),
        "manifest_digest": identifier_value(option(args, "manifest_digest"), DIGEST, "manifest_digest"),
        "helm_revision": integer_value(option(args, "helm_revision"), "helm_revision", minimum=1),
        "archive_bytes": integer_value(option(args, "archive_bytes"), "archive_bytes"),
        "total_ms": integer_value(option(args, "total_ms"), "total_ms"),
        "durations_ms": {name: integer_value(value, name) for name, value in durations.items()},
        "acceptance": acceptance,
        "http_acceptance": http,
        "log_path": verified_log_path(option(args, "log_path"), repo_root),
    }


def main():
    parser = ArgumentParser(
        description=__doc__, allow_abbrev=False,
        epilog="Flags also use TRUENAS_RECEIPT_<FLAG> environment variables with uppercase underscores.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init-log", help="create a private log and print its path", allow_abbrev=False)
    event = commands.add_parser("log-event", help="append an allowlisted event", allow_abbrev=False)
    receipt = commands.add_parser("receipt", help="print one terminal JSON record", allow_abbrev=False)
    for command in (init, event, receipt):
        command.add_argument("--repo-root", help="repository root (default: this helper's repository)")
        command.add_argument("--no-env", action="store_true", help="ignore TRUENAS_RECEIPT_* environment values")
    init.add_argument("--log-root", help="existing external directory (default: system temp directory)")
    event.add_argument("--log-path")
    event.add_argument("--stage", help=", ".join(STAGES))
    event.add_argument("--event", help=", ".join(sorted(EVENTS)))
    event.add_argument("--elapsed-ms", help="elapsed stage time in milliseconds")
    event.add_argument("--reason", help="fixed failure reason code")
    for name in ("log-path", "exit-code", "path", "failure-stage", "reason", "write-state", "commit",
                 "image", "manifest-digest", "helm-revision", "archive-bytes", "total-ms"):
        receipt.add_argument(f"--{name}")
    receipt.add_argument("--http-evidence", help="file containing the HTTP check helper's JSON results")
    receipt.add_argument(
        "--duration", metavar="STAGE=MS", action="append", default=[],
        help=f"stages: {', '.join(STAGES)} (env: TRUENAS_RECEIPT_DURATION_<STAGE>_MS)",
    )
    receipt.add_argument(
        "--acceptance", metavar="CHECK=STATUS", action="append", default=[],
        help=f"checks: {', '.join(CHECKS)} (env: TRUENAS_RECEIPT_ACCEPTANCE_<CHECK>)",
    )
    args = parser.parse_args()
    repo_root = option(args, "repo_root") or REPO_ROOT
    try:
        if args.command == "receipt":
            sys.stdout.write(json_line(make_receipt(args, repo_root)))
        else:
            if os.name != "posix":
                raise ReceiptError("Private release logging requires POSIX file protections.")
            if args.command == "init-log":
                os.umask(0o077)
                print(initialize_log(repo_root, option(args, "log_root")))
            else:
                append_event(args, repo_root)
    except ReceiptError as error:
        print(f"Release receipt: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError):
        print("Release receipt: I/O failed.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
