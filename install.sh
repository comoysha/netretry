#!/usr/bin/env bash
set -euo pipefail

# netretry lifecycle manager: install / upgrade / rollback / status / uninstall
# Compatible with macOS default Bash 3.2+ and Linux Bash.
# Zero third-party dependencies (requires Python 3.10+ standard library only).
#
# Four-directory layout (defaults):
#   Runtime:  ${NETRETRY_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/netretry}
#               releases/<ver>/  (pure runtime assets + VERSION)
#               current          -> releases/<ver>
#               previous         -> releases/<prev_ver>
#   Binaries: ${NETRETRY_BIN_DIR:-${GITHUB_SWITCH_BIN_DIR:-$HOME/.local/bin}}
#               {netretry,git,gh,gitr,ghr,netretry-status,github-switch-status}
#   Config:   ${NETRETRY_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/netretry}
#               {config.env,services.toml}  (strictly preserved on upgrade/rollback/default uninstall)
#   State:    ${NETRETRY_STATE_DIR:-${GITHUB_SWITCH_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/netretry}}
#               {switch.lock,cooldown.json,failed_nodes.json,logs/,diagnostics/}

DEFAULT_REPO="comoysha/netretry"
DEFAULT_KEEP=5
BIN_NAMES="netretry git gh gitr ghr netretry-status github-switch-status"

REPO="${NETRETRY_REPO:-$DEFAULT_REPO}"
INSTALL_DIR="${NETRETRY_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/netretry}"
BIN_DIR="${NETRETRY_BIN_DIR:-${GITHUB_SWITCH_BIN_DIR:-$HOME/.local/bin}}"
CONFIG_DIR="${NETRETRY_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/netretry}"
CONFIG_PATH="${NETRETRY_CONFIG:-$CONFIG_DIR/config.env}"
STATE_DIR="${NETRETRY_STATE_DIR:-${GITHUB_SWITCH_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/netretry}}"
LOG_DIR="${NETRETRY_LOG_DIR:-${GITHUB_SWITCH_LOG_DIR:-$STATE_DIR/logs}}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -L)"
STAGING_DIR=""
BACKUP_DIR=""
ACTIVE_TARGET_DIR=""
INSTALL_COMMITTED=0
PYTHON_BIN=""

cleanup() {
    if [[ -n "$STAGING_DIR" && -d "$STAGING_DIR" ]]; then
        rm -rf "$STAGING_DIR"
    fi
    if (( INSTALL_COMMITTED == 0 )); then
        if [[ -n "$ACTIVE_TARGET_DIR" && -d "$ACTIVE_TARGET_DIR" ]]; then
            rm -rf "$ACTIVE_TARGET_DIR"
        fi
        if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" && -n "$ACTIVE_TARGET_DIR" ]]; then
            mv "$BACKUP_DIR" "$ACTIVE_TARGET_DIR"
        fi
    else
        if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" ]]; then
            rm -rf "$BACKUP_DIR"
        fi
    fi
}
trap cleanup EXIT

log() {
    printf '%s\n' "$*"
}

err() {
    printf 'Error: %s\n' "$*" >&2
}

usage() {
    cat <<'USAGE'
Usage: install.sh <command> [options]

Commands:
  install    Install a release into ~/.local/share/netretry/releases/<ver>
  upgrade    Install a newer release and atomically switch current
  rollback   Switch current back to previous (or a specified installed version)
  status     Show active version, symlinks, installed releases, config and state paths
  uninstall  Remove owned bin symlinks (restoring .pre-netretry backups) and runtime dir

Options for install / upgrade:
  --version <ver|latest>   Target version tag (default: latest for GitHub Releases)
  --from-local [dir]       Install from a local source checkout (default: script dir)
  --from-archive <tar.gz>  Install from a local release tarball
  --checksums <file>       SHA256SUMS.txt file to verify --from-archive against
  --keep <N>               Number of recent releases to retain (default: 5)
  --force                  Reinstall even if the target version is already active or exists

Options for uninstall:
  --purge-config           Also remove user configuration directory (kept by default)
  --purge-state            Also remove runtime state/log directory (kept by default)

Environment overrides (generic names take priority over legacy names):
  NETRETRY_INSTALL_DIR          Runtime root (default: ${XDG_DATA_HOME:-~/.local/share}/netretry)
  NETRETRY_BIN_DIR              Command symlink dir (legacy: GITHUB_SWITCH_BIN_DIR; default: ~/.local/bin)
  NETRETRY_CONFIG_DIR           User config dir (default: ${XDG_CONFIG_HOME:-~/.config}/netretry)
  NETRETRY_CONFIG               Config env file (default: $NETRETRY_CONFIG_DIR/config.env)
  NETRETRY_STATE_DIR            State dir (legacy: GITHUB_SWITCH_STATE_DIR; default: ~/.local/state/netretry)
  NETRETRY_LOG_DIR              Log dir (legacy: GITHUB_SWITCH_LOG_DIR; default: $NETRETRY_STATE_DIR/logs)
  NETRETRY_PYTHON               Python 3.10+ interpreter (legacy: GITHUB_SWITCH_PYTHON)
  NETRETRY_REPO                 GitHub repository (default: comoysha/netretry)
USAGE
}

