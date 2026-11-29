from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlencode, urlsplit, urlunsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/truenas-alembic-evidence.py"
APP_DATABASE_ENV = "MARKET_ENVIRONMENT_DATABASE_URL"


def invoke(*args, env=None, script_stdin=False):
    environment = os.environ.copy()
    environment.pop(APP_DATABASE_ENV, None)
    environment.update(env or {})
    command = [sys.executable, "-B", "-" if script_stdin else str(HELPER), *map(str, args)]
    result = subprocess.run(
        command,
        cwd=ROOT,
        input=HELPER.read_text(encoding="utf-8") if script_stdin else None,
        text=True,
        capture_output=True,
        env=environment,
        timeout=15,
        check=False,
    )
    assert result.stderr == ""
    return result.returncode, json.loads(result.stdout)


def read_image(root):
    status, evidence = invoke("image", "--root", root)
    assert status == 0, evidence
    return evidence


def classify(tmp_path, *, current, candidate, db="base_rev"):
    evidence_files = []
    for name, payload in (
        ("candidate", candidate),
        ("current", current),
        ("db", {"kind": "db", "revision": db} if isinstance(db, str) else db),
    ):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        evidence_files.extend((f"--{name}", path))
    return invoke("classify", *evidence_files)


def migration(root, revision, down_revision, *, depends_on=None):
    path = root / "alembic" / "versions" / f"{revision}.py"
    path.write_text(
        f"revision = {revision!r}\n"
        f"down_revision = {down_revision!r}\n"
        "branch_labels = None\n"
        f"depends_on = {depends_on!r}\n",
        encoding="utf-8",
    )


@pytest.fixture
def material(tmp_path):
    root = tmp_path / "material"
    (root / "alembic" / "versions").mkdir(parents=True)
    app = root / "src" / "market_environment"
    app.mkdir(parents=True)
    for filename in ("__init__.py", "database.py", "postgres_schema.py"):
        (app / filename).write_text("", encoding="utf-8")
    (root / "alembic" / "env.py").write_text("raise AssertionError('must not run env.py')\n", encoding="utf-8")
    (root / "alembic.ini").write_text("[alembic]\nscript_location = alembic\n", encoding="utf-8")
    migration(root, "base_rev", None)
    return root


def test_repository_image_can_be_streamed_into_existing_image_python():
    status, evidence = invoke("image", script_stdin=True)
    assert status == 0
    assert evidence == read_image(ROOT)
    assert evidence["graph"][evidence["head"]]["down_revisions"]
    assert evidence["material_digest"].startswith("sha256:")


def test_identical_evidence_and_dependency_only_material_drift(material, tmp_path):
    current = read_image(material)
    copied = tmp_path / "copy"
    shutil.copytree(material, copied)
    result = classify(tmp_path, current=current, candidate=read_image(copied))
    assert result == (
        0,
        {"status": "same", "current_head": "base_rev", "db_revision": "base_rev", "candidate_head": "base_rev"},
    )
    (copied / "src" / "market_environment" / "postgres_schema.py").write_text("# changed\n", encoding="utf-8")
    candidate = read_image(copied)
    assert candidate["graph"] == current["graph"]
    assert candidate["material_digest"] != current["material_digest"]
    assert classify(tmp_path, current=current, candidate=candidate) == (
        1,
        {"status": "blocked", "reason": "same_revision_material_drift"},
    )


def test_forward_handles_merge_graph_and_rejects_rewritten_history(material, tmp_path):
    current = read_image(material)
    migration(material, "left", "base_rev")
    migration(material, "right", "base_rev", depends_on="left")
    migration(material, "merge", ("right", "left"))
    candidate = read_image(material)
    assert candidate["graph"]["right"]["dependencies"] == ["left"]
    assert candidate["graph"]["merge"]["down_revisions"] == ["left", "right"]
    assert classify(tmp_path, current=current, candidate=candidate) == (
        0,
        {"status": "forward", "current_head": "base_rev", "db_revision": "base_rev", "candidate_head": "merge"},
    )
    migration(material, "inserted_below_db_revision", None)
    migration(material, "base_rev", "inserted_below_db_revision")
    assert classify(tmp_path, current=current, candidate=read_image(material)) == (
        1,
        {"status": "blocked", "reason": "applied_revision_graph_changed"},
    )


