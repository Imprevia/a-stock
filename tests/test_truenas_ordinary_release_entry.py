from __future__ import annotations

from collections import Counter
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys

import yaml

if __name__ != "__main__":
    import pytest

    from test_truenas_release_http import EXPECTED_GETS, PRIVATE, http_server


ROOT = Path(__file__).resolve().parents[1]
REAL_HELM = shutil.which("helm")
RELEASE = "a-stock"
REPOSITORY = "localhost/a-stock-market-environment"
HEAD = "1" * 40
ARCHIVE = b"fixture archive"
BASE_REVISION = 7
SECRET = "not-a-real-secret-fixture"


def image_manifest(tag):
    config = hashlib.sha256(tag.encode()).hexdigest()
    return json.dumps({"config": {"digest": f"sha256:{config}"}})


def digest(tag):
    return "sha256:" + hashlib.sha256(image_manifest(tag).encode()).hexdigest()


def migration_evidence(revision):
    graph = {"base": {"down_revisions": [], "dependencies": []}}
    if revision == "next":
        graph[revision] = {"down_revisions": ["base"], "dependencies": []}
    return {
        "kind": "image", "head": revision, "graph": graph,
        "material_digest": "sha256:" + hashlib.sha256(revision.encode()).hexdigest(),
    }


def render(chart, values, tag, component="all", *extra):
    text = subprocess.check_output(
        [os.environ.get("FIXTURE_HELM", REAL_HELM), "template", RELEASE, str(chart),
         "--namespace", RELEASE, "--kube-version", "1.26.6", "-f", str(values),
         "--set", f"image.repository={REPOSITORY}", "--set", f"image.tag={tag}",
         "--set", f"component={component}", *extra],
        text=True,
    )
    return [doc for doc in yaml.safe_load_all(text) if doc]


def load_release(chart, values, tag, component="all"):
    packet = render(chart, values, tag, component)
    # Helm's `get values --all` output includes chart defaults and overlays.
    helper_root = Path(os.environ["FIXTURE_STATE"]).parent if "FIXTURE_STATE" in os.environ else chart.parent
    helper = helper_root / "test-effective-values"
    if not helper.exists():
        shutil.copytree(chart, helper)
        (helper / "templates").chmod(0o755)
        (helper / "templates/fixture-effective-values.yaml").write_text(
            'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: fixture\n'
            'data:\n  values: {{ mustToJson .Values | quote }}\n', encoding="utf-8",
        )
    merged = render(helper, values, tag, component, "--show-only", "templates/fixture-effective-values.yaml")
    return {
        "tag": tag,
        "stored": [doc for doc in packet if doc["kind"] != "Job"],
        "hooks": [doc for doc in packet if doc["kind"] == "Job"],
        "values": json.loads(merged[0]["data"]["values"]),
    }


def emit(payload):
    print(json.dumps(payload))


def list_items(items):
    emit({"apiVersion": "v1", "kind": "List", "items": items})


def helm_target(args, state, path):
    command = args[0]
    if command in {"lint", "template"}:
        os.execv(os.environ["FIXTURE_HELM"], [os.environ["FIXTURE_HELM"], *args])
    release = state["release"]
    if command == "list":
        if state["scenario"] == "unknown_readback" and state["writes"]:
            return 64
        emit([{"name": RELEASE, "namespace": RELEASE,
               "revision": str(state["revision"]), "status": "deployed"}] if release else [])
    elif command == "get":
        assert release, args
        action = args[1]
        if "--revision" in args:
            assert int(args[args.index("--revision") + 1]) == state["revision"]
        if action == "values":
            emit(release["values"])
        else:
            print(yaml.safe_dump_all(release[{"manifest": "stored", "hooks": "hooks"}[action]]), end="")
    elif command == "upgrade":
        fast_path = state["scenario"] not in {"first_install", "configuration", "migration"}
        expected_args = ["upgrade", RELEASE] if fast_path else ["upgrade", "--install", RELEASE]
        assert args[:len(expected_args)] == expected_args, args
        if fast_path:
            assert release is not None
        chart = args[len(expected_args)]
        component = next(arg.split("=", 1)[1] for arg in args if arg.startswith("component="))
        assert {"--atomic", "--wait"}.issubset(args), args
        state["writes"].append(component)
        if "--no-hooks" not in args:
            state["hooks_run"].append(component)
            state["db"] = "next" if state["scenario"] == "migration" else "base"
        if state["scenario"] == "helm_failure":
            path.write_text(json.dumps(state), encoding="utf-8")
            print(SECRET, file=sys.stderr)
            return 64
        state["revision"] += 1
        state["release"] = load_release(Path(chart), Path(args[args.index("--values") + 1]), "new", component)
        path.write_text(json.dumps(state), encoding="utf-8")
    else:
        raise AssertionError(args)
    return 0


