from __future__ import annotations

import inspect

import pytest

from cloudalbumsync import mcp_server


def test_mcp_server_sandbox_tools_and_sanitization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUDALBUMSYNC_SANDBOX", "1")
    health = mcp_server.get_health_status()
    assert health["sandbox"] is True
    assert health["overall"] == "ok"

    doctor = mcp_server.get_doctor_report()
    assert doctor["sandbox"] is True

    spool = mcp_server.get_spool_summary()
    assert spool["layer"] == "spool"

    problems = mcp_server.get_problem_assets()
    assert len(problems) == 1
    assert "<UUID>" in str(problems[0]["uuid"])

    entries = mcp_server.get_recent_ledger_entries(limit=1)
    assert len(entries) == 1


def test_mcp_server_builds_stdio_fastmcp_with_zero_path_params() -> None:
    pytest.importorskip("mcp")
    server = mcp_server.build_mcp_server()
    assert server is not None
    # Verify public helper signatures expose no filesystem path arguments.
    for fn in (
        mcp_server.get_health_status,
        mcp_server.get_doctor_report,
        mcp_server.get_spool_summary,
        mcp_server.get_problem_assets,
        mcp_server.get_recent_ledger_entries,
    ):
        params = list(inspect.signature(fn).parameters)
        expected = ["limit"] if fn is mcp_server.get_recent_ledger_entries else []
        assert params == expected