resolve_python() {
    local cand=""
    if [[ -n "${NETRETRY_PYTHON:-}" ]]; then
        cand="$NETRETRY_PYTHON"
    elif [[ -n "${GITHUB_SWITCH_PYTHON:-}" ]]; then
        cand="$GITHUB_SWITCH_PYTHON"
    else
        cand="$(command -v python3 2>/dev/null || true)"
    fi
    if [[ -z "$cand" || ! -x "$cand" ]]; then
        err "Python 3.10+ is required (set NETRETRY_PYTHON or install python3)."
        exit 1
    fi
    if ! "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
        err "Python 3.10+ is required, but '$cand' is too old."
        exit 1
    fi
    PYTHON_BIN="$cand"
}

resolve_python

abs_logical() {
    "$PYTHON_BIN" - "$1" <<'PY'
import os, sys
print(os.path.abspath(os.path.expanduser(sys.argv[1])))
PY
}

assert_safe_rm_dir() {
    local target="$1"
    local label="$2"
    if ! "$PYTHON_BIN" - "$target" <<'PY'
import os, sys
target = sys.argv[1]
if not target:
    sys.exit(1)
resolved = os.path.realpath(target)
home = os.path.realpath(os.path.expanduser("~"))
if resolved in ("/", home):
    sys.exit(1)
PY
    then
        err "Refusing to remove unsafe $label path: '$target'"
        exit 1
    fi
}

INSTALL_DIR="$(abs_logical "$INSTALL_DIR")"
BIN_DIR="$(abs_logical "$BIN_DIR")"
CONFIG_DIR="$(abs_logical "$CONFIG_DIR")"
CONFIG_PATH="$(abs_logical "$CONFIG_PATH")"
STATE_DIR="$(abs_logical "$STATE_DIR")"
LOG_DIR="$(abs_logical "$LOG_DIR")"

