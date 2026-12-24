# Feature Ideation — Reputable Source List (CloudAlbumSync)

> **Purpose:** Repo-local starting set of primary sources, release feeds,
> changelogs, and technical references consulted by the BMAD Analyst (Mary)
> during **Phase 2: Market Research** of
> `.github/workflows/feature-ideation.yml`.
>
> **Curation rules:** Prefer primary sources (release notes, Atom/RSS feeds,
> vendor documentation, and engineering blogs). Keep every entry justified in
> one line. Add or prune entries via pull request.

---

## 1. macOS Photos, Immich & Photo Backup Ecosystem

| Source | URL | Feed | Why it's here |
| --- | --- | --- | --- |
| Immich Releases | <https://github.com/immich-app/immich/releases> | <https://github.com/immich-app/immich/releases.atom> | External Library API, tag/album, and XMP sidecar behavior changes |
| Immich Documentation | <https://docs.immich.app/> | — | Canonical reference for External Libraries, `:ro` mounts, and sidecar writes |
| osxphotos Releases | <https://github.com/RhetTbull/osxphotos/releases> | <https://github.com/RhetTbull/osxphotos/releases.atom> | Upstream export flags, `Photos.sqlite` schema updates, and macOS compatibility |
| icloudpd Releases | <https://github.com/icloud-photos-downloader/icloud_photos_downloader/releases> | <https://github.com/icloud-photos-downloader/icloud_photos_downloader/releases.atom> | Auth/2FA breakage trends driving migration toward local macOS Photos bridges |
| ImmiBridge Releases | <https://github.com/markusressel/ImmiBridge/releases> | <https://github.com/markusressel/ImmiBridge/releases.atom> | Closest macOS/Immich one-way GUI alternative for competitive tracking |
| PhotoSync News & Changelog | <https://www.photosync-app.com/news> | — | Commercial companion sync UX and NAS/WebDAV feature parity signal |
| ExifTool News | <https://exiftool.org/> | <https://exiftool.org/rss.xml> | XMP/EXIF metadata standards, sidecar compatibility, and RAW/HEIC quirks |

## 2. Apple Platform, APFS, Swift & PhotoKit

| Source | URL | Feed | Why it's here |
| --- | --- | --- | --- |
| Apple Developer News & Releases | <https://developer.apple.com/news/releases/> | <https://developer.apple.com/news/releases/rss/releases.rss> | macOS beta releases, Xcode SDK changes, notarization, and PhotoKit updates |
| Swift.org Blog | <https://www.swift.org/blog/> | <https://www.swift.org/atom.xml> | Swift toolchain, concurrency, and macOS helper packaging evolution |
| The Eclectic Light Company | <https://eclecticlight.co/> | <https://eclecticlight.co/feed/> | Primary deep-dives on macOS TCC, Full Disk Access, `launchd`, APFS, and Photos |
| Sparkle Releases | <https://github.com/sparkle-project/Sparkle/releases> | <https://github.com/sparkle-project/Sparkle/releases.atom> | Auto-update framework updates relevant to gated Phase 3 macOS app distribution |
| SwiftBar Releases | <https://github.com/swiftbar/SwiftBar/releases> | <https://github.com/swiftbar/SwiftBar/releases.atom> | Menu-bar plugin protocol and interactive action capabilities |

## 3. Self-Hosted, NAS, Security & AI/MCP Tooling

| Source | URL | Feed | Why it's here |
| --- | --- | --- | --- |
| Self-Hosted Podcast | <https://selfhosted.show/> | <https://feeds.fireside.fm/selfhosted/rss> | Community trends across Immich, NAS backup strategies, and home servers |
| MCP Python SDK Releases | <https://github.com/modelcontextprotocol/python-sdk/releases> | <https://github.com/modelcontextprotocol/python-sdk/releases.atom> | Security fixes and protocol changes for the read-only `stdio` MCP server |
| Anthropic News | <https://www.anthropic.com/news> | <https://www.anthropic.com/rss.xml> | Agent/MCP ecosystem updates impacting `SKILL.md` onboarding and diagnostics |
| GitHub Changelog | <https://github.blog/changelog/> | <https://github.blog/changelog/feed/> | GitHub Actions, ruleset, and release-automation changes |
| GitHub Security Blog | <https://github.blog/security/> | <https://github.blog/security/feed/> | Supply-chain, OIDC trusted publishing, and secret-scanning guidance |
| OpenSSF Blog | <https://openssf.org/blog/> | <https://openssf.org/blog/feed/> | Open-source packaging and dependency hardening standards |
| Hacker News — Top | <https://news.ycombinator.com/> | <https://hnrss.org/frontpage> | Broad developer signal on Apple Photos, self-hosting, and backup tooling |
| Lobsters | <https://lobste.rs/> | <https://lobste.rs/rss> | Curated systems, macOS, and self-hosted engineering discussions |
