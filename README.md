# netretry

Zero-dependency CLI network retry and Clash/Mihomo/Stash Selector proxy auto-switch tool for macOS and Linux.

- Transparent wrappers for `git` (zero-fork Bash fast path for local commands) and `gh`
- Explicit `netretry run -- <cmd>` engine with built-in Service Catalog (`github`, `npm`, `pnpm`, `uv`, `pip`, `docker`, `git-generic`) and user-extensible `services.toml`
- Strict Selector-only proxy switching with cross-provider avoidance, pre-switch latency probing, cooldown lock, and redacted diagnostics
- Clean four-directory installation layout with `install / upgrade / rollback / status / uninstall` lifecycle management

> Repository scaffold initialized. Full implementation and release assets are being migrated.