validate_version_name() {
    local v="$1"
    if [[ -z "$v" || "$v" == "." || "$v" == ".." ]]; then
        err "Invalid version name: '$v'"
        exit 1
    fi
    if [[ ! "$v" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]; then
        err "Invalid version name '$v' (allowed: letters, digits, '.', '_', '+', '-')"
        exit 1
    fi
}

validate_positive_int() {
    local val="$1"
    local name="$2"
    if [[ ! "$val" =~ ^[1-9][0-9]*$ ]]; then
        err "$name must be a positive integer, got '$val'"
        exit 1
    fi
}

atomic_symlink() {
    local target="$1"
    local link_path="$2"
    local link_dir tmp_link
    link_dir="$(dirname "$link_path")"
    mkdir -p "$link_dir"
    tmp_link="$(mktemp "$link_dir/.tmp-link.XXXXXXXX")"
    rm -f "$tmp_link"
    ln -s "$target" "$tmp_link"
    if [[ "$(uname -s)" == "Darwin" ]]; then
        if ! mv -h -f "$tmp_link" "$link_path"; then
            rm -f "$tmp_link"
            err "Failed to atomically replace symlink: $link_path"
            exit 1
        fi
    else
        if ! mv -Tf "$tmp_link" "$link_path"; then
            rm -f "$tmp_link"
            err "Failed to atomically replace symlink: $link_path"
            exit 1
        fi
    fi
}

current_version_name() {
    local cur_link="$INSTALL_DIR/current"
    if [[ -L "$cur_link" ]]; then
        local target
        target="$(readlink "$cur_link")"
        basename "$target"
    elif [[ -f "$cur_link/VERSION" ]]; then
        tr -d '[:space:]' < "$cur_link/VERSION"
    fi
}

previous_version_name() {
    local prev_link="$INSTALL_DIR/previous"
    if [[ -L "$prev_link" ]]; then
        local target
        target="$(readlink "$prev_link")"
        basename "$target"
    fi
}

read_pyproject_version() {
    local dir="$1"
    "$PYTHON_BIN" - "$dir/pyproject.toml" <<'PY'
import re, sys

path = sys.argv[1]
try:
    import tomllib  # type: ignore[import-not-found]
    with open(path, "rb") as f:
        data = tomllib.load(f)
    ver = data.get("project", {}).get("version", "")
except ModuleNotFoundError:
    in_project = False
    ver = ""
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            if line.startswith("[") and line.endswith("]"):
                in_project = (line == "[project]")
                continue
            if in_project:
                m = re.match(r'^version\s*=\s*["\']([^"\']+)["\']$', line)
                if m:
                    ver = m.group(1)
                    break

if not isinstance(ver, str) or not ver.strip():
    sys.exit("Could not read project.version from pyproject.toml")
print(ver.strip())
PY
}

fetch_latest_tag() {
    command -v curl >/dev/null || { err "curl is required to fetch releases"; exit 1; }
    local api_url="https://api.github.com/repos/${REPO}/releases/latest"
    local payload
    if ! payload="$(curl -fsSL "$api_url")"; then
        err "Failed to query latest release from $api_url"
        exit 1
    fi
    "$PYTHON_BIN" - "$payload" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
tag = data.get("tag_name")
if not isinstance(tag, str) or not tag.strip():
    sys.exit("Latest GitHub release response did not contain tag_name")
print(tag.strip())
PY
}

verify_sha256() {
    local archive_path="$1"
    local checksums_path="$2"
    if [[ ! -f "$checksums_path" ]]; then
        err "Checksums file not found: $checksums_path"
        exit 1
    fi
    "$PYTHON_BIN" - "$archive_path" "$checksums_path" <<'PY'
import hashlib, os, sys

archive_path, checksums_path = sys.argv[1], sys.argv[2]
archive_name = os.path.basename(archive_path)

expected = None
with open(checksums_path, "r", encoding="utf-8") as f:
    for raw_line in f:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].strip().lower(), parts[1].strip()
        if fname.startswith("*"):
            fname = fname[1:]
        fname = os.path.basename(fname)
        if fname == archive_name:
            expected = digest
            break

if expected is None:
    sys.exit(f"No SHA-256 entry for '{archive_name}' in {checksums_path}")

h = hashlib.sha256()
with open(archive_path, "rb") as f:
    for chunk in iter(lambda: f.read(65536), b""):
        h.update(chunk)
actual = h.hexdigest().lower()

if actual != expected:
    sys.exit(f"SHA-256 mismatch for {archive_name}: expected {expected}, got {actual}")

print(f"Verified SHA-256 for {archive_name}: {actual[:12]}...")
PY
}

extract_tarball_safely() {
    local archive_path="$1"
    local dest_dir="$2"
    "$PYTHON_BIN" - "$archive_path" "$dest_dir" <<'PY'
import os, sys, tarfile

archive_path, dest_dir = sys.argv[1], sys.argv[2]
os.makedirs(dest_dir, exist_ok=True)
dest_real = os.path.realpath(dest_dir)

with tarfile.open(archive_path, "r:*") as tf:
    members = []
    for m in tf.getmembers():
        norm = os.path.normpath(m.name)
        if norm in ("", "."):
            continue
        if norm.startswith("/") or ".." in norm.split(os.sep):
            sys.exit(f"Unsafe path in archive: {m.name}")
        # Skip macOS AppleDouble metadata entries emitted by bsdtar without COPYFILE_DISABLE=1.
        if os.path.basename(norm).startswith("._"):
            continue
        members.append((m, norm))

    top_levels = {norm.split(os.sep, 1)[0] for _, norm in members}

    strip_prefix = None
    if len(top_levels) == 1:
        only = next(iter(top_levels))
        nested = any(norm.startswith(only + os.sep) for _, norm in members)
        if nested:
            strip_prefix = only

    for m, norm in members:
        if strip_prefix is not None:
            if norm == strip_prefix:
                continue
            prefix = strip_prefix + os.sep
            if not norm.startswith(prefix):
                sys.exit(f"Unexpected entry outside top-level directory: {m.name}")
            rel = norm[len(prefix):]
        else:
            rel = norm

        target = os.path.realpath(os.path.join(dest_real, rel))
        if target != dest_real and not target.startswith(dest_real + os.sep):
            sys.exit(f"Archive entry escapes destination: {m.name}")

        if m.issym() or m.islnk():
            sys.exit(f"Archive contains disallowed link entry: {m.name}")
        if m.isdev():
            sys.exit(f"Archive contains disallowed device entry: {m.name}")

        out_path = os.path.join(dest_real, rel)
        if m.isdir():
            os.makedirs(out_path, exist_ok=True)
        elif m.isfile():
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            src = tf.extractfile(m)
            if src is None:
                continue
            with src, open(out_path, "wb") as dst:
                dst.write(src.read())
            mode = 0o755 if (m.mode & 0o111) else 0o644
            os.chmod(out_path, mode)
PY
}

