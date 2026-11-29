import copy
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = runpy.run_path(str(ROOT / "scripts/validate-scheduling-packet.py"))
RELEASE = "a-stock"
NAMESPACE = "a-stock"
REPOSITORY = "localhost/a-stock-market-environment"


@pytest.fixture(scope="module")
def release_packets():
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("Helm is required to render the release fixtures")
    packets = []
    for tag in ("old", "new"):
        render = subprocess.check_output(
            [helm, "template", RELEASE, "deploy/helm/a-stock", "-n", NAMESPACE,
             "-f", "deploy/truenas/values-secure-manual-collection.yaml", "--set",
             f"image.repository={REPOSITORY},image.tag={tag},component=all"],
            cwd=ROOT, text=True,
        )
        packets.append([item for item in yaml.safe_load_all(render) if item])
    return packets


def application_delta(current, candidate, **settings):
    values = {"image": {"repository": REPOSITORY, "tag": "old"}, "unused": True}
    return VALIDATOR["compare_application_images_only"](
        current, candidate, values,
        {"image": {"repository": REPOSITORY, "tag": "new"}, "unused": True, **settings},
        RELEASE, NAMESPACE,
    )


def test_exact_dashboard_and_schema_image_delta(release_packets):
    assert application_delta(*release_packets)
    assert not application_delta(*release_packets, unused=1)


@pytest.mark.parametrize("change", ["service", "hook-weight", "hook-delete-policy", "owner", "extra-resource"])
def test_non_image_delta_is_not_eligible(release_packets, change):
    current, candidate = copy.deepcopy(release_packets)
    if change == "service":
        next(item for item in candidate if item["kind"] == "Service")["spec"]["ports"][0]["port"] += 1
    elif change == "hook-weight":
        next(item for item in candidate if item["kind"] == "Job")["metadata"]["annotations"]["helm.sh/hook-weight"] = "1"
    elif change == "hook-delete-policy":
        next(item for item in candidate if item["kind"] == "Job")["metadata"]["annotations"]["helm.sh/hook-delete-policy"] = "hook-succeeded"
    elif change == "owner":
        next(item for item in candidate if item["kind"] == "Service")["metadata"]["annotations"]["meta.helm.sh/release-name"] = "other"
    else:
        service = copy.deepcopy(next(item for item in candidate if item["kind"] == "Service"))
        service["metadata"]["name"] += "-other"
        candidate.append(service)
    if change.startswith("hook-"):
        with pytest.raises(SystemExit):
            application_delta(current, candidate)
    else:
        assert not application_delta(current, candidate)


@pytest.mark.parametrize("drift", [None, "missing-owner", "wrong-owner", "resource", "missing-resource"])
def test_complete_live_ownership_and_drift(release_packets, drift):
    stored = VALIDATOR["without_helm_hooks"](release_packets[0])
    live = copy.deepcopy(stored)
    for item in live:
        metadata = item["metadata"]
        metadata["namespace"] = NAMESPACE
        metadata["resourceVersion"] = "42"
        metadata.setdefault("annotations", {}).update({
            "meta.helm.sh/release-name": RELEASE,
            "meta.helm.sh/release-namespace": NAMESPACE,
        })
    service = next(item for item in live if item["kind"] == "Service")
    if drift == "missing-owner":
        service["metadata"]["annotations"].pop("meta.helm.sh/release-name")
    elif drift == "wrong-owner":
        service["metadata"]["annotations"]["meta.helm.sh/release-name"] = "other"
    elif drift == "resource":
        service["spec"]["ports"][0]["port"] += 1
    elif drift == "missing-resource":
        live.remove(service)
    compare = VALIDATOR["compare_complete_live_release"]
    if drift:
        with pytest.raises(SystemExit):
            compare(live, stored, RELEASE, NAMESPACE)
    else:
        compare(live, stored, RELEASE, NAMESPACE)