def live_documents(state):
    docs = copy.deepcopy(state["release"]["stored"])
    for doc in docs:
        metadata = doc["metadata"]
        metadata.update(namespace=RELEASE, uid=f"{metadata['name']}-uid", resourceVersion="22")
        metadata.setdefault("annotations", {}).update({
            "meta.helm.sh/release-name": RELEASE, "meta.helm.sh/release-namespace": RELEASE,
        })
    return docs


def runtime_resources(state, deployment):
    image = f"{REPOSITORY}:{state['release']['tag']}"
    revision = str(state["revision"])
    deployment["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = revision
    labels = {"app.kubernetes.io/instance": RELEASE}
    owner = {"kind": "Deployment", "name": deployment["metadata"]["name"],
             "uid": deployment["metadata"]["uid"], "controller": True}
    containers = [{"name": "dashboard", "image": image}]
    rs = {
        "kind": "ReplicaSet",
        "metadata": {"name": "fixture-rs", "namespace": RELEASE, "uid": "rs-uid", "labels": labels,
                     "annotations": {"deployment.kubernetes.io/revision": revision}, "ownerReferences": [owner]},
        "spec": {"template": {"spec": {"containers": containers}}},
    }
    wrong = state["scenario"] == "wrong_runtime" and state["writes"]
    pod = {
        "kind": "Pod",
        "metadata": {"name": "fixture-pod", "namespace": RELEASE, "labels": labels,
                     "ownerReferences": [{"kind": "ReplicaSet", "name": "fixture-rs",
                                          "uid": "rs-uid", "controller": True}]},
        "spec": {"containers": containers},
        "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                   "containerStatuses": [{"name": "dashboard", "image": image, "ready": True,
                                          "imageID": digest("wrong" if wrong else state["release"]["tag"])}]},
    }
    return deployment, rs, pod


def kubectl_target(args, state):
    if args[:1] == ["-n"]:
        assert args[1] == RELEASE
        args = args[2:]
    if args[0].startswith("--request-timeout"):
        args = args[1:]
    if args[0] == "rollout":
        assert args[1] == "status"
        return 0
    if args[0] == "exec":
        sys.stdin.read()
        if args[-1] == "image":
            revision = "next" if state["scenario"] == "migration" and state["writes"] else "base"
            emit(migration_evidence(revision))
        else:
            assert args[-1] == "db", args
            emit({"kind": "db", "revision": state["db"]})
        return 0
    assert args[0] == "get", args
    resource = args[1]
    if resource == "nodes":
        print("amd64")
    elif args[:3] == ["get", "--raw", "/version"]:
        emit({"gitVersion": "v1.26.6+k3s1"})
    elif resource == "jobs":
        list_items([])
    elif resource == "cronjob":
        pass
    elif "name" in args:
        assert state["release"] is None
        assert resource == "statefulset,service,deployment,pvc,ingress" or "/" in resource, args
    elif "," in resource:
        list_items(live_documents(state))  # JSON is also a valid YAML Kubernetes List.
    elif resource == "pvc" and "json" in args:
        emit({"status": {"phase": "Bound"}, "spec": {"accessModes": ["ReadWriteOnce"]}})
    elif resource == "statefulset" and "json" in args:
        emit({"status": {"readyReplicas": 1}, "spec": {"replicas": 1}})
    elif resource == "secret":
        changed = state["scenario"] == "secret_changed" and state["writes"]
        print(f"{'changed' if changed else args[2]}-uid|22")
    elif resource == "pvc":
        print(f"{args[2]}-uid|22|{args[2]}-volume|Bound|5Gi")
    elif resource in {"deployment", "replicasets", "pods"}:
        deployment = next(doc for doc in live_documents(state) if doc["kind"] == "Deployment")
        if any(arg.startswith("jsonpath=") for arg in args):
            print(deployment["metadata"]["name"])
        else:
            resources = dict(zip(("deployment", "replicasets", "pods"), runtime_resources(state, deployment)))
            list_items([resources[resource]])
    else:
        raise AssertionError(args)
    return 0


