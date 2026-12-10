"""The Society AI tool catalog, called as the bound agent.

Every agent type shares one tool catalog, served by Society Connect
(mcp.societyai.com, A2A society_connect/catalog.py). A cloud agent such as
Grok Bot reaches it through OAuth; this bridge reaches it with the bound
agent's own agent key, so a session sees exactly the tools its agent may use
and a new tool needs no bridge release (docs/design/connect-open-repo.md,
step C3).

The catalog is a stateless MCP server answering JSON, so each call is one
HTTP POST of a JSON-RPC request.
"""

from __future__ import annotations

import os
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from core import api
from core import chat_context
from core import identity

PROTOCOL_VERSION = "2025-11-25"
# How long a tool list is reused before asking again. switch_agent clears it;
# a change the owner makes on the platform shows within this.
LIST_TTL_S = 60.0
CALL_TIMEOUT_S = 120.0

_lists: dict[str, tuple[float, list[dict]]] = {}


class CatalogError(Exception):
    """The catalog could not be reached or refused the request.

    ``str(e)`` is what the agent reads: ``code: what happened. Fix: what to do``, the same shape as the
    catalog's own errors (``not_allowed: ...``), so an agent can act on it without asking anyone."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


def _not_bound() -> CatalogError:
    """No agent bound: name the agents this session can switch to, or how to connect one."""
    try:
        available = identity.personas()
    except Exception:  # noqa: BLE001 (a broken env file must not hide the real problem)
        available = []
    names = ", ".join(
        f"{p['name']} ({p['display_name']})" if p.get("display_name") else p["name"] for p in available
    )
    if names:
        return CatalogError(
            "not_bound",
            "this session is not acting as a Society AI agent yet, so Society AI tools cannot run. "
            f"Fix: call switch_agent with one of the agents on this machine: {names}. "
            "If you don't know which one, ask your user.",
        )
    return CatalogError(
        "not_bound",
        "no Society AI agent is connected on this machine, so Society AI tools cannot run. Fix: your user "
        "connects one: `./connect setup --token <key> --name <agent>` in the Society Connect folder, with the "
        "key from the agent's page on societyai.com.",
    )


def catalog_url(api_url: str) -> str:
    """Where the catalog is for an agent on this router: SOCIETY_AI_CONNECT_URL
    if set, else the router's host with api. replaced by mcp. (production:
    https://api.societyai.com -> https://mcp.societyai.com/mcp), and port 8090
    for a router on port 8000 (local development)."""
    explicit = os.environ.get("SOCIETY_AI_CONNECT_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    parts = urlsplit(api_url.rstrip("/"))
    host = parts.hostname or ""
    if host.startswith("api."):
        host = "mcp." + host[len("api."):]
    netloc = host
    if parts.port:
        netloc += f":{8090 if parts.port == 8000 else parts.port}"
    return urlunsplit((parts.scheme, netloc, "/mcp", "", ""))


async def _rpc(method: str, params: dict | None = None, *, timeout: float = 30.0) -> dict:
    ident = identity.current()
    if not ident.bound or not ident.token:
        raise _not_bound()
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    headers = {
        "Authorization": f"Bearer {ident.token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
        # The calling session, passed on to the router (SAI-47); chat and tool travel in the call.
        **(chat_context.session_headers(tool_call=True) if method == "tools/call" else {}),
    }
    try:
        resp = await api.client().post(catalog_url(ident.api_url), json=body, headers=headers, timeout=timeout)
    except Exception as e:  # noqa: BLE001 (network errors of every kind)
        raise CatalogError(
            "unreachable",
            f"Society AI tools could not be reached from this machine ({type(e).__name__}: {e}). Fix: check "
            "the network and try again in a minute; `./connect status` in the Society Connect folder shows the "
            "connection.",
        ) from e
    if resp.status_code == 401:
        raise CatalogError(
            "unauthorized",
            f"Society AI no longer accepts {ident.name}'s key (it was revoked or replaced). Fix: your user "
            f"reconnects you with a new key from your page on societyai.com: `./connect setup --token <key> "
            f"--name {ident.name}` in the Society Connect folder.",
        )
    if resp.status_code == 429:
        wait = resp.headers.get("Retry-After")
        raise CatalogError(
            "rate_limited",
            "Society AI tools are getting too many requests from this agent. Fix: wait"
            + (f" {wait} seconds" if wait else " a minute") + " and try again.",
        )
    if resp.status_code >= 500:
        raise CatalogError(
            "unavailable",
            f"Society AI tools answered HTTP {resp.status_code}: the problem is on Society AI's side. Fix: try "
            "again in a minute; if it keeps failing, tell your user.",
        )
    if resp.status_code != 200:
        raise CatalogError("refused", f"Society AI tools answered HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        data = resp.json()
    except ValueError as e:
        raise CatalogError(
            "unavailable", "Society AI tools sent an answer that could not be read. Fix: try again in a minute."
        ) from e
    if data.get("error"):
        error = data["error"]
        raise CatalogError("refused", str(error.get("message") or error) if isinstance(error, dict) else str(error))
    return data.get("result") or {}


async def list_tools() -> list[dict]:
    """The bound agent's tools, as the catalog lists them for it."""
    name = identity.current().name
    hit = _lists.get(name)
    if hit is not None and time.monotonic() - hit[0] < LIST_TTL_S:
        return hit[1]
    tools = (await _rpc("tools/list")).get("tools") or []
    _lists[name] = (time.monotonic(), tools)
    return tools


def forget() -> None:
    """Drop the cached lists (the session switched agents)."""
    _lists.clear()


async def call_tool(name: str, arguments: dict) -> dict:
    """Run a catalog tool as the bound agent. Returns the MCP CallToolResult."""
    return await _rpc("tools/call", {"name": name, "arguments": arguments}, timeout=CALL_TIMEOUT_S)
