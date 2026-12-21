# netretry

Zero-dependency CLI network retry engine and Clash/Mihomo/Stash manual `Selector` proxy auto-switch tool for macOS and Linux.

- **Pure Python 3.10+ standard library**: No `requests`, no virtualenv, no third-party packages. Uses `urllib.request` / `http.client` with environment proxies disabled and 3xx redirects blocked.
- **Bash 3.2+ compatible**: Runs out of the box on default macOS `/bin/bash` and Linux Bash.
- **Zero-fork `git` fast path**: Local `git` commands (`status`, `commit`, `diff`, `log`, etc.) and nested calls (`NET_RETRY_ACTIVE=1` / `GITHUB_SWITCH_ACTIVE=1`) directly `exec` real `git` without sourcing `common.sh` or starting Python.
- **Explicit retry engine (`netretry run -- <cmd>`)**: Built-in Service Catalog (`github`, `npm`, `pnpm`, `uv`, `pip`, `docker`, `git-generic`) with wall-clock budgets, per-attempt process-group timeouts, `Retry-After` / `X-RateLimit-Reset` backoff, and user-extensible `services.toml`.
- **Safe proxy switching**: Only switches a live controller group whose type is `Selector`. Refuses `URLTest`, `Fallback`, `LoadBalance`, `Relay`, `GLOBAL`, `PROXY`, `DIRECT`, and `REJECT`. Does not modify TUN/mode/other groups or close existing connections.
- **Four-directory lifecycle**: Clean separation between runtime releases, command symlinks, user config, and state/logs with `install.sh` (`install / upgrade / rollback / status / uninstall`).

## Requirements

- macOS or Linux
- Bash 3.2+
- Python 3.10+ (standard library only)
- Optional: Clash / Mihomo / Stash (or any compatible loopback controller API) for `selector_switch` strategies

## Quick Install

Install the latest GitHub Release (verifies `SHA256SUMS.txt` automatically):

```bash
curl -fsSL https://raw.githubusercontent.com/comoysha/netretry/main/install.sh | bash -s -- install
```

Or install from a local checkout:

```bash
./install.sh install --from-local
```

Or from a downloaded release tarball:

```bash
./install.sh install --from-archive netretry-v0.1.0.tar.gz --checksums SHA256SUMS.txt
```

See [docs/release-and-install.md](docs/release-and-install.md) for upgrades, rollbacks, pruning, uninstalling, and release packaging.

## Command Entrypoints

`install.sh` links seven commands into `~/.local/bin` (override with `NETRETRY_BIN_DIR`):

| Command | Purpose |
| --- | --- |
| `netretry` | Explicit engine: `netretry run -- <cmd>`, `netretry catalog list [--json]`, `netretry status` |
| `git` / `gitr` | Transparent `git` wrapper (zero-fork fast path for local subcommands) |
| `gh` / `ghr` | Transparent `gh` wrapper |
| `netretry-status` | Summarize local TSV retry/switch logs without networking |
| `github-switch-status` | Compatibility symlink pointing to `netretry-status` |

`netretry` does **not** hijack `brew`, `npm`, `pnpm`, `uv`, `pip`, or `docker`. Invoke those explicitly:

```bash
netretry run -- npm install
netretry run -- pnpm install
netretry run -- uv sync
netretry run -- pip install <pkg>
netretry run -- docker pull alpine:latest
netretry run --budget 30 --attempts 4 --json-result - -- git fetch origin
netretry catalog list --json
netretry status
```

> Note: `netretry run` executes child commands in a dedicated session (`start_new_session=True`) so per-attempt timeouts can reliably clean up process groups; interactive commands that expect terminal Ctrl+C signal forwarding should be run directly.

## Four-Directory Layout

