"""Shared database helpers for workflow import / doc generation."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import yaml


def find_project_root(start: Path) -> Path:
    """Resolve the project root directory.

    Resolution order:

    1. ``COMFYUI_SCHEDULER_HOME`` environment variable.
    2. Walk upward from the package installation directory.
    3. Walk upward from *start* (usually CWD).
    """
    # 1. Environment variable
    env_home = os.environ.get("COMFYUI_SCHEDULER_HOME")
    if env_home:
        return Path(env_home).resolve()

    # 2. Package installation path
    pkg_dir = Path(__file__).resolve().parent
    candidate = pkg_dir
    while True:
        if (candidate / "pyproject.toml").exists():
            return candidate
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent

    # 3. CWD fallback
    candidate = start.resolve()
    while True:
        if (candidate / "pyproject.toml").exists():
            return candidate
        parent = candidate.parent
        if parent == candidate:
            raise FileNotFoundError("Cannot locate project root (pyproject.toml)")
        candidate = parent


def ensure_db(project_root: Path) -> Path:
    """Create the db directory and return the database file path."""
    db_dir = project_root / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "workflows.db"


def get_connection(db_path: Path) -> sqlite3.Connection:
    """Open a connection and create the workflow table if it does not exist."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS workflow (
            id                  TEXT PRIMARY KEY,
            status              TEXT    NOT NULL DEFAULT 'enabled',
            type                TEXT    NOT NULL,
            purpose             TEXT    NOT NULL DEFAULT '',
            output_type         TEXT    NOT NULL DEFAULT '',
            input_node_mapping  TEXT    NOT NULL DEFAULT '{}',
            workflow_config     TEXT    NOT NULL,
            command_example     TEXT    NOT NULL DEFAULT '',
            created_at          TEXT    NOT NULL,
            updated_at          TEXT    NOT NULL,
            affinity_group      TEXT    NOT NULL DEFAULT '',
            preferred_nodes     TEXT    NOT NULL DEFAULT '[]'
        )
        """
    )
    # Scheduling columns added later; an older database gets them here.
    existing = {row[1] for row in conn.execute("PRAGMA table_info(workflow)")}
    for column, declaration in (("affinity_group", "TEXT NOT NULL DEFAULT ''"),
                                ("preferred_nodes", "TEXT NOT NULL DEFAULT '[]'")):
        if column not in existing:
            conn.execute(f"ALTER TABLE workflow ADD COLUMN {column} {declaration}")
    conn.commit()
    return conn


def scheduling(conn: sqlite3.Connection, workflow_id: str) -> tuple[str, list[str], list[str]]:
    """How to place *workflow_id*: ``(affinity key, its preferred nodes, nodes other workflows prefer)``.

    The affinity key is the meta's ``affinity_group`` (workflows sharing their
    models, e.g. the Qwen-Image edits and text-to-image) or else the id.
    """
    rows = conn.execute("SELECT id, affinity_group, preferred_nodes FROM workflow").fetchall()
    affinity, own, others = workflow_id, [], []
    for wid, group, preferred in rows:
        nodes = json.loads(preferred or "[]")
        if wid == workflow_id:
            affinity, own = (group or wid), nodes
        else:
            others.extend(nodes)
    return affinity, own, others


def upsert_workflow(conn: sqlite3.Connection, meta: dict, workflow_config: dict) -> None:
    """Insert or update a single workflow row (does NOT commit)."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    mapping_json = json.dumps(meta.get("input_node_mapping", {}), ensure_ascii=False)
    wf_json = json.dumps(workflow_config, ensure_ascii=False)

    preferred = meta.get("preferred_nodes") or []
    if isinstance(preferred, str):
        preferred = [preferred]
    conn.execute(
        """
        INSERT INTO workflow (id, status, type, purpose, output_type,
                              input_node_mapping, workflow_config,
                              command_example,
                              created_at, updated_at,
                              affinity_group, preferred_nodes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            status             = excluded.status,
            type               = excluded.type,
            purpose            = excluded.purpose,
            output_type        = excluded.output_type,
            input_node_mapping = excluded.input_node_mapping,
            workflow_config    = excluded.workflow_config,
            command_example    = excluded.command_example,
            updated_at         = excluded.updated_at,
            affinity_group     = excluded.affinity_group,
            preferred_nodes    = excluded.preferred_nodes
        """,
        (
            meta["id"],
            meta.get("status", "enabled"),
            meta.get("type", ""),
            meta.get("purpose", ""),
            meta.get("output_type", ""),
            mapping_json,
            wf_json,
            meta.get("command_example", "").strip(),
            now,
            now,
            str(meta.get("affinity_group") or "").strip(),
            json.dumps([str(n) for n in preferred], ensure_ascii=False),
        ),
    )


def load_meta_and_workflow(project_root: Path, meta_rel_path: str) -> tuple[dict, dict]:
    """Parse a meta YAML file and its referenced workflow JSON.

    Returns ``(meta, workflow_config)``.
    """
    meta_path = project_root / meta_rel_path
    if not meta_path.exists():
        raise FileNotFoundError(f"Meta file not found: {meta_path}")

    with open(meta_path, "r", encoding="utf-8") as fh:
        meta = yaml.safe_load(fh)

    api_json_rel = meta.get("api_json_file", "")
    workflow_path = project_root / api_json_rel
    if not workflow_path.exists():
        raise FileNotFoundError(f"Workflow file not found: {workflow_path}")

    with open(workflow_path, "r", encoding="utf-8") as fh:
        workflow_config = json.load(fh)

    return meta, workflow_config


def load_workflow_direct(project_root: Path, rel_path: str) -> tuple[dict, dict]:
    """Load a workflow JSON file directly, auto-resolving its meta YAML.

    Looks for a matching meta file in ``data/default_workflows/meta/``
    named ``{stem}_meta.yaml``.  If none is found, a minimal meta dict is
    generated from the JSON filename.

    Returns ``(meta, workflow_config)``.
    """
    wf_path = project_root / rel_path
    if not wf_path.exists():
        raise FileNotFoundError(f"Workflow file not found: {wf_path}")

    with open(wf_path, "r", encoding="utf-8") as fh:
        workflow_config = json.load(fh)

    stem = wf_path.stem
    meta_dir = project_root / "data" / "default_workflows" / "meta"

    candidates = [
        meta_dir / f"{stem}_meta.yaml",
        meta_dir / f"{stem}.yaml",
    ]
    meta_path = next((c for c in candidates if c.exists()), None)

    if meta_path is not None:
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = yaml.safe_load(fh)
    else:
        meta = {
            "id": stem,
            "status": "enabled",
            "type": "",
            "purpose": "",
            "output_type": "",
            "api_json_file": rel_path,
            "input_node_mapping": {},
        }

    return meta, workflow_config


def resolve_import(project_root: Path, rel_path: str) -> tuple[dict, dict]:
    """Dispatch to the correct loader based on file extension.

    ``.yaml`` / ``.yml`` → meta-driven import (``load_meta_and_workflow``).
    ``.json``           → direct import (``load_workflow_direct``).
    """
    ext = Path(rel_path).suffix.lower()
    if ext in (".yaml", ".yml"):
        return load_meta_and_workflow(project_root, rel_path)
    if ext == ".json":
        return load_workflow_direct(project_root, rel_path)
    raise ValueError(f"Unsupported file type: {ext}")
