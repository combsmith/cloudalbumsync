"""Read-only stdio FastMCP server for CloudAlbumSync observability (zero path parameters)."""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from typing import Any

from .config import load_config
from .health import (
    _ENUM_KEYS,
    _configured_literals,
    evaluate_health,
    evaluate_profiles,
    existing_profiles,
    run_doctor,
)
from .ledger import ProvenanceLedger
from .sandbox import (
    SANDBOX_LEDGER,
    SANDBOX_PROBLEMS,
    SANDBOX_PROFILE_STATES,
    sandbox_health_report,
)
from .sanitizers import mcp_safe_text, redact_literal_tokens, redact_sensitive_text
from .sync_db import SyncStateStore


def _is_sandbox() -> bool:
    return os.environ.get("CLOUDALBUMSYNC_SANDBOX", "").strip() in ("1", "true", "yes")


def _clean_payload(value: Any, literals: Mapping[str, str] | None = None) -> Any:
    if isinstance(value, str):
        text = redact_literal_tokens(value, literals) if literals else value
        return mcp_safe_text(redact_sensitive_text(text))
    if isinstance(value, list):
        return [_clean_payload(item, literals) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            base_key = str(_clean_payload(str(k)))
            key = base_key
            suffix = 2
            while key in cleaned:
                key = f"{base_key}#{suffix}"
                suffix += 1
            if k in _ENUM_KEYS and isinstance(v, str):
                cleaned[key] = mcp_safe_text(redact_sensitive_text(v))
            else:
                cleaned[key] = _clean_payload(v, literals)
        return cleaned
    return value


def get_health_status() -> dict[str, Any]:
    """Return redacted four-layer CloudAlbumSync health status."""
    if _is_sandbox():
        return _clean_payload(sandbox_health_report(time.time()).to_dict())  # type: ignore[no-any-return]
    cfg = load_config()
    return _clean_payload(evaluate_health(cfg).to_dict(), _configured_literals(cfg))  # type: ignore[no-any-return]


def get_doctor_report() -> dict[str, Any]:
    """Return redacted preflight diagnostic checks."""
    if _is_sandbox():
        return _clean_payload(sandbox_health_report(time.time()).to_dict())  # type: ignore[no-any-return]
    cfg = load_config()
    return _clean_payload(run_doctor(cfg, redact=True))  # type: ignore[no-any-return]


def get_spool_summary() -> dict[str, Any]:
    """Return spool and synced-asset summary metrics."""
    report = get_health_status()
    for layer in report.get("layers", []):
        if layer.get("layer") == "spool":
            return dict(layer)
    return {"layer": "spool", "status": "unknown", "details": {}}


def get_problem_assets() -> list[dict[str, Any]]:
    """Return stalling or quarantined UUID backoff records (sanitized)."""
    if _is_sandbox():
        return _clean_payload(list(SANDBOX_PROBLEMS))  # type: ignore[no-any-return]
    cfg = load_config()
    store = SyncStateStore(cfg.state_dir, read_only=True)
    problems = [p.to_dict() for p in store.list_problem_assets()]
    return _clean_payload(problems, _configured_literals(cfg))  # type: ignore[no-any-return]


def get_recent_ledger_entries(limit: int = 20) -> list[dict[str, Any]]:
    """Return the most recent provenance ledger entries (bounded, sanitized)."""
    bounded = max(1, min(100, int(limit)))
    if _is_sandbox():
        return _clean_payload(list(SANDBOX_LEDGER)[-bounded:])  # type: ignore[no-any-return]
    cfg = load_config()
    ledger = ProvenanceLedger(
        cfg.state_dir, folder_albums=cfg.photos.nested_album_folders, create=False
    )
    entries = ledger.read_recent_entries(bounded)
    return _clean_payload([e.to_dict() for e in entries], _configured_literals(cfg))  # type: ignore[no-any-return]


def list_profile_states() -> list[dict[str, str]]:
    """Return the name and overall state (`ok`, `warn` or `error`) of each configuration."""
    if _is_sandbox():
        return _clean_payload(list(SANDBOX_PROFILE_STATES))  # type: ignore[no-any-return]
    states = [
        {"name": p.name, "overall": p.overall} for p in evaluate_profiles(existing_profiles())
    ]
    return _clean_payload(states)  # type: ignore[no-any-return]


def build_mcp_server() -> Any:
    """Construct the stdio-only FastMCP server exposing read-only diagnostic tools."""
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("cloudalbumsync")
    mcp.tool(name="cas_health_status")(get_health_status)
    mcp.tool(name="cas_doctor_report")(get_doctor_report)
    mcp.tool(name="cas_spool_summary")(get_spool_summary)
    mcp.tool(name="cas_problem_assets")(get_problem_assets)
    mcp.tool(name="cas_recent_ledger_entries")(get_recent_ledger_entries)
    mcp.tool(name="cas_list_profiles")(list_profile_states)
    return mcp


def main() -> int:
    """Run the stdio-only MCP server (no HTTP/0.0.0.0 listener exposed)."""
    server = build_mcp_server()
    server.run(transport="stdio")
    return 0