| Role | Default path | Override env vars | Upgrade / rollback | Default uninstall |
| --- | --- | --- | --- | --- |
| Runtime releases | `~/.local/share/netretry/` (`releases/<ver>`, `current`, `previous`) | `NETRETRY_INSTALL_DIR` / `XDG_DATA_HOME` | Atomic symlink swap | Removed |
| Command symlinks | `~/.local/bin/{netretry,git,gh,gitr,ghr,netretry-status,github-switch-status}` | `NETRETRY_BIN_DIR` / `GITHUB_SWITCH_BIN_DIR` | Updated to `current/bin/*` | Owned symlinks removed; `.pre-netretry` backups restored |
| User config | `~/.config/netretry/{config.env,services.toml}` | `NETRETRY_CONFIG_DIR` / `NETRETRY_CONFIG` / `NETRETRY_SERVICES_CONFIG` (fallback: `~/.config/net-retry/services.toml`) | **Preserved** | **Preserved** (`--purge-config` to delete) |
| State & logs | `~/.local/state/netretry/{switch.lock,cooldown.json,failed_nodes.json,logs/,diagnostics/}` | `NETRETRY_STATE_DIR` / `NETRETRY_LOG_DIR` / `GITHUB_SWITCH_STATE_DIR` / `GITHUB_SWITCH_LOG_DIR` | **Preserved** | **Preserved** (`--purge-state` to delete) |

## Configuration

Copy the bundled examples into `~/.config/netretry/` if you want to customize defaults:

- `config/config.env.example` → `~/.config/netretry/config.env`
- `config/services.example.toml` → `~/.config/netretry/services.toml`

Already-set environment variables always take precedence over `config.env`.

| Variable (preferred) | Legacy alias | Default | Notes |
| --- | --- | --- | --- |
| `NETRETRY_PROXY_API` | `STASH_API` | `http://127.0.0.1:9090` | Loopback only unless `*_ALLOW_REMOTE=1` |
| `NETRETRY_PROXY_SECRET` | `STASH_API_SECRET` | *(empty)* | Optional macOS Stash plist fallback when unset |
| `NETRETRY_PROXY_GROUP` | `STASH_PROXY_GROUP` | `GitHub` | Must be a manual `Selector` group |
| `NETRETRY_PROXY_ALLOW_REMOTE` | `STASH_API_ALLOW_REMOTE` | `0` | Keep unset / `0` for loopback safety |
| `NETRETRY_PYTHON` | `GITHUB_SWITCH_PYTHON` | `command -v python3` | Must be Python `>= 3.10` |
| `MAX_TRIES` | `GITR_MAX_TRIES` / `GHR_MAX_TRIES` | `5` | Clamped to `1..8` |
| `POST_SWITCH_DELAY` | — | `0.3` | Seconds, max `5` |
| `SWITCH_COOLDOWN_SEC` | — | `3` | Cross-command switch cooldown (`0..30`) |
| `NON_IDEMPOTENT_EXTRA_TRIES` | — | `1` | Pre-connect retry cap for writes (`0..1`) |
| `SWITCH_FAIL_TTL_SEC` | — | `120` | Failed node avoidance TTL |
| `SWITCH_PROBE_CANDIDATES` | — | `8` | Pre-switch delay probe batch size (`0..20`) |
| `SWITCH_PROBE_URL` | — | `https://api.github.com/zen` | Delay probe endpoint |
| `NETRETRY_BASE_DELAY` | — | `0.5` | Exponential backoff base delay (seconds) |

## Security & Privacy Guarantees

- Only switches groups reported by the controller as `Selector` in real time.
- Disables `http_proxy` / `https_proxy` / `all_proxy` and 3xx redirects for controller API calls.
- Never logs raw command arguments, URLs, secrets, or proxy node names in TSV logs or diagnostic JSON files.
- Never modifies shell profiles, `PATH`, aliases, TUN settings, or existing connections.
- Tracked files are scanned in CI by `scripts/dev/privacy_guard.py`.

## Companion Project

`netretry` is completely standalone: it works with any manual `Selector` policy group in an existing Clash, Mihomo, or Stash configuration, and runs in `backoff_only` mode when no local proxy controller is configured or reachable.

If you also want a proxy control plane, [`egress-pilot`](https://github.com/comoysha/egress-pilot) is a loosely coupled companion project that handles:

- Multi-upstream chained egress profile compilation with atomic profile delivery
- TUN-bypassing physical-interface subscription sync and hot updates
- Protocol-level health probes and read-only end-to-end diagnostics
- Deterministic manual `Selector` policy groups ready for `netretry` to switch

## Development & Testing

```bash
bash scripts/dev/checks.sh
```

This runs Bash syntax checks, all Python unit and integration test suites (using an isolated temporary copy and a local mock controller), full sandboxed `install.sh` lifecycle tests, wrapper integration tests (`tests/wrapper_cases.sh`), and the static privacy guard (`scripts/dev/privacy_guard.py`).

## License

[MIT](LICENSE)
