# Release & Install Guide

`netretry` uses a four-directory installation layout so the source repository never participates in the runtime path and user configuration/state are strictly preserved across upgrades, rollbacks, and default uninstalls.

## Directory Layout

| Directory | Default | Purpose |
| --- | --- | --- |
| Runtime | `~/.local/share/netretry/` | `releases/<ver>/`, atomic `current` and `previous` symlinks |
| Binaries | `~/.local/bin/` | Symlinks for `netretry`, `git`, `gh`, `gitr`, `ghr`, `netretry-status`, `github-switch-status` |
| Config | `~/.config/netretry/` | `config.env` and `services.toml` (backward-compatible read fallback for `~/.config/net-retry/services.toml`) |
| State | `~/.local/state/netretry/` | `switch.lock`, `cooldown.json`, `failed_nodes.json`, `logs/`, `diagnostics/` |

## Lifecycle Commands

### Install

```bash
# Latest GitHub Release (downloads tarball + SHA256SUMS.txt and verifies SHA-256)
./install.sh install

# Specific release version
./install.sh install --version v0.1.0

# From a local release tarball (auto-verifies sibling SHA256SUMS.txt if present)
./install.sh install --from-archive dist/netretry-v0.1.0.tar.gz --checksums dist/SHA256SUMS.txt

# From a local source checkout (excludes .git, tests, caches, .env, config.env)
./install.sh install --from-local
```

If a non-owned file or symlink already exists at any target path in `~/.local/bin`, `install.sh` backs it up to `<name>.pre-netretry` once. If a `.pre-netretry` backup already exists while the target is not owned by this install dir, `install.sh` refuses to overwrite the backup and exits non-zero.

Every install/upgrade verifies SHA-256 (for releases/archives), rejects unsafe archive paths (path traversal, symlinks, hardlinks, device nodes), and runs smoke checks (`netretry catalog list`, `netretry-status`, `git --version`) in staging before atomically swapping `current`.

### Upgrade

```bash
./install.sh upgrade --version v0.2.0 --keep 5
```

- `--keep <N>` defaults to `5` and prunes older releases while **never** removing `current` or `previous`.
- Pass `--force` to reinstall the same version string.

### Rollback

```bash
# Switch current back to previous
./install.sh rollback

# Switch to a specific installed release
./install.sh rollback v0.1.0
```

### Status

```bash
./install.sh status
```

Shows install directory, `current` / `previous` versions, installed releases, all 7 command symlinks, config paths, and state directory path. Exits `0` with a friendly message when not installed.

### Uninstall

```bash
# Default: removes owned bin symlinks, restores .pre-netretry backups, removes runtime dir.
# Strictly preserves config and state directories.
./install.sh uninstall

# Optional full cleanup
./install.sh uninstall --purge-config --purge-state
```

## Cutting a Release

1. Update `version` in `pyproject.toml` (e.g. `0.2.0`).
2. Run `bash scripts/dev/checks.sh` locally and verify everything passes.
3. Commit and push to `main`.
4. Push a matching tag (e.g. `git tag v0.2.0 && git push origin v0.2.0`).
5. `.github/workflows/release.yml` automatically:
   - runs `bash scripts/dev/checks.sh`;
   - verifies the tag (without leading `v`) matches `pyproject.toml` `project.version`;
   - builds `dist/netretry-<tag>.tar.gz` (with `VERSION`) and `dist/SHA256SUMS.txt`;
   - smoke-tests `install.sh install --from-archive ... --checksums ...` → `netretry catalog list` → `install.sh status` → `install.sh uninstall` in an isolated sandbox;
   - publishes the GitHub Release with both assets (or uploads workflow artifacts on `workflow_dispatch` dry-runs).
