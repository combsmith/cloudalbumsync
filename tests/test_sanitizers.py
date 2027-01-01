from __future__ import annotations

from cloudalbumsync.sanitizers import (
    csv_safe_cell,
    mcp_safe_text,
    redact_sensitive_text,
    swiftbar_safe_text,
    terminal_safe_text,
)


def test_terminal_safe_text_strips_ansi_and_controls() -> None:
    raw = "\x1b[31mError\x1b[0m\x1b]52;c;ZXZpbA==\x07\nline2\t\x00ok"
    assert terminal_safe_text(raw) == "Error line2 ok"
    assert terminal_safe_text(None) == ""


def test_swiftbar_safe_text_neutralizes_pipe_directive_injection() -> None:
    injected = "Album | bash=/bin/sh param1=-c param2=id\nnext"
    safe = swiftbar_safe_text(injected)
    assert "|" not in safe
    assert "\n" not in safe
    assert "\u00a6" in safe
    assert len(swiftbar_safe_text("x" * 300, max_len=20)) == 20


def test_mcp_safe_text_strips_format_chars_and_truncates() -> None:
    raw = "Title\u200b\u202e\x07 hidden"
    assert mcp_safe_text(raw) == "Title hidden"
    assert len(mcp_safe_text("a" * 500, max_len=40)) == 40


def test_csv_safe_cell_neutralizes_formulas() -> None:
    assert csv_safe_cell("=1+1") == "'=1+1"
    assert csv_safe_cell("  @SUM(A1)") == "'  @SUM(A1)"
    assert csv_safe_cell(-42) == -42
    assert csv_safe_cell("normal") == "normal"


def test_redact_sensitive_text_scrubs_secrets_ips_paths_and_uuids() -> None:
    fake_tok = "tok_" + "ab12" * 5
    sample = (
        f"Authorization: Bearer {fake_tok} x-api-key={fake_tok} "
        "name@example.com ssh://ops@nas-host 192.0.2.5 "
        "/Users/alice/Pictures 00000000-0000-4000-8000-000000000099"
    )
    redacted = redact_sensitive_text(sample)
    assert fake_tok not in redacted
    assert "alice" not in redacted
    assert "192.0.2.5" not in redacted
    assert "00000000-0000-4000-8000-000000000099" not in redacted
    assert "<REDACTED>" in redacted
    assert "<IP>" in redacted
    assert "<UUID>" in redacted
    assert "/Users/<USER>" in redacted


def test_redacts_json_quoted_credentials_and_ipv6() -> None:
    fake_key = "abcdef" + "123456"
    fake_tok = "tok" + "123456"
    out = redact_sensitive_text(
        f'{{"x-api-key": "{fake_key}", "Authorization": "Bearer {fake_tok}"}} '
        "host fd7a:115c::1 mapped ::ffff:192.0.2.23"
    )
    assert fake_key not in out
    assert fake_tok not in out
    assert "fd7a:115c::1" not in out
    assert "192.0.2.23" not in out
    assert ".0.2.23" not in out
    assert "::ffff:" not in out


def test_redaction_keeps_homebrew_python_formula_but_not_user_hosts() -> None:
    path = "/opt/homebrew/Cellar/python@3.12/3.12.8/bin/python3.12"
    assert redact_sensitive_text(path) == path
    for leaky in ("python@3.12", "ssh://python@nas-host/x", "/python@nas-host/x", "ops@3.12/x"):
        assert "<USER>@<HOST>" in redact_sensitive_text(leaky)


def test_redaction_keeps_homebrew_python_variants_and_end_of_string() -> None:
    for kept in (
        "/opt/homebrew/opt/python@3.13",
        "/opt/homebrew/Cellar/python-freethreading@3.14/3.14.0/bin/python3",
        "/opt/homebrew/opt/python-tk@3.13/libexec",
    ):
        assert redact_sensitive_text(kept) == kept


def test_redaction_homebrew_exception_needs_a_whole_path_segment() -> None:
    for kept in ("/python@3/bin", "/opt/python@3.13\n"):
        assert redact_sensitive_text(kept) == kept
    for leaky, expected in (
        ("/python@3.13 x", "/<USER>@<HOST> x"),
        ("/python@3.13\nx", "/<USER>@<HOST>\nx"),
        ("/python@3.13.", "/<USER>@<HOST>."),
        ("/python@3..13/x", "/<USER>@<HOST>/x"),
        ("/python@3.13-nas/x", "/<USER>@<HOST>/x"),
        ("/python.x@3.13/x", "/<USER>@<HOST>/x"),
        ("/Python@3.13/x", "/<USER>@<HOST>/x"),
        ("/my-python@3.13/x", "/<USER>@<HOST>/x"),
    ):
        assert redact_sensitive_text(leaky) == expected


def test_redaction_of_user_hosts_leaves_other_tokens_unchanged() -> None:
    for text, expected in (
        ("sync-job a.b_c done", "sync-job a.b_c done"),
        ("a@ b @c", "a@ b @c"),
        ("-ops@nas: x", "<USER>@<HOST>: x"),
        ("ops@nas-@x", "<USER>@<HOST>-@x"),
        ("a@b@c", "<USER>@<HOST>@c"),
    ):
        assert redact_sensitive_text(text) == expected
