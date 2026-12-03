"""SQLite-backed node storage."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .workflow_db import ensure_db, find_project_root, get_connection

# A node is reserved from the moment it is selected until its run finishes.
# Without this, selection is stateless: several `run` processes started at the
# same instant all see every node idle and all pick the same one, because a node
# only looks busy once the job has actually been submitted to it.
#
# The reservation is deliberately short-lived and needs to be: once the job is
# submitted, the node's own queue (``queue_running``) reports it busy and the
# live probe takes over. The reservation only has to cover the gap between
# selecting a node and submitting to it — the upload window — so a stale
# reservation expires quickly rather than stranding a healthy node after a
# crash. Override with COMFYUI_SCHEDULER_RESERVATION_TTL (seconds).
DEFAULT_RESERVATION_TTL = 900.0


def reservation_ttl() -> float:
    """How long a reservation is honoured before it is treated as abandoned."""
    raw = os.environ.get("COMFYUI_SCHEDULER_RESERVATION_TTL", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_RESERVATION_TTL
    return value if value > 0 else DEFAULT_RESERVATION_TTL


def _now() -> str:
    """Fixed-width UTC timestamp; lexicographic order equals chronological.

    The reservation queries compare these as strings, so the format must not
    vary in width or offset.

    Microsecond resolution is required, not cosmetic: the least-recently-used
    ordering is what rotates between free nodes, and whole-second timestamps
    made every node claimed in the same second compare equal — so the tie fell
    back to ``id ASC`` and the rotation collapsed onto the first node again.
    """
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _node_table() -> str:
    return """
        CREATE TABLE IF NOT EXISTS node (
            id           TEXT PRIMARY KEY,
            url          TEXT    NOT NULL,
            user         TEXT    NOT NULL DEFAULT '',
            password     TEXT    NOT NULL DEFAULT '',
            name         TEXT    NOT NULL DEFAULT '',
            blocking     INTEGER NOT NULL DEFAULT 1,
            created_at   TEXT    NOT NULL,
            updated_at   TEXT    NOT NULL,
            last_used_at TEXT    NOT NULL DEFAULT '',
            reserved_at  TEXT    NOT NULL DEFAULT '',
            reserved_by  TEXT    NOT NULL DEFAULT '',
            last_workflow TEXT   NOT NULL DEFAULT ''
        )
    """


# Columns added after the first release. ``CREATE TABLE IF NOT EXISTS`` leaves an
# existing table alone, so a database created by an older version needs them
# added explicitly.
_ADDED_COLUMNS = (
    ("last_used_at", "TEXT NOT NULL DEFAULT ''"),
    ("reserved_at", "TEXT NOT NULL DEFAULT ''"),
    ("reserved_by", "TEXT NOT NULL DEFAULT ''"),
    ("last_workflow", "TEXT NOT NULL DEFAULT ''"),
)


def _open() -> Any:
    """Open the node database with the table and any new columns in place."""
    project_root = find_project_root(Path.cwd())
    db_path = ensure_db(project_root)
    conn = get_connection(db_path)
    conn.execute(_node_table())

    existing = {row[1] for row in conn.execute("PRAGMA table_info(node)")}
    for column, declaration in _ADDED_COLUMNS:
        if column not in existing:
            conn.execute(f"ALTER TABLE node ADD COLUMN {column} {declaration}")
    conn.commit()
    return conn


def _row_to_node(row: Any) -> dict[str, Any]:
    reserved_at = row[7] or ""
    return {
        "id": row[0],
        "url": os.path.expandvars(row[1]),
        "user": row[2],
        "password": row[3],
        "name": row[4],
        "blocking": bool(row[5]),
        "last_used_at": row[6] or "",
        "reserved_at": reserved_at,
        "reserved_by": row[8] or "",
        # Whether the reservation is live RIGHT NOW. The raw timestamp needs the
        # TTL to interpret, so report the conclusion rather than making every
        # caller re-derive it.
        "reserved": bool(reserved_at) and reserved_at >= _stale_before(),
        # The affinity key of the last workflow claimed onto this node: its
        # models are most likely still loaded there.
        "last_workflow": row[9] or "",
    }


def _stale_before(ttl: float | None = None) -> str:
    """The cutoff below which a reservation counts as abandoned."""
    ttl = reservation_ttl() if ttl is None else ttl
    return datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() - ttl, tz=timezone.utc
    ).isoformat(timespec="microseconds")


_NODE_COLUMNS = ("id, url, user, password, name, blocking, "
                 "last_used_at, reserved_at, reserved_by, last_workflow")


def _id_list(ids: list[str] | set[str] | None) -> tuple[str, tuple[str, ...]]:
    """SQL ``IN (...)`` placeholders for *ids*; an empty list matches no node.

    (Empty becomes ``('')`` - no node id is empty - rather than ``(NULL)``, under
    which ``NOT IN`` is never true.)
    """
    ids = tuple(ids or ())
    return (",".join("?" * len(ids)) if ids else "''"), ids


def claim_node(eligible_ids: list[str], task_id: str,
               ttl: float | None = None, affinity: str = "",
               preferred_ids: list[str] | None = None,
               others_preferred_ids: list[str] | set[str] | None = None) -> dict[str, Any] | None:
    """Atomically reserve the best eligible node for a workflow.

    Two properties matter, and neither is optional:

    * **Atomicity.** Read-then-write happens inside a single ``BEGIN IMMEDIATE``
      transaction, so concurrent ``run`` processes are serialised on the claim.
      Reading first and writing afterwards would leave exactly the race this
      function exists to close.
    * **Least-recently-used ordering within a tier.** Among equally good free
      nodes the oldest ``last_used_at`` wins — never the lowest id. Ordering by
      id makes the first-listed node win every tie, which is how a whole burst
      ended up on one node while five sat idle.

    Workflow affinity: loading a workflow's models onto a node is the slow part
    of a run, so a free node is chosen by tier before age:

    0. a node the workflow names in ``preferred_nodes``;
    1. a node whose last claimed workflow has the same *affinity* key (its
       models are still loaded);
    2. a node no other workflow prefers;
    3. any other free node.

    Only free nodes are ever candidates, so a burst still spreads over the whole
    fleet: the first job lands on the warm node, the rest on the next tiers.

    Returns the claimed node, or None when every eligible node is already
    reserved by another run.
    """
    if not eligible_ids:
        return None

    stale_before = _stale_before(ttl)
    eligible_sql, eligible = _id_list(eligible_ids)
    preferred_sql, preferred = _id_list(preferred_ids)
    others_sql, others = _id_list(others_preferred_ids)

    conn = _open()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"""
            SELECT {_NODE_COLUMNS} FROM node
            WHERE id IN ({eligible_sql})
              AND (reserved_at = '' OR reserved_at < ?)
            ORDER BY
              CASE
                WHEN id IN ({preferred_sql}) THEN 0
                WHEN ? <> '' AND last_workflow = ? THEN 1
                WHEN id NOT IN ({others_sql}) THEN 2
                ELSE 3
              END,
              last_used_at ASC, id ASC
            LIMIT 1
            """,
            (*eligible, stale_before, *preferred, affinity, affinity, *others),
        ).fetchone()

        if row is None:
            conn.execute("ROLLBACK")
            return None

        now = _now()
        conn.execute(
            "UPDATE node SET last_used_at = ?, reserved_at = ?, reserved_by = ?, "
            "last_workflow = ? WHERE id = ?",
            (now, now, task_id, affinity, row[0]),
        )
        conn.execute("COMMIT")
        return _row_to_node(row)
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def release_node(node_id: str, task_id: str = "") -> bool:
    """Drop a node's reservation. Returns False if it was not reserved by us.

    Matching on the task id keeps a late release (a run that finished after its
    own reservation had already gone stale and been reclaimed) from clearing the
    reservation of whoever holds the node now.
    """
    if not node_id:
        return False
    conn = _open()
    try:
        if task_id:
            cursor = conn.execute(
                "UPDATE node SET reserved_at = '', reserved_by = '' "
                "WHERE id = ? AND reserved_by = ?",
                (node_id, task_id),
            )
        else:
            cursor = conn.execute(
                "UPDATE node SET reserved_at = '', reserved_by = '' WHERE id = ?",
                (node_id,),
            )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def add_node(node_id: str, url: str, user: str = "", password: str = "",
             name: str = "", blocking: bool = True) -> None:
    """Upsert a node by *node_id*."""
    conn = _open()
    now = _now()
    expanded_url = os.path.expandvars(url).rstrip("/")
    conn.execute(
        """
        INSERT INTO node (id, url, user, password, name, blocking, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            url        = excluded.url,
            user       = excluded.user,
            password   = excluded.password,
            name       = excluded.name,
            blocking   = excluded.blocking,
            updated_at = excluded.updated_at
        """,
        (node_id, expanded_url, user, password, name or node_id,
         int(blocking), now, now),
    )
    conn.commit()
    conn.close()


def list_nodes() -> list[dict[str, Any]]:
    try:
        project_root = find_project_root(Path.cwd())
    except FileNotFoundError:
        return []
    db_path = ensure_db(project_root)
    if not db_path.exists():
        return []
    conn = _open()
    rows = conn.execute(f"SELECT {_NODE_COLUMNS} FROM node ORDER BY id").fetchall()
    conn.close()
    return [_row_to_node(r) for r in rows]


def remove_node(key: str) -> None:
    key = key.rstrip("/")
    conn = _open()
    cursor = conn.execute(
        "DELETE FROM node WHERE id = ? OR url = ? OR name = ?", (key, key, key)
    )
    conn.commit()
    deleted = cursor.rowcount
    conn.close()
    if deleted == 0:
        raise NodeNotFoundError(f"No node matching '{key}'.")


def clear_nodes() -> None:
    conn = _open()
    conn.execute("DELETE FROM node")
    conn.commit()
    conn.close()


class NodeNotFoundError(Exception):
    pass
