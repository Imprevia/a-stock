#!/usr/bin/env python3
"""Read Alembic evidence in a verified image or pod and classify it locally.

The caller supplies the image/pod identity and verifies it independently. The
runtime modes can also be streamed to `python -B - image` or `python -B - db`.
"""

from __future__ import annotations

import argparse
import contextlib
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import warnings


REVISION = re.compile(r"[A-Za-z0-9_]{1,32}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# env.py and revision 0001 import these application modules.
MIGRATION_DEPENDENCIES = (
    "src/market_environment/__init__.py",
    "src/market_environment/database.py",
    "src/market_environment/postgres_schema.py",
)


class EvidenceError(Exception):
    """An evidence failure with a bounded reason safe for the release receipt."""


def checked_revision(value):
    if not isinstance(value, str) or not REVISION.fullmatch(value):
        raise EvidenceError("invalid_revision")
    return value


def material_files(root):
    migration_dir = root / "alembic"
    required = [root / "alembic.ini", migration_dir / "env.py"]
    required += [root / dependency for dependency in MIGRATION_DEPENDENCIES]
    if not all(path.is_file() and path.resolve() == path for path in required):
        raise EvidenceError("migration_material_missing_or_indirect")

    files = [root / "alembic.ini", *(root / name for name in MIGRATION_DEPENDENCIES)]
    optional_package = root / "src/__init__.py"
    if optional_package.exists() or optional_package.is_symlink():
        if not optional_package.is_file() or optional_package.resolve() != optional_package:
            raise EvidenceError("migration_material_missing_or_indirect")
        files.append(optional_package)
    for path in migration_dir.rglob("*"):
        if "__pycache__" in path.relative_to(migration_dir).parts:
            continue
        if path.is_symlink() or (not path.is_dir() and not path.is_file()):
            raise EvidenceError("migration_material_missing_or_indirect")
        if path.is_file() and path.suffix not in {".pyc", ".pyo"}:
            files.append(path)
    return sorted(files)


def material_digest(root, files):
    manifest = [
        (path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
        for path in files
    ]
    encoded = json.dumps(manifest, ensure_ascii=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def configure_runtime(root):
    os.chdir(root)
    sys.path.insert(0, str(root))
    sys.dont_write_bytecode = True


def image_evidence(root):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    files = material_files(root)
    configure_runtime(root)
    with warnings.catch_warnings():
        # Alembic emits warnings for duplicate revisions and missing parents.
        warnings.simplefilter("error", UserWarning)
        directory = ScriptDirectory.from_config(Config(str(root / "alembic.ini")))
        if Path(directory.dir).resolve() != root / "alembic" or directory.sourceless:
            raise EvidenceError("unsupported_migration_layout")
        for location in directory.version_locations or [root / "alembic/versions"]:
            if not Path(location).resolve().is_relative_to(root / "alembic"):
                raise EvidenceError("unsupported_migration_layout")
        heads = directory.get_heads()
        if len(heads) != 1:
            raise EvidenceError("image_requires_single_head")
        graph = {}
        for script in directory.walk_revisions():
            if Path(script.path).resolve() not in files:
                raise EvidenceError("untracked_revision_material")
            parents = script.down_revision
            if isinstance(parents, str):
                parents = (parents,)
            graph[script.revision] = {
                "down_revisions": sorted(parents or ()),
                "dependencies": sorted(
                    dependency.revision for dependency in directory.get_revisions(script.dependencies)
                ),
            }
    evidence = {
        "kind": "image",
        "head": heads[0],
        "graph": graph,
        "material_digest": material_digest(root, files),
    }
    validate_image(evidence)
    return evidence


def db_evidence(root):
    from sqlalchemy import event

    configure_runtime(root)
    # Use the same URL, driver, and search_path as the app and migration hook.
    from src.market_environment.database import create_database_engine

    engine = create_database_engine()

    @event.listens_for(engine, "do_connect")
    def bound_connect(_dialect, _record, _args, kwargs):
        kwargs["connect_timeout"] = 5

    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            # The online env.py uses Alembic's default unqualified version table.
            relation_kind = connection.exec_driver_sql(
                "SELECT relkind FROM pg_catalog.pg_class "
                "WHERE oid = pg_catalog.to_regclass('alembic_version')"
            ).scalar_one_or_none()
            if relation_kind != "r":
                raise EvidenceError("db_version_table_unavailable")
            rows = connection.exec_driver_sql("SELECT version_num FROM alembic_version LIMIT 2").scalars().all()
            if len(rows) != 1:
                raise EvidenceError("db_requires_single_revision")
            return {"kind": "db", "revision": checked_revision(rows[0])}
    finally:
        engine.dispose()


def ancestors(graph, revision, *, include_dependencies=False):
    pending = [revision]
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        pending.extend(graph[node]["down_revisions"])
        if include_dependencies:
            pending.extend(graph[node]["dependencies"])
    return visited


def validate_image(evidence):
    if not isinstance(evidence, dict) or evidence.get("kind") != "image":
        raise EvidenceError("invalid_image_evidence")
    head = checked_revision(evidence.get("head"))
    graph = evidence.get("graph")
    digest = evidence.get("material_digest")
    if not isinstance(graph, dict) or head not in graph or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise EvidenceError("invalid_image_evidence")
    parent_ids = set()
    topology = TopologicalSorter()
    for revision, node in graph.items():
        checked_revision(revision)
        if not isinstance(node, dict) or node.keys() != {"down_revisions", "dependencies"}:
            raise EvidenceError("invalid_revision_graph")
        for edges in node.values():
            if not isinstance(edges, list) or any(checked_revision(edge) not in graph for edge in edges):
                raise EvidenceError("invalid_revision_graph")
            if edges != sorted(set(edges)):
                raise EvidenceError("invalid_revision_graph")
        parent_ids.update(node["down_revisions"])
        topology.add(revision, *node["down_revisions"], *node["dependencies"])

    try:
        topology.prepare()
    except CycleError:
        raise EvidenceError("invalid_revision_graph") from None
    if set(graph) - parent_ids != {head}:
        raise EvidenceError("image_requires_single_head")
    return head, graph, digest


def read_evidence(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise EvidenceError("evidence_unreadable") from None


def classify(candidate, current, db):
    candidate_head, candidate_graph, candidate_digest = validate_image(candidate)
    current_head, current_graph, current_digest = validate_image(current)
    if not isinstance(db, dict) or db.get("kind") != "db":
        raise EvidenceError("invalid_db_evidence")
    db_revision = checked_revision(db.get("revision"))
    if current_head != db_revision:
        raise EvidenceError("current_head_db_mismatch")
    if db_revision not in ancestors(candidate_graph, candidate_head):
        raise EvidenceError("db_revision_not_candidate_ancestor")
    for revision in ancestors(current_graph, db_revision, include_dependencies=True):
        if candidate_graph.get(revision) != current_graph[revision]:
            raise EvidenceError("applied_revision_graph_changed")

    if candidate_head == db_revision:
        if candidate_digest != current_digest:
            raise EvidenceError("same_revision_material_drift")
        status = "same"
    else:
        status = "forward"
    return {
        "status": status,
        "candidate_head": candidate_head,
        "current_head": current_head,
        "db_revision": db_revision,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("image", "db"):
        runtime_parser = commands.add_parser(mode)
        runtime_parser.add_argument("--root", type=Path, default=Path.cwd(), help="application root (default: working directory)")
    classify_parser = commands.add_parser("classify")
    classify_parser.add_argument("--candidate", type=Path, required=True)
    classify_parser.add_argument("--current", type=Path, required=True)
    classify_parser.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()

    try:
        # Keep imported code, DB driver errors, and raw configuration out of logs.
        with open(os.devnull, "w", encoding="utf-8") as quiet:
            with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
                if args.mode == "image":
                    output = image_evidence(args.root.resolve())
                elif args.mode == "db":
                    output = db_evidence(args.root.resolve())
                else:
                    output = classify(*(read_evidence(path) for path in (args.candidate, args.current, args.db)))
    except EvidenceError as exc:
        output = {"status": "blocked", "reason": str(exc)}
    except (Exception, SystemExit):
        output = {"status": "blocked", "reason": f"{args.mode}_evidence_failed"}
    print(json.dumps(output, sort_keys=True, separators=(",", ":")))
    return 1 if output.get("status") == "blocked" else 0


if __name__ == "__main__":
    sys.exit(main())