def fake_cli(command, args):
    path = Path(os.environ["FIXTURE_STATE"])
    with path.with_suffix(".calls").open("a", encoding="utf-8") as log:
        log.write(json.dumps([command, *args]) + "\n")
    state = json.loads(path.read_text(encoding="utf-8"))
    if command == "helm":
        return helm_target(args, state, path)
    if command == "kubectl":
        return kubectl_target(args, state)
    if command == "git":
        if args[:1] == ["-C"]:
            assert args[2:] == ["rev-parse", "--is-inside-work-tree"], args
            print("true")
        elif args == ["rev-parse", "HEAD"]:
            print(HEAD)
        elif args == ["rev-parse", "--git-common-dir"]:
            print(path.parent)
        else:
            assert args[0] == "status", args
    elif command == "ssh":
        remote = args[-1]
        if "rows=$(" in remote:
            return 0
        if " content get " in remote:
            tag = next(tag for tag in ("old", "new") if digest(tag) in remote)
            print(image_manifest(tag), end="")
        elif " images ls " in remote:
            image = re.search(r"image='([^']+)'", remote)[1]
            tag = image.rsplit(":", 1)[1]
            if "{print $3;" in remote:
                if tag == "new" and state["scenario"] == "image_drift":
                    # The first imported-image read succeeds. The next exact
                    # candidate digest read happens before the first Helm write.
                    marker = path.with_suffix(".imported")
                    if marker.exists():
                        tag = "wrong"
                    marker.touch()
                print(digest(tag))
            else:
                emit({"Name": image, "Target": {"digest": digest(tag)}})
        else:
            assert remote == "sudo -n true" or remote.startswith(("test -d ", "set -eu\n")), remote
    elif command == "podman":
        if args[0] == "build" and state["scenario"] == "build_failure":
            print(SECRET, file=sys.stderr)
            return 63
        if args[:2] == ["image", "inspect"]:
            print(json.loads(image_manifest("new"))["config"]["digest"] if "{{.Id}}" in args else len(ARCHIVE))
        elif args[0] == "save":
            Path(args[args.index("--output") + 1]).write_bytes(ARCHIVE)
        elif args[0] == "run" and args[-1] == "image":
            sys.stdin.read()
            emit(migration_evidence("next" if state["scenario"] == "migration" else "base"))
        else:
            assert args[0] in {"build", "rm", "run", "stop"}, args
    elif command == "curl":
        assert args[-1] in {"http://127.0.0.1:18000/", "http://127.0.0.1:18000/api/health"}
    else:
        assert command in {"scp", "nc"}, command
    return 0


