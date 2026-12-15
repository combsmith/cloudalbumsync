#!/usr/bin/env bats
# Compliance regression guard for the agent-instruction pointer form
# (combsmith/.github → standards/agent-standards.md, standards/agent-pointers/).
#
# AGENTS.md is the single source of agent instructions. CLAUDE.md and GEMINI.md
# must be exactly the one line `@AGENTS.md` (one trailing newline), and
# .github/copilot-instructions.md must be the short canonical pointer. The org
# `instruction-hygiene` check enforces the same rules.

ROOT="${BATS_TEST_DIRNAME}/.."

@test "CLAUDE.md is exactly '@AGENTS.md' with one trailing newline" {
  [ -f "$ROOT/CLAUDE.md" ]
  printf '@AGENTS.md\n' | cmp -s "$ROOT/CLAUDE.md" -
}

@test "GEMINI.md is exactly '@AGENTS.md' with one trailing newline" {
  [ -f "$ROOT/GEMINI.md" ]
  printf '@AGENTS.md\n' | cmp -s "$ROOT/GEMINI.md" -
}

@test "copilot-instructions.md is the short AGENTS.md pointer (under 2 KB)" {
  f="$ROOT/.github/copilot-instructions.md"
  [ -f "$f" ]
  [ $(wc -c < "$f") -lt 2048 ]
  grep -qF '[`AGENTS.md`](../AGENTS.md)' "$f"
  grep -qF 'Do not add rules to this file.' "$f"
}

@test "AGENTS.md stays under 16 KB" {
  [ $(wc -c < "$ROOT/AGENTS.md") -lt 16384 ]
}
