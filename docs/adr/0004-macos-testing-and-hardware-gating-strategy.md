# ADR-0004: Four-Tier macOS Testing and Single-Mac Hardware Gating Strategy

- **Status:** Accepted
- **Date:** 2026-12-25

## Context

`cloudalbumsync` integrates closely with macOS subsystems — `Photos.sqlite`, `PhotoKit`, `JXA`, `codesign`, `TCC`, `launchd`, `pmset`, `openrsync`, and Homebrew — yet maintainers typically operate at most one personal Mac running the **latest macOS release only**. Automated planning and review workflows must therefore test multi-release behavior and macOS invariants reliably without assuming ownership of older physical Macs, paid cloud Mac fleets, or unsafe public-repo self-hosted runners.

## Decision

Adopt a four-tier testing and hardware gating strategy:

1. **Tier 1 — Hermetic Linux CI (`ubuntu-latest`, every PR):**
   Enforces `>= 90%` branch+line coverage, `mypy --strict`, `ruff`, `gitleaks`, and recorded fixture tests for `codesign` and `openrsync`. Target additions tracked in the backlog (not yet present on `main`) extend this tier with a frozen multi-version `Photos.sqlite` DDL/schema-fingerprint corpus covering macOS 15–27 `PLModelVersion` releases and recorded `pmset` / `ssh -G` fixtures, so multi-OS drift is caught hermetically without older-Mac hardware.
2. **Tier 2 — GitHub-hosted macOS runners (`macos-latest` active per PR; optional `macos-15`/`macos-26` matrix planned):**
   Today `macos-smoke` runs on `macos-latest` to build the wheel, compile `AlbumRemoveHelper.swift` with `swiftc -warnings-as-errors`, check the SwiftBar shell template, and run `pytest` (including APFS `PinnedDir` `O_NOFOLLOW` and real `codesign`). Planned additions for future Swift, Homebrew, and release workflows include a `macos-15`/`macos-26` matrix, `plutil -lint`, loopback `openrsync` checks, and `brew audit --strict` / `brew install --build-from-source` / `brew test`. Hard ceiling: SIP-protected `TCC.db` prevents headless Full Disk Access, Automation, and Local Network grants, and hosted runners lack a live iCloud `photolibraryd` session.
3. **Tier 3 — Optional local Apple Silicon VMs (`Tart` / `Virtualization.framework`):**
   When interactive TCC approval or multi-release execution is needed, maintainers may boot clean, snapshot-able macOS guest VMs on their Apple Silicon Mac for interactive TCC prompt checks, `launchctl bootstrap gui/$UID`, and destructive or crash-injection `PhotoKit`/JXA benchmarks on disposable System Photo Libraries without risking personal photos.
4. **Tier 4 — Personal Mac on latest macOS only (milestone gate):**
   Reserve final `dev-lead:hands-off` validation checks requiring real iCloud `Optimize Mac Storage`, live `Aqua` `launchd` agents, and a live NAS/Immich server for a secondary macOS user account or disposable library on the single latest-OS Mac. Backlog items must never assume multiple physical Macs or older macOS hardware, and personal hardware must **never** be registered as a self-hosted GitHub Actions runner on a public repository.

## Rejected Alternatives

- **Paid cloud Mac fleets:** High monthly cost (24-hour Apple host allocation minimums) while remaining blocked on interactive SIP-protected TCC approvals without MDM/ABM PPPC profiles.
- **Self-hosted GitHub Actions runner on a personal Mac:** Unacceptable fork/workflow RCE and credential-exposure blast radius on a public repository.