def run_deploy(tmp_path, scenario, lan, tailscale):
    checkout = tmp_path / "repo"
    chart = checkout / "deploy/helm/a-stock"
    shutil.copytree(ROOT / "deploy/helm/a-stock", chart)
    shutil.copyfile(ROOT / "Dockerfile", checkout / "Dockerfile")
    shutil.copytree(ROOT / "scripts", checkout / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    baseline = ROOT / "tests/fixtures/truenas_component_baseline.yaml"
    baseline_copy = checkout / "tests/fixtures" / baseline.name
    baseline_copy.parent.mkdir(parents=True)
    shutil.copyfile(baseline, baseline_copy)
    current_values = ROOT / "deploy/truenas/values-secure-manual-collection.yaml"
    values = tmp_path / "values.yaml"
    payload = yaml.safe_load(current_values.read_text(encoding="utf-8"))
    if scenario == "configuration":
        payload["service"]["nodePort"] += 1
    values.write_text(yaml.safe_dump(payload), encoding="utf-8")
    state_path = tmp_path / "target.json"
    absent = scenario == "first_install"
    state_path.write_text(json.dumps({
        "release": None if absent else load_release(chart, current_values, "old"),
        "revision": 0 if absent else BASE_REVISION,
        "db": None if absent else "base", "scenario": scenario, "writes": [], "hooks_run": [],
    }), encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for command in ("helm", "kubectl", "git", "ssh", "scp", "nc", "podman", "curl"):
        fake = fake_bin / command
        fake.write_text(
            f'#!/bin/bash\nexec {shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} {command} "$@"\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
    config = tmp_path / "deploy.env"
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("offline fixture\n", encoding="utf-8")
    settings = {
        "REPO_DIR": checkout, "TRUENAS_HOST": "192.0.2.10", "TRUENAS_SSH_USER": "fixture",
        "REMOTE_IMAGE_DIR": "/fixture/images", "K3S_API_SSH_TUNNEL": "false", "KUBECONFIG": kubeconfig,
        "HELM_VALUES_FILE": values, "IMAGE_TAG": "new", "REVIEWED_GIT_HEAD": HEAD,
        "DEPLOY_LAN_BASE_URL": lan, "DEPLOY_TAILSCALE_BASE_URL": tailscale, "DEPLOY_TMP_ROOT": tmp_path,
    }
    if scenario == "missing_review":
        del settings["REVIEWED_GIT_HEAD"]
    config.write_text("".join(f"{key}={shlex.quote(str(value))}\n" for key, value in settings.items()), encoding="utf-8")
    result = subprocess.run(
        ["bash", str(checkout / "scripts/deploy-truenas-k3s.sh"), "--env-file", str(config), "--component", "all"],
        cwd=checkout, env={
            "PATH": os.pathsep.join([str(fake_bin), str(Path(sys.executable).parent), os.defpath]),
            "TMPDIR": str(tmp_path), "FIXTURE_HELM": REAL_HELM, "FIXTURE_STATE": str(state_path),
        }, capture_output=True, text=True, timeout=60, check=False,
    )
    calls_file = state_path.with_suffix(".calls")
    calls = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()] if calls_file.exists() else []
    return result, json.loads(state_path.read_text(encoding="utf-8")), calls


if __name__ == "__main__":
    sys.exit(fake_cli(sys.argv[1], sys.argv[2:]))


@pytest.mark.skipif(REAL_HELM is None, reason="Helm is required for offline chart renders")
@pytest.mark.parametrize(
    "scenario, release_path, writes, hooks, write_state, failure_stage",
    [
        ("image_only", "image_only", ["all"], [], "written", None),
        ("first_install", "first_install", ["database", "service", "all"], ["database"], "written", None),
        ("configuration", "configuration", ["database", "service", "all"], ["database"], "written", None),
        ("migration", "migration", ["database", "service", "all"], ["database"], "written", None),
        ("build_failure", None, [], [], "not_written", "build"),
        ("missing_review", None, [], [], "not_written", "preflight"),
        ("image_drift", "image_only", [], [], "not_written", "helm"),
        ("helm_failure", "image_only", ["all"], [], "unknown", "helm"),
        ("unknown_readback", "image_only", ["all"], [], "unknown", "helm"),
        ("wrong_runtime", "image_only", ["all"], [], "written", "acceptance"),
        ("secret_changed", "image_only", ["all"], [], "written", "acceptance"),
        ("http_failure", "image_only", ["all"], [], "written", "acceptance"),
    ],
)
def test_ordinary_release_uses_real_entry_and_reports_terminal_outcome(
    tmp_path, http_server, scenario, release_path, writes, hooks, write_state, failure_stage,
):
    lan, lan_requests = http_server()
    tailscale, tailscale_requests = http_server(
        {"/": (200, "text/html", PRIVATE.encode())} if scenario == "http_failure" else None,
    )
    result, state, calls = run_deploy(tmp_path, scenario, lan, tailscale)
    assert result.stderr == ""
    assert len(result.stdout.splitlines()) == 1, (result, calls[-8:])
    receipt = json.loads(result.stdout)
    assert (result.returncode == 0) is (failure_stage is None), (receipt, calls[-8:])
    assert receipt["exit_code"] == result.returncode
    assert receipt["path"] == release_path, (receipt, calls[-8:])
    assert receipt["write_state"] == write_state, (receipt, calls[-8:])
    assert receipt["failure_stage"] == failure_stage
    upgrades = [call for call in calls if call[:2] == ["helm", "upgrade"]]
    assert len(upgrades) == len(writes)
    for call, component in zip(upgrades, writes, strict=True):
        assert f"component={component}" in call
        assert ("--no-hooks" not in call) is (component in hooks)
    assert state["writes"] == writes
    assert state["hooks_run"] == hooks
    assert not any(call[0] == "kubectl" and call[1] in {"apply", "create", "delete", "patch"} for call in calls)
    if failure_stage is None:
        assert set(receipt["acceptance"].values()) == {"passed"}
        assert all(value >= 0 for value in receipt["durations_ms"].values())
    if scenario == "missing_review":
        assert not any(call[0] in {"ssh", "kubectl", "podman"} for call in calls)
    if scenario == "image_drift":
        assert tmp_path.joinpath("target.imported").is_file()
    if scenario == "secret_changed":
        assert receipt["acceptance"]["secret"] == "failed"
    if write_state == "written":
        assert receipt["helm_revision"] == state["revision"]
        assert receipt["manifest_digest"] == digest("new")
        assert receipt["archive_bytes"] == len(ARCHIVE)
        assert receipt["commit"] == HEAD
    if failure_stage is None or scenario == "http_failure":
        assert Counter((method, url) for method, url, _ in lan_requests) == EXPECTED_GETS
        assert Counter((method, url) for method, url, _ in tailscale_requests) == EXPECTED_GETS
        assert receipt["acceptance"]["lan"] == "passed"
        assert receipt["acceptance"]["tailscale"] == ("failed" if scenario == "http_failure" else "passed")
    else:
        assert lan_requests == tailscale_requests == []
    logfile = Path(receipt["log_path"])
    assert logfile.is_file() and not logfile.is_relative_to(ROOT)
    assert logfile.is_relative_to(tmp_path)
    assert stat.S_IMODE(logfile.stat().st_mode) == 0o600
    assert stat.S_IMODE(logfile.parent.stat().st_mode) == 0o700
    log = logfile.read_text(encoding="utf-8")
    for private in (SECRET, PRIVATE):
        assert private not in result.stdout + log