copy_local_assets() {
    local src_dir="$1"
    local dest_dir="$2"
    "$PYTHON_BIN" - "$src_dir" "$dest_dir" <<'PY'
import os, shutil, sys

src_dir, dest_dir = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2])
include_items = [
    "bin",
    "lib",
    "config",
    "docs",
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "install.sh",
]
exclude_dirs = {".git", "tests", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv"}
exclude_files = {".DS_Store", ".env", "config.env"}

def should_ignore(directory, names):
    ignored = []
    for name in names:
        if name in exclude_dirs or name in exclude_files or name.endswith(".pyc"):
            ignored.append(name)
    return ignored

os.makedirs(dest_dir, exist_ok=True)
for item in include_items:
    src = os.path.join(src_dir, item)
    dst = os.path.join(dest_dir, item)
    if not os.path.exists(src):
        continue
    if os.path.isdir(src):
        shutil.copytree(src, dst, ignore=should_ignore, symlinks=False)
    else:
        shutil.copy2(src, dst)
PY
}

validate_staged_assets() {
    local dir="$1"
    local required=(
        "pyproject.toml"
        "bin/netretry"
        "bin/git"
        "bin/gh"
        "bin/gitr"
        "bin/ghr"
        "bin/netretry-status"
        "lib/common.sh"
        "lib/engine.py"
        "lib/switch_github.py"
        "lib/policy.py"
        "lib/diagnostics.py"
        "lib/catalog/registry.py"
    )
    local rel
    for rel in "${required[@]}"; do
        if [[ ! -e "$dir/$rel" ]]; then
            err "Release payload is missing required path: $rel"
            exit 1
        fi
    done
}

ensure_executable_bits() {
    local dir="$1"
    local name
    [[ -f "$dir/install.sh" ]] && chmod 0755 "$dir/install.sh"
    for name in netretry git gh gitr ghr netretry-status github-switch-status; do
        if [[ -f "$dir/bin/$name" ]]; then
            chmod 0755 "$dir/bin/$name"
        fi
    done
}

prune_releases() {
    local keep="$1"
    local releases_dir="$INSTALL_DIR/releases"
    local cur_name prev_name
    cur_name="$(current_version_name || true)"
    prev_name="$(previous_version_name || true)"

    "$PYTHON_BIN" - "$releases_dir" "$keep" "$cur_name" "$prev_name" <<'PY'
import os, shutil, sys

releases_dir, keep_str, cur_name, prev_name = sys.argv[1:]
keep = int(keep_str)
protected = {n for n in (cur_name, prev_name) if n}

entries = []
for name in os.listdir(releases_dir):
    if name.startswith("."):
        continue
    full = os.path.join(releases_dir, name)
    if not os.path.isdir(full) or os.path.islink(full):
        continue
    st = os.stat(full)
    entries.append((st.st_mtime_ns, name, full))

entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
kept = 0
for _, name, full in entries:
    if name in protected:
        kept += 1
        continue
    if kept < keep:
        kept += 1
        continue
    shutil.rmtree(full)
    print(f"Pruned old release: {name}")
PY
}