def test_candidate_with_multiple_heads_is_blocked(material):
    migration(material, "left", "base_rev")
    migration(material, "right", "base_rev")
    assert invoke("image", "--root", material) == (
        1,
        {"status": "blocked", "reason": "image_requires_single_head"},
    )


def test_db_newer_than_candidate_cannot_use_either_path(material, tmp_path):
    candidate = read_image(material)
    migration(material, "child", "base_rev")
    current = read_image(material)
    assert classify(tmp_path, current=current, candidate=candidate, db="child") == (
        1,
        {"status": "blocked", "reason": "db_revision_not_candidate_ancestor"},
    )
    assert classify(tmp_path, current=current, candidate=candidate, db="base_rev") == (
        1,
        {"status": "blocked", "reason": "current_head_db_mismatch"},
    )


def test_read_failure_is_sanitized_and_never_bootstraps(material, tmp_path):
    status, db = invoke("db", env={APP_DATABASE_ENV: "invalid://name:fixture-secret@no-connection"})
    assert (status, db) == (1, {"status": "blocked", "reason": "db_evidence_failed"})
    image = read_image(material)
    assert classify(tmp_path, current=image, candidate=image, db=db) == (
        1,
        {"status": "blocked", "reason": "invalid_db_evidence"},
    )
    assert invoke("classify", "--current", HELPER, "--candidate", HELPER, "--db", HELPER) == (
        1,
        {"status": "blocked", "reason": "evidence_unreadable"},
    )


def test_isolated_postgres_readback_uses_app_url_and_search_path(material, tmp_path):
    import psycopg

    url = os.environ.get("TRUENAS_ALEMBIC_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires a disposable loopback PostgreSQL alembic_evidence_test database")
    parsed = urlsplit(url)
    assert parsed.scheme == "postgresql"
    assert parsed.hostname in {"127.0.0.1", "::1"}
    assert parsed.path == "/alembic_evidence_test"
    assert not parsed.query

    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute("CREATE SCHEMA migration_evidence_test")
        connection.execute("CREATE TABLE public.alembic_version (version_num varchar(32))")
        connection.execute("INSERT INTO public.alembic_version VALUES ('wrong_schema')")
        connection.execute("CREATE TABLE migration_evidence_test.alembic_version (version_num varchar(32))")
        connection.execute("CREATE ROLE migration_evidence_reader")
        connection.execute("GRANT USAGE ON SCHEMA migration_evidence_test TO migration_evidence_reader")
        connection.execute("GRANT SELECT ON migration_evidence_test.alembic_version TO migration_evidence_reader")
        connection.execute("ALTER TABLE migration_evidence_test.alembic_version ENABLE ROW LEVEL SECURITY")
        connection.execute(
            "CREATE POLICY require_read_only ON migration_evidence_test.alembic_version FOR SELECT USING ("
            "current_setting('transaction_read_only') = 'on' AND "
            "current_setting('transaction_isolation') = 'repeatable read')"
        )
        options = urlencode({"options": "-csearch_path=migration_evidence_test,public -crole=migration_evidence_reader"})
        app_url = urlunsplit(parsed._replace(scheme="postgresql+psycopg", query=options))
        env = {APP_DATABASE_ENV: app_url}
        assert invoke("db", env=env, script_stdin=True) == (
            1,
            {"status": "blocked", "reason": "db_requires_single_revision"},
        )
        connection.execute("INSERT INTO migration_evidence_test.alembic_version VALUES ('base_rev')")
        code, db = invoke("db", env=env, script_stdin=True)
        assert (code, db) == (0, {"kind": "db", "revision": "base_rev"})
        current = read_image(material)
        assert classify(tmp_path, current=current, candidate=current, db=db)[1]["status"] == "same"
        migration(material, "child", "base_rev")
        assert classify(tmp_path, current=current, candidate=read_image(material), db=db)[1]["status"] == "forward"
        connection.execute("INSERT INTO migration_evidence_test.alembic_version VALUES ('second_current')")
        assert invoke("db", env=env) == (1, {"status": "blocked", "reason": "db_requires_single_revision"})
        connection.execute("DROP TABLE migration_evidence_test.alembic_version")
        connection.execute("DROP TABLE public.alembic_version")
        assert invoke("db", env=env) == (1, {"status": "blocked", "reason": "db_version_table_unavailable"})
        connection.execute("DROP SCHEMA migration_evidence_test")
        connection.execute("DROP ROLE migration_evidence_reader")
