"""Node manager — thin wrapper over SQLite-backed ``node_db``."""

from __future__ import annotations

import os
import time
from typing import Any

from . import output
from .api import ComfyUIApi
from .node_db import add_node as _add_node
from .node_db import claim_node as _claim_node
from .node_db import clear_nodes as _clear_nodes
from .node_db import list_nodes as _list_nodes
from .node_db import release_node as _release_node
from .node_db import remove_node as _remove_node
from .node_db import NodeNotFoundError

# re-export for callers that still import from here
__all__ = [
    "add_node",
    "clear_nodes",
    "list_nodes",
    "release_all",
    "release_node",
    "remove_node",
    "select_node",
    "to_api",
    "NodeNotFoundError",
]


def add_node(url: str, user: str = "", password: str = "", name: str = "", blocking: bool = True) -> None:
    _add_node(node_id=name or url.rstrip("/"), url=url, user=user, password=password, name=name, blocking=blocking)


def list_nodes() -> list[dict[str, Any]]:
    return _list_nodes()


def remove_node(name_or_url: str) -> None:
    _remove_node(name_or_url)


def clear_nodes() -> None:
    _clear_nodes()


def resolve_node_ids(keys: list[str] | None, nodes: list[dict[str, Any]] | None = None) -> list[str]:
    """Node ids for a list of node ids, names or urls (unknown keys are dropped)."""
    if not keys:
        return []
    nodes = list_nodes() if nodes is None else nodes
    wanted = {str(k).rstrip("/") for k in keys}
    return [n["id"] for n in nodes
            if n["id"] in wanted or n.get("name") in wanted or n["url"].rstrip("/") in wanted]


def select_node(task_id: str = "", affinity: str = "",
                preferred_nodes: list[str] | None = None,
                others_preferred_nodes: list[str] | None = None) -> ComfyUIApi:
    """Select a node with scheduling logic, and RESERVE it.

    Rules (in priority order):
    1. Among blocking nodes that are reachable, idle (``queue_running == 0``)
       and not already reserved, claim the best one for the workflow
       (``claim_node``: its preferred node, then a node still holding the same
       affinity group's models, then one no other workflow prefers, oldest use
       first within each).
    2. Otherwise, if any non-blocking proxy node exists, pick it (it exposes
       only POST /execute and handles concurrency internally, so it is always
       eligible).
    3. Otherwise (all nodes are blocking and busy or reserved), wait for one to
       free up.

    The reservation in step 1 is what makes load balancing work. Selection used
    to be stateless — probe, pick, return — and a node does not look busy until
    the job has been *submitted* to it. The upload happens between selecting and
    submitting, so every ``run`` process launched in the same instant saw the
    whole fleet idle and picked the same node, piling a burst onto one machine
    while the rest idled. Claiming the node atomically, ordered by last use, is
    what spreads a burst.

    Callers MUST release via :func:`release_node` when the run finishes — the
    returned client carries ``node_id`` for that.
    """
    nodes = list_nodes()
    if not nodes:
        raise NodeNotFoundError(
            "No nodes registered.  Use 'comfyui-scheduler node add --url URL' first."
        )
    preferred_ids = resolve_node_ids(preferred_nodes, nodes)
    others_ids = set(resolve_node_ids(others_preferred_nodes, nodes)) - set(preferred_ids)

    while True:
        idle_ids: list[str] = []
        nonblocking: list[tuple[ComfyUIApi, dict]] = []
        reachable = 0

        for nd in nodes:
            url = os.path.expandvars(nd["url"])
            blocking = bool(nd.get("blocking", True))
            api = ComfyUIApi(url, nd.get("user", ""), nd.get("password", ""),
                              task_id=task_id, blocking=blocking)

            # Non-blocking proxy nodes don't speak the ComfyUI REST protocol —
            # only POST /execute.  Treat them as always-eligible and skip the
            # /queue probe (it would 404 and mark the node unreachable).
            if not blocking:
                nonblocking.append((api, nd))
                reachable += 1
                continue

            try:
                q = api.get_queue()
                running = len(q.get("queue_running", []))
                reachable += 1
            except Exception:
                output.debug(f"[scheduler] node '{nd['name']}' ({url}) is unreachable")
                continue

            if running == 0:
                idle_ids.append(nd["id"])

        if reachable == 0:
            raise NodeNotFoundError(
                "No ComfyUI node is reachable. Check the server URLs and try again."
            )

        # Claim atomically: another process may take the node first, in which
        # case the candidate is simply gone and the loop retries.
        claimed = _claim_node(idle_ids, task_id, affinity=affinity,
                              preferred_ids=preferred_ids, others_preferred_ids=others_ids)
        if claimed is not None:
            api = to_api(claimed, task_id)
            api.node_id = claimed["id"]
            warm = bool(affinity) and claimed.get("last_workflow") == affinity
            output.debug(
                f"[scheduler] claimed node '{claimed['name']}' ({claimed['url']})"
                f"{' preferred' if claimed['id'] in preferred_ids else ''}{' warm' if warm else ''}"
            )
            return api

        if nonblocking:
            best = nonblocking[0]
            api = best[0]
            api.node_id = best[1]["id"]
            output.debug(
                f"[scheduler] selected non-blocking proxy '{best[1]['name']}' "
                f"({best[1]['url']})"
            )
            return api

        if idle_ids:
            # Every idle node is reserved by a run that is still starting up.
            output.debug("[scheduler] all idle nodes are reserved; waiting...")
        else:
            output.debug("[scheduler] all nodes busy (blocking=true), waiting for an idle node...")
        time.sleep(5)


def release_node(node_id: str, task_id: str = "") -> bool:
    """Release a node reserved by :func:`select_node`."""
    released = _release_node(node_id, task_id)
    if released:
        output.debug(f"[scheduler] released node '{node_id}'")
    return released


def release_all() -> int:
    """Clear every reservation. For a run that died without releasing."""
    count = 0
    for nd in list_nodes():
        if nd.get("reserved") and _release_node(nd["id"]):
            count += 1
    return count


def to_api(node: dict[str, Any], task_id: str = "") -> ComfyUIApi:
    """Create an API client from a stored node dict."""
    url = os.path.expandvars(node["url"])
    return ComfyUIApi(url, node.get("user", ""), node.get("password", ""), task_id=task_id)