is_owned_symlink() {
    local path="$1"
    [[ -L "$path" ]] || return 1
    local target
    target="$(readlink "$path")"
    case "$target" in
        "$INSTALL_DIR"/*) return 0 ;;
    esac
    return 1
}

link_target_for_cmd() {
    local name="$1"
    if [[ "$name" == "github-switch-status" ]]; then
        printf '%s\n' "$INSTALL_DIR/current/bin/netretry-status"
    else
        printf '%s\n' "$INSTALL_DIR/current/bin/$name"
    fi
}

check_bin_backups_before_install() {
    local name bin_path backup_path
    mkdir -p "$BIN_DIR"
    for name in $BIN_NAMES; do
        bin_path="$BIN_DIR/$name"
        backup_path="$BIN_DIR/${name}.pre-netretry"
        if [[ -e "$bin_path" || -L "$bin_path" ]]; then
            if is_owned_symlink "$bin_path"; then
                continue
            fi
            if [[ -e "$backup_path" || -L "$backup_path" ]]; then
                err "Refusing to overwrite existing backup '$backup_path' while '$bin_path' is not owned by $INSTALL_DIR."
                exit 1
            fi
        fi
    done
}

install_bin_symlinks() {
    local name bin_path backup_path target
    mkdir -p "$BIN_DIR"
    for name in $BIN_NAMES; do
        bin_path="$BIN_DIR/$name"
        backup_path="$BIN_DIR/${name}.pre-netretry"
        target="$(link_target_for_cmd "$name")"
        if [[ -e "$bin_path" || -L "$bin_path" ]]; then
            if ! is_owned_symlink "$bin_path"; then
                mv "$bin_path" "$backup_path"
                log "Backed up existing $bin_path -> $backup_path"
            fi
        fi
        atomic_symlink "$target" "$bin_path"
    done
}

run_smoke_checks() {
    local target_dir="$1"
    log "Running smoke checks..."
    NETRETRY_PYTHON="$PYTHON_BIN" NETRETRY_STATE_DIR="$STATE_DIR" NETRETRY_LOG_DIR="$LOG_DIR" \
        "$target_dir/bin/netretry" catalog list >/dev/null
    NETRETRY_STATE_DIR="$STATE_DIR" NETRETRY_LOG_DIR="$LOG_DIR" \
        "$PYTHON_BIN" "$target_dir/bin/netretry-status" >/dev/null
    "$target_dir/bin/git" --version >/dev/null
}

cmd_install_or_upgrade() {
    local mode="$1"
    shift

    local source_mode="release"
    local local_dir=""
    local archive_path=""
    local checksums_path=""
    local version=""
    local keep="$DEFAULT_KEEP"
    local force=0

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --version)
                [[ $# -ge 2 ]] || { err "--version requires a value"; exit 1; }
                version="$2"
                shift 2
                ;;
            --version=*)
                version="${1#--version=}"
                shift
                ;;
            --from-local)
                source_mode="local"
                if [[ $# -ge 2 && "$2" != -* ]]; then
                    local_dir="$2"
                    shift 2
                else
                    local_dir="$SCRIPT_DIR"
                    shift
                fi
                ;;
            --from-local=*)
                source_mode="local"
                local_dir="${1#--from-local=}"
                shift
                ;;
            --from-archive)
                [[ $# -ge 2 ]] || { err "--from-archive requires a path"; exit 1; }
                source_mode="archive"
                archive_path="$2"
                shift 2
                ;;
            --from-archive=*)
                source_mode="archive"
                archive_path="${1#--from-archive=}"
                shift
                ;;
            --checksums)
                [[ $# -ge 2 ]] || { err "--checksums requires a path"; exit 1; }
                checksums_path="$2"
                shift 2
                ;;
            --checksums=*)
                checksums_path="${1#--checksums=}"
                shift
                ;;
            --keep)
                [[ $# -ge 2 ]] || { err "--keep requires a value"; exit 1; }
                keep="$2"
                shift 2
                ;;
            --keep=*)
                keep="${1#--keep=}"
                shift
                ;;
            --force)
                force=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                err "Unknown option for $mode: $1"
                exit 1
                ;;
        esac
    done

    validate_positive_int "$keep" "--keep"

    local releases_dir="$INSTALL_DIR/releases"
    local cur_ver
    cur_ver="$(current_version_name || true)"

    STAGING_DIR="$(mktemp -d "${TMPDIR:-/tmp}/netretry-stage.XXXXXXXX")"
    local payload_dir="$STAGING_DIR/payload"
    mkdir -p "$payload_dir"

    case "$source_mode" in
        release)
            if [[ -z "$version" || "$version" == "latest" ]]; then
                log "Resolving latest release from $REPO..."
                version="$(fetch_latest_tag)"
            fi
            validate_version_name "$version"

            if [[ "$mode" == "upgrade" && "$version" == "$cur_ver" && $force -eq 0 ]]; then
                log "Already at version $version."
                return 0
            fi

            local dl_dir="$STAGING_DIR/download"
            mkdir -p "$dl_dir"
            local asset_name="netretry-${version}.tar.gz"
            local base_url="https://github.com/${REPO}/releases/download/${version}"
            log "Downloading $asset_name and SHA256SUMS.txt..."
            curl -fsSL "$base_url/$asset_name" -o "$dl_dir/$asset_name"
            curl -fsSL "$base_url/SHA256SUMS.txt" -o "$dl_dir/SHA256SUMS.txt"
            verify_sha256 "$dl_dir/$asset_name" "$dl_dir/SHA256SUMS.txt"
            extract_tarball_safely "$dl_dir/$asset_name" "$payload_dir"
            ;;

        archive)
            archive_path="$(abs_logical "$archive_path")"
            if [[ ! -f "$archive_path" ]]; then
                err "Archive not found: $archive_path"
                exit 1
            fi
            if [[ -n "$checksums_path" ]]; then
                checksums_path="$(abs_logical "$checksums_path")"
                verify_sha256 "$archive_path" "$checksums_path"
            else
                local sibling_sums
                sibling_sums="$(dirname "$archive_path")/SHA256SUMS.txt"
                if [[ -f "$sibling_sums" ]]; then
                    verify_sha256 "$archive_path" "$sibling_sums"
                else
                    log "Note: no SHA256SUMS.txt found next to archive; skipping checksum verification."
                fi
            fi

            extract_tarball_safely "$archive_path" "$payload_dir"
            if [[ -z "$version" ]]; then
                if [[ -f "$payload_dir/VERSION" ]]; then
                    version="$(tr -d '[:space:]' < "$payload_dir/VERSION")"
                else
                    local base_name
                    base_name="$(basename "$archive_path")"
                    if [[ "$base_name" =~ ^netretry-(.+)\.tar\.gz$ ]]; then
                        version="${BASH_REMATCH[1]}"
                    elif [[ -f "$payload_dir/pyproject.toml" ]]; then
                        version="v$(read_pyproject_version "$payload_dir")"
                    fi
                fi
            fi
            validate_version_name "$version"

            if [[ "$mode" == "upgrade" && "$version" == "$cur_ver" && $force -eq 0 ]]; then
                log "Already at version $version."
                return 0
            fi
            ;;

        local)
            local_dir="$(abs_logical "$local_dir")"
            if [[ ! -d "$local_dir" ]]; then
                err "Local directory not found: $local_dir"
                exit 1
            fi
            if [[ ! -f "$local_dir/pyproject.toml" ]]; then
                err "No pyproject.toml found in local directory: $local_dir"
                exit 1
            fi
            if [[ -z "$version" ]]; then
                local proj_ver ts candidate idx
                proj_ver="$(read_pyproject_version "$local_dir")"
                ts="$(date -u +%Y%m%dT%H%M%SZ)"
                candidate="local-${proj_ver}-${ts}"
                idx=1
                while [[ -e "$releases_dir/$candidate" ]]; do
                    candidate="local-${proj_ver}-${ts}-${idx}"
                    idx=$((idx + 1))
                done
                version="$candidate"
            fi
            validate_version_name "$version"

            if [[ "$mode" == "upgrade" && "$version" == "$cur_ver" && $force -eq 0 ]]; then
                log "Already at version $version."
                return 0
            fi

            log "Copying runtime assets from $local_dir..."
            copy_local_assets "$local_dir" "$payload_dir"
            ;;
    esac

    validate_staged_assets "$payload_dir"
    ensure_executable_bits "$payload_dir"
    printf '%s\n' "$version" > "$payload_dir/VERSION"

    # Run smoke checks BEFORE committing or switching current.
    run_smoke_checks "$payload_dir"
    check_bin_backups_before_install

    mkdir -p "$releases_dir"
    local target_dir="$releases_dir/$version"
    if [[ -e "$target_dir" ]]; then
        if (( force == 0 )); then
            err "Release '$version' already exists at $target_dir (use --force to replace)."
            exit 1
        fi
        BACKUP_DIR="$releases_dir/.backup-${version}-$$"
        mv "$target_dir" "$BACKUP_DIR"
    fi

    ACTIVE_TARGET_DIR="$target_dir"
    mv "$payload_dir" "$target_dir"
    rm -rf "$STAGING_DIR"
    STAGING_DIR=""

    local prev_target=""
    if [[ -L "$INSTALL_DIR/current" ]]; then
        prev_target="$(readlink "$INSTALL_DIR/current")"
    fi

    atomic_symlink "releases/$version" "$INSTALL_DIR/current"
    INSTALL_COMMITTED=1

    if [[ -n "$prev_target" && "$prev_target" != "releases/$version" ]]; then
        atomic_symlink "$prev_target" "$INSTALL_DIR/previous"
    fi

    install_bin_symlinks

    if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" ]]; then
        rm -rf "$BACKUP_DIR"
        BACKUP_DIR=""
    fi

    prune_releases "$keep"

    log "Installed netretry $version -> $INSTALL_DIR/current"
    log "Commands: $BIN_DIR/{netretry,git,gh,gitr,ghr,netretry-status,github-switch-status}"
    log "Config dir (preserved): $CONFIG_DIR (examples in $INSTALL_DIR/current/config/)"
    log "State dir (preserved):  $STATE_DIR"
    log "Note: shell profiles, PATH, and global proxy settings were not modified."
}

cmd_rollback() {
    local target_version="${1:-}"
    if [[ $# -gt 1 ]]; then
        err "rollback accepts at most one version argument"
        exit 1
    fi

    local cur_ver
    cur_ver="$(current_version_name || true)"
    if [[ -z "$target_version" ]]; then
        target_version="$(previous_version_name || true)"
        if [[ -z "$target_version" ]]; then
            err "No previous release recorded. Specify a version: install.sh rollback <version>"
            exit 1
        fi
    fi

    validate_version_name "$target_version"
    local target_dir="$INSTALL_DIR/releases/$target_version"
    if [[ ! -d "$target_dir" ]]; then
        err "Target release not found: $target_dir"
        exit 1
    fi
    if [[ ! -x "$target_dir/bin/netretry" ]]; then
        err "Target release is missing executable bin/netretry: $target_dir"
        exit 1
    fi

    if [[ "$target_version" == "$cur_ver" ]]; then
        log "Already at version $target_version."
        return 0
    fi

    check_bin_backups_before_install

    local prev_target=""
    if [[ -L "$INSTALL_DIR/current" ]]; then
        prev_target="$(readlink "$INSTALL_DIR/current")"
    fi

    atomic_symlink "releases/$target_version" "$INSTALL_DIR/current"
    if [[ -n "$prev_target" && "$prev_target" != "releases/$target_version" ]]; then
        atomic_symlink "$prev_target" "$INSTALL_DIR/previous"
    fi

    install_bin_symlinks

    log "Rolled back netretry to $target_version"
    if [[ -n "$cur_ver" ]]; then
        log "Previous recorded as: $cur_ver"
    fi
}

cmd_status() {
    local cur_link="$INSTALL_DIR/current"
    local prev_link="$INSTALL_DIR/previous"
    local releases_dir="$INSTALL_DIR/releases"

    log "Install dir: $INSTALL_DIR"
    if [[ -L "$cur_link" ]]; then
        local cur_target cur_ver
        cur_target="$(readlink "$cur_link")"
        cur_ver="$(basename "$cur_target")"
        log "Current version: $cur_ver ($cur_link -> $cur_target)"
    elif [[ -d "$INSTALL_DIR" ]]; then
        log "Current version: (current symlink missing)"
    else
        log "Current version: not installed"
    fi

    if [[ -L "$prev_link" ]]; then
        local prev_target prev_ver
        prev_target="$(readlink "$prev_link")"
        prev_ver="$(basename "$prev_target")"
        log "Previous version: $prev_ver ($prev_link -> $prev_target)"
    else
        log "Previous version: (none)"
    fi

    if [[ -d "$releases_dir" ]]; then
        log "Installed releases:"
        local found=0
        local entry name
        for entry in "$releases_dir"/*; do
            [[ -d "$entry" ]] || continue
            name="$(basename "$entry")"
            [[ "$name" == .* ]] && continue
            log "  - $name"
            found=1
        done
        if (( found == 0 )); then
            log "  (none)"
        fi
    else
        log "Installed releases: (none)"
    fi

    local cmd_name bin_path
    for cmd_name in $BIN_NAMES; do
        bin_path="$BIN_DIR/$cmd_name"
        if [[ -L "$bin_path" ]]; then
            log "Bin $cmd_name: $bin_path -> $(readlink "$bin_path")"
        elif [[ -e "$bin_path" ]]; then
            log "Bin $cmd_name: $bin_path (not a symlink)"
        else
            log "Bin $cmd_name: (not present)"
        fi
    done

    if [[ -d "$CONFIG_DIR" ]]; then
        log "Config dir: $CONFIG_DIR (exists)"
    else
        log "Config dir: $CONFIG_DIR (not created yet)"
    fi
    if [[ -f "$CONFIG_PATH" ]]; then
        log "Config file: $CONFIG_PATH (exists)"
    else
        log "Config file: $CONFIG_PATH (not found; using defaults)"
    fi

    if [[ -d "$STATE_DIR" ]]; then
        log "State dir: $STATE_DIR (exists)"
    else
        log "State dir: $STATE_DIR (not created yet)"
    fi
}

cmd_uninstall() {
    local purge_config=0
    local purge_state=0

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --purge-config)
                purge_config=1
                shift
                ;;
            --purge-state)
                purge_state=1
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                err "Unknown option for uninstall: $1"
                exit 1
                ;;
        esac
    done

    local cmd_name bin_path backup_path link_target
    for cmd_name in $BIN_NAMES; do
        bin_path="$BIN_DIR/$cmd_name"
        backup_path="$BIN_DIR/${cmd_name}.pre-netretry"
        if [[ -L "$bin_path" ]]; then
            link_target="$(readlink "$bin_path")"
            case "$link_target" in
                "$INSTALL_DIR"/*)
                    rm -f "$bin_path"
                    log "Removed symlink: $bin_path"
                    if [[ -e "$backup_path" || -L "$backup_path" ]]; then
                        mv "$backup_path" "$bin_path"
                        log "Restored backup: $backup_path -> $bin_path"
                    fi
                    ;;
                *)
                    log "Keeping symlink $bin_path (points to '$link_target', not $INSTALL_DIR)."
                    ;;
            esac
        fi
    done

    if [[ -d "$INSTALL_DIR" ]]; then
        assert_safe_rm_dir "$INSTALL_DIR" "install directory"
        rm -rf "$INSTALL_DIR"
        log "Removed install directory: $INSTALL_DIR"
    else
        log "Install directory already absent: $INSTALL_DIR"
    fi

    if (( purge_config == 1 )); then
        if [[ -e "$CONFIG_PATH" ]]; then
            rm -f "$CONFIG_PATH"
            log "Purged config file: $CONFIG_PATH"
        fi
        if [[ -d "$CONFIG_DIR" ]]; then
            assert_safe_rm_dir "$CONFIG_DIR" "config directory"
            rm -rf "$CONFIG_DIR"
            log "Purged config directory: $CONFIG_DIR"
        fi
    else
        log "Preserved config dir: $CONFIG_DIR"
    fi

    if (( purge_state == 1 )); then
        if [[ -d "$STATE_DIR" ]]; then
            assert_safe_rm_dir "$STATE_DIR" "state directory"
            rm -rf "$STATE_DIR"
            log "Purged state directory: $STATE_DIR"
        fi
    else
        log "Preserved state dir: $STATE_DIR"
    fi
}

if [[ $# -eq 0 ]]; then
    usage
    exit 1
fi

command="$1"
shift

case "$command" in
    install)
        cmd_install_or_upgrade install "$@"
        ;;
    upgrade)
        cmd_install_or_upgrade upgrade "$@"
        ;;
    rollback)
        cmd_rollback "$@"
        ;;
    status)
        cmd_status "$@"
        ;;
    uninstall)
        cmd_uninstall "$@"
        ;;
    -h|--help|help)
        usage
        ;;
    *)
        err "Unknown command: $command"
        usage >&2
        exit 1
        ;;
esac
