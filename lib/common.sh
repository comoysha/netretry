#!/usr/bin/env bash
# shared by git / gh / gitr / ghr / netretry
# Only switches a designated manual Selector proxy group on network failures.
# Compatible with macOS default Bash 3.2+ and Linux Bash.
# shellcheck shell=bash

_resolve_root() {
  local src="${BASH_SOURCE[0]}"
  local dir
  while [[ -L "$src" ]]; do
    dir="$(cd -P "$(dirname "$src")" && pwd)"
    src="$(readlink "$src")"
    [[ "$src" != /* ]] && src="$dir/$src"
  done
  cd -P "$(dirname "$src")/.." && pwd
}
_ROOT="$(_resolve_root)"

_trim_ws() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

_load_env() {
  local cfg_dir="${NETRETRY_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/netretry}"
  local f="${NETRETRY_CONFIG:-$cfg_dir/config.env}"
  [[ -f "$f" ]] || return 0
  local line key val
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    [[ "$line" =~ ^[[:space:]]*$ ]] && continue
    [[ "$line" == *=* ]] || continue
    key="${line%%=*}"
    val="${line#*=}"
    key="$(_trim_ws "$key")"
    case "$key" in
      NETRETRY_PROXY_API|NETRETRY_PROXY_SECRET|NETRETRY_PROXY_GROUP|NETRETRY_PROXY_ALLOW_REMOTE|NETRETRY_PYTHON|NETRETRY_CONFIG_DIR|NETRETRY_CONFIG|NETRETRY_SERVICES_CONFIG|NETRETRY_STATE_DIR|NETRETRY_LOG_DIR|NETRETRY_BASE_DELAY|STASH_API_SECRET|STASH_API|STASH_PROXY_GROUP|STASH_API_ALLOW_REMOTE|MAX_TRIES|POST_SWITCH_DELAY|GITR_MAX_TRIES|GHR_MAX_TRIES|GITR_BASE_DELAY|GHR_BASE_DELAY|SWITCH_COOLDOWN_SEC|NON_IDEMPOTENT_EXTRA_TRIES|SWITCH_FAIL_TTL_SEC|SWITCH_PROBE_CANDIDATES|SWITCH_PROBE_URL|GITHUB_SWITCH_LOG_DIR|GITHUB_SWITCH_STATE_DIR|GITHUB_SWITCH_PYTHON|GITHUB_SWITCH_DIAGNOSTICS_MAX_DAYS|GITHUB_SWITCH_DIAGNOSTICS_MAX_FILES|GITHUB_SWITCH_TSV_KEEP_MONTHS|GITHUB_SWITCH_DIAGNOSTICS_PRUNE_INTERVAL_SEC)
        # Preserve externally injected environment variables (never overwrite if already set).
        if [[ -z "${!key+x}" ]]; then
          printf -v "$key" '%s' "$val"
          # Keep proxy secrets shell-local so child git/gh commands never inherit them from config.env.
          case "$key" in
            NETRETRY_PROXY_SECRET|STASH_API_SECRET) ;;
            *) export "$key" ;;
          esac
        fi
        ;;
    esac
  done < "$f"
}

_load_env

_python_is_supported() {
  local cand="$1"
  [[ -n "$cand" && -x "$cand" ]] || return 1
  "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

_resolve_python() {
  local cand
  if [[ -n "${NETRETRY_PYTHON:-}" ]]; then
    if _python_is_supported "$NETRETRY_PYTHON"; then
      return 0
    fi
    NETRETRY_PYTHON=""
    return 1
  fi
  if [[ -n "${GITHUB_SWITCH_PYTHON:-}" ]]; then
    if _python_is_supported "$GITHUB_SWITCH_PYTHON"; then
      NETRETRY_PYTHON="$GITHUB_SWITCH_PYTHON"
      return 0
    fi
    NETRETRY_PYTHON=""
    return 1
  fi
  cand="$(command -v python3 2>/dev/null || true)"
  if [[ -n "$cand" ]] && _python_is_supported "$cand"; then
    NETRETRY_PYTHON="$cand"
    return 0
  fi
  NETRETRY_PYTHON=""
  return 1
}

_resolve_python || true

# Canonicalize generic names (priority) with legacy fallbacks.
NETRETRY_CONFIG_DIR="${NETRETRY_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/netretry}"
NETRETRY_CONFIG="${NETRETRY_CONFIG:-$NETRETRY_CONFIG_DIR/config.env}"
NETRETRY_STATE_DIR="${NETRETRY_STATE_DIR:-${GITHUB_SWITCH_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/netretry}}"
NETRETRY_PROXY_API="${NETRETRY_PROXY_API:-${STASH_API:-http://127.0.0.1:9090}}"
NETRETRY_PROXY_SECRET="${NETRETRY_PROXY_SECRET:-${STASH_API_SECRET:-}}"
NETRETRY_PROXY_GROUP="${NETRETRY_PROXY_GROUP:-${STASH_PROXY_GROUP:-GitHub}}"
NETRETRY_PROXY_ALLOW_REMOTE="${NETRETRY_PROXY_ALLOW_REMOTE:-${STASH_API_ALLOW_REMOTE:-}}"

# Do not log arguments, output, URLs, or secrets. Logging failures must never break caller.
activity_log() {
  local event="$1" label="$2" attempt="$3" code="$4"
  local dir="${NETRETRY_LOG_DIR:-${GITHUB_SWITCH_LOG_DIR:-$NETRETRY_STATE_DIR/logs}}"
  (
    umask 077
    mkdir -p "$dir" || exit 0
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "$(TZ=Asia/Shanghai date '+%Y-%m-%dT%H:%M:%S+08:00')" \
      "$event" "$label" "$attempt" "$code" "$$" "${GITHUB_SWITCH_DIAGNOSTIC_ID:-external}" >> "$dir/$(TZ=Asia/Shanghai date '+%Y-%m').tsv"
  ) 2>/dev/null || true
}

# Write result into variable named by $1 (printf -v) without subshell fork.
_clamp_int() {
  local __out="$1" val="$2" def="$3" lo="$4" hi="$5" number
  case "$val" in
    ""|*[!0-9]*) printf -v "$__out" '%s' "$def"; return ;;
  esac
  number=$((10#$val))
  if [[ "$number" -lt "$lo" ]]; then
    printf -v "$__out" '%s' "$lo"
  elif [[ "$number" -gt "$hi" ]]; then
    printf -v "$__out" '%s' "$hi"
  else
    printf -v "$__out" '%s' "$number"
  fi
}

_clamp_delay() {
  local __out="$1" val="$2" whole
  case "$val" in
    [0-9]|[0-9][0-9])
      whole="$val"
      ;;
    [0-9].[0-9]|[0-9].[0-9][0-9]|[0-9].[0-9][0-9][0-9])
      whole="${val%%.*}"
      ;;
    [0-9][0-9].[0-9]|[0-9][0-9].[0-9][0-9])
      whole="${val%%.*}"
      ;;
    *)
      printf -v "$__out" '%s' '0.3'
      return
      ;;
  esac
  if [[ "$whole" -gt 5 ]]; then
    printf -v "$__out" '%s' '5'
  else
    printf -v "$__out" '%s' "$val"
  fi
}

MAX_TRIES="${MAX_TRIES:-${GITR_MAX_TRIES:-${GHR_MAX_TRIES:-5}}}"
_clamp_int MAX_TRIES "$MAX_TRIES" 5 1 8
POST_SWITCH_DELAY="${POST_SWITCH_DELAY:-0.3}"
_clamp_delay POST_SWITCH_DELAY "$POST_SWITCH_DELAY"
NON_IDEMPOTENT_EXTRA_TRIES="${NON_IDEMPOTENT_EXTRA_TRIES:-1}"
_clamp_int NON_IDEMPOTENT_EXTRA_TRIES "$NON_IDEMPOTENT_EXTRA_TRIES" 1 0 1
SWITCH_COOLDOWN_SEC="${SWITCH_COOLDOWN_SEC:-3}"
_clamp_int SWITCH_COOLDOWN_SEC "$SWITCH_COOLDOWN_SEC" 3 0 30

_ERRLOG=""
trap '[[ -n "${_ERRLOG:-}" ]] && rm -f "$_ERRLOG"' EXIT

_realpath() {
  local src="$1" dir i=0
  [[ -e "$src" || -L "$src" ]] || return 1
  while [[ -L "$src" ]]; do
    i=$((i + 1))
    [[ "$i" -gt 20 ]] && return 1
    dir="$(cd -P "$(dirname "$src")" 2>/dev/null && pwd)" || return 1
    src="$(readlink "$src")" || return 1
    [[ "$src" != /* ]] && src="$dir/$src"
  done
  dir="$(cd -P "$(dirname "$src")" 2>/dev/null && pwd)" || return 1
  printf '%s\n' "$dir/$(basename "$src")"
}

_has_wrapper_marker() {
  local f="$1" chunk
  [[ -f "$f" ]] || return 1
  chunk="$(dd if="$f" bs=512 count=1 2>/dev/null || true)"
  case "$chunk" in
    *netretry-wrapper*|*github-auto-switch-wrapper*) return 0 ;;
  esac
  return 1
}

_init_our_paths() {
  [[ -n "${_OUR_PATHS:-}" ]] && return 0
  _OUR_PATHS="|"
  local name path
  for name in git gh gitr ghr; do
    [[ -e "$_ROOT/bin/$name" || -L "$_ROOT/bin/$name" ]] || continue
    path="$(_realpath "$_ROOT/bin/$name" || true)"
    [[ -n "$path" ]] && _OUR_PATHS="${_OUR_PATHS}${path}|"
  done
}

_is_our_path() {
  _init_our_paths
  case "$_OUR_PATHS" in
    *"|$1|"*) return 0 ;;
  esac
  return 1
}

# The proxy can dispatch back to us even for nested calls. Check both the
# PATH entry and the resolved target, leaving ordinary tool-manager shims alone.
_is_proxy_dir() {
  local dir="$1"
  while [[ "$dir" == */ || "$dir" == */. ]]; do dir="${dir%/*}"; done
  [[ "${dir##*/}" == .multica-shims ]]
}

# Find the real git/gh binary in PATH and common install dirs, skipping wrappers.
real_bin() {
  local name="$1"
  local extra="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
  if [[ -n "${NETRETRY_EXTRA_PATH+x}" ]]; then
    extra="$NETRETRY_EXTRA_PATH"
  elif [[ -n "${GITHUB_SWITCH_EXTRA_PATH+x}" ]]; then
    extra="$GITHUB_SWITCH_EXTRA_PATH"
  fi
  local combined="${PATH:-}"
  if [[ -n "$extra" ]]; then
    combined="${combined:+$combined:}$extra"
  fi
  local entry cand resolved
  local IFS=:
  for entry in $combined; do
    [[ -z "$entry" ]] && continue
    cand="$entry/$name"
    [[ -x "$cand" && ! -d "$cand" ]] || continue
    _is_proxy_dir "$entry" && continue
    if _has_wrapper_marker "$cand"; then
      continue
    fi
    resolved="$(_realpath "$cand" || true)"
    [[ -z "$resolved" ]] && continue
    _is_proxy_dir "${resolved%/*}" && continue
    if _is_our_path "$resolved" || _has_wrapper_marker "$resolved"; then
      continue
    fi
    printf '%s\n' "$resolved"
    return 0
  done
  return 1
}

# Local git subcommands bypass Python completely.
_git_fast_local() {
  local n=$#
  [[ "$n" -eq 0 ]] && return 0
  local args=("$@")
  local i=0 a
  while [[ "$i" -lt "$n" ]]; do
    a="${args[$i]}"
    case "$a" in
      -C|-c|--git-dir|--work-tree|--namespace|--super-prefix|--config-env|--exec-path)
        if [[ $((i + 1)) -ge "$n" ]]; then
          return 0
        fi
        i=$((i + 2))
        continue
        ;;
      --)
        i=$((i + 1))
        break
        ;;
      --*=*|-c*|-C*)
        i=$((i + 1))
        continue
        ;;
      -*)
        i=$((i + 1))
        continue
        ;;
      *)
        break
        ;;
    esac
  done
  [[ "$i" -ge "$n" ]] && return 0
  case "${args[$i]}" in
    add|am|apply|bisect|blame|branch|checkout|cherry|cherry-pick|clean|commit|config|describe|diff|difftool|gc|grep|init|log|merge|mergetool|mv|notes|rebase|reflog|reset|restore|rev-parse|rm|shortlog|show|stash|status|switch|tag|version|help|sparse-checkout|worktree|revert|format-patch|rev-list|cat-file|hash-object|fsck|count-objects|update-index|update-ref|commit-tree|check-ignore|ls-files|ls-tree|show-ref|symbolic-ref|whatchanged)
      return 0
      ;;
  esac
  return 1
}

_field() {
  local text="$1" key="$2" line
  while IFS= read -r line; do
    case "$line" in
      "$key"=*) printf '%s\n' "${line#"$key"=}"; return 0 ;;
    esac
  done <<< "$text"
  return 1
}

switch_github_proxy() {
  local label="${1:-external}" attempt="${2:-0}" out rc kind
  local secret="${NETRETRY_PROXY_SECRET:-}"
  # Only read macOS Stash plist as an optional fallback when switching is actually needed.
  if [[ -z "$secret" && "$(uname -s)" == "Darwin" ]] && command -v plutil >/dev/null 2>&1; then
    secret="$(
      plutil -extract stash-device-secret raw \
        "$HOME/Library/Group Containers/B36787XSBG.ws.stash.app/Library/Preferences/B36787XSBG.ws.stash.app.plist" \
        2>/dev/null || true
    )"
  fi
  if [[ -z "$secret" ]]; then
    echo "⚠️  proxy: 无 API Secret（NETRETRY_PROXY_SECRET / STASH_API_SECRET）。可配置于 ${NETRETRY_CONFIG}。" >&2
    activity_log switch_failure "$label" "$attempt" 2
    return 1
  fi
  if [[ -z "$NETRETRY_PYTHON" || ! -x "$NETRETRY_PYTHON" ]]; then
    echo "⚠️  proxy: 找不到可用的 Python 3.10+ 解释器" >&2
    activity_log switch_failure "$label" "$attempt" 127
    return 1
  fi
  out=""
  rc=0
  out="$(
    NETRETRY_PROXY_API="$NETRETRY_PROXY_API" \
    NETRETRY_PROXY_SECRET="$secret" \
    NETRETRY_PROXY_GROUP="$NETRETRY_PROXY_GROUP" \
    NETRETRY_PROXY_ALLOW_REMOTE="${NETRETRY_PROXY_ALLOW_REMOTE:-}" \
    NETRETRY_STATE_DIR="$NETRETRY_STATE_DIR" \
    NETRETRY_LOG_DIR="${NETRETRY_LOG_DIR:-}" \
    NETRETRY_TOKEN="${NETRETRY_TOKEN:-${GITHUB_SWITCH_TOKEN:-}}" \
    STASH_API="$NETRETRY_PROXY_API" \
    STASH_API_SECRET="$secret" \
    STASH_PROXY_GROUP="$NETRETRY_PROXY_GROUP" \
    STASH_API_ALLOW_REMOTE="${NETRETRY_PROXY_ALLOW_REMOTE:-}" \
    SWITCH_COOLDOWN_SEC="$SWITCH_COOLDOWN_SEC" \
    SWITCH_FAIL_TTL_SEC="${SWITCH_FAIL_TTL_SEC:-}" \
    SWITCH_PROBE_CANDIDATES="${SWITCH_PROBE_CANDIDATES:-}" \
    SWITCH_PROBE_URL="${SWITCH_PROBE_URL:-}" \
    GITHUB_SWITCH_TOKEN="${NETRETRY_TOKEN:-${GITHUB_SWITCH_TOKEN:-}}" \
    GITHUB_SWITCH_STATE_DIR="$NETRETRY_STATE_DIR" \
    "$NETRETRY_PYTHON" "$_ROOT/lib/switch_github.py"
  )" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "⚠️  proxy: 切节点失败" >&2
    activity_log switch_failure "$label" "$attempt" "$rc"
    return 1
  fi
  kind="$(printf '%s\n' "$out" | head -n 1)"
  case "$kind" in
    switched) activity_log switch_success "$label" "$attempt" 0 ;;
    cooldown) activity_log switch_cooldown "$label" "$attempt" 0 ;;
    single) activity_log switch_single "$label" "$attempt" 0 ;;
    *)
      activity_log switch_failure "$label" "$attempt" 1
      return 1
      ;;
  esac
  return 0
}

run_github_wrapper() {
  local label="$1"
  shift
  local tool
  case "$label" in
    git|gitr) tool=git ;;
    gh|ghr) tool=gh ;;
    *)
      echo "$label: 未知入口" >&2
      exit 127
      ;;
  esac

  local real
  if ! real="$(real_bin "$tool")"; then
    echo "$label: 找不到真正的 $tool" >&2
    exit 127
  fi
  if _is_our_path "$real" || _has_wrapper_marker "$real"; then
    echo "$label: 检测到包装递归，已停止" >&2
    exit 126
  fi

  if [[ "${GITHUB_SWITCH_ACTIVE:-}" == "1" || "${NET_RETRY_ACTIVE:-}" == "1" ]]; then
    exec "$real" "$@"
  fi

  if [[ "$tool" == "git" ]] && _git_fast_local "$@"; then
    export GITHUB_SWITCH_ACTIVE=1 NET_RETRY_ACTIVE=1
    exec "$real" "$@"
  fi

  if [[ -z "$NETRETRY_PYTHON" || ! -x "$NETRETRY_PYTHON" ]]; then
    echo "$label: 没有可用的 Python 3.10+ 解释器，本次不切换节点。" >&2
    export GITHUB_SWITCH_ACTIVE=1 NET_RETRY_ACTIVE=1
    exec "$real" "$@"
  fi

  local decision action mode dest
  if ! decision="$("$NETRETRY_PYTHON" "$_ROOT/lib/decide.py" --tool "$tool" --real "$real" -- "$@")"; then
    echo "$label: 无法判断目标，本次不切换节点。" >&2
    export GITHUB_SWITCH_ACTIVE=1 NET_RETRY_ACTIVE=1
    exec "$real" "$@"
  fi
  action="$(_field "$decision" action || true)"
  mode="$(_field "$decision" mode || true)"
  dest="$(_field "$decision" dest || true)"
  case "$action:$mode" in
    retry:idempotent|retry:preconnect|retry:clone|retry:manual) ;;
    *)
      export GITHUB_SWITCH_ACTIVE=1 NET_RETRY_ACTIVE=1
      exec "$real" "$@"
      ;;
  esac

  export GITHUB_SWITCH_ACTIVE=1 NET_RETRY_ACTIVE=1
  if [[ -z "${NETRETRY_TOKEN:-${GITHUB_SWITCH_TOKEN:-}}" ]]; then
    local tok
    tok="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n' || true)"
    [[ -z "$tok" ]] && tok="$$-$RANDOM-$RANDOM"
    export NETRETRY_TOKEN="$tok" GITHUB_SWITCH_TOKEN="$tok"
  else
    export NETRETRY_TOKEN="${NETRETRY_TOKEN:-${GITHUB_SWITCH_TOKEN:-}}"
    export GITHUB_SWITCH_TOKEN="$NETRETRY_TOKEN"
  fi

  export GITHUB_SWITCH_DIAGNOSTIC_ID="$("$NETRETRY_PYTHON" -c 'import uuid; print(uuid.uuid4().hex)')"
  local attempt=1 code plan class replay do_switch outcome blocked extra_left
  extra_left="$NON_IDEMPOTENT_EXTRA_TRIES"
  while [[ "$attempt" -le 8 ]]; do
    _ERRLOG="$(mktemp "${TMPDIR:-/tmp}/netretry.XXXXXX")"
    code=0
    export GITHUB_SWITCH_ATTEMPT="$attempt" GITHUB_SWITCH_LABEL="$label"
    NETRETRY_STATE_DIR="$NETRETRY_STATE_DIR" \
    NETRETRY_LOG_DIR="${NETRETRY_LOG_DIR:-}" \
      "$NETRETRY_PYTHON" "$_ROOT/lib/run_cmd.py" --stderr-file "$_ERRLOG" -- "$real" "$@" || code=$?
    if [[ "$code" -eq 0 ]]; then
      activity_log success "$label" "$attempt" "$code"
      rm -f "$_ERRLOG"
      _ERRLOG=""
      [[ "$attempt" -gt 1 ]] && echo "✅ ${label}: 第 ${attempt} 次尝试成功" >&2
      return 0
    fi

    blocked=0
    if [[ "$mode" == "clone" && -n "$dest" && "$dest" != "-" && -e "$dest" ]]; then
      blocked=1
    fi
    if ! plan="$(
      "$NETRETRY_PYTHON" "$_ROOT/lib/next_action.py" \
        --mode "$mode" \
        --attempt "$attempt" \
        --max-tries "$MAX_TRIES" \
        --extra-left "$extra_left" \
        --clone-blocked "$blocked" \
        --stderr-file "$_ERRLOG"
    )"; then
      rm -f "$_ERRLOG"
      _ERRLOG=""
      activity_log non_network_failure "$label" "$attempt" "$code"
      echo "✋ ${label}: 无法判断失败原因（退出码 ${code}），没有换节点。" >&2
      return "$code"
    fi
    rm -f "$_ERRLOG"
    _ERRLOG=""
    class="$(_field "$plan" class || true)"
    replay="$(_field "$plan" replay || true)"
    do_switch="$(_field "$plan" switch || true)"
    outcome="$(_field "$plan" outcome || true)"

    if [[ "$outcome" == "non_network" ]]; then
      case "$class" in
        auth)
          activity_log auth_failure "$label" "$attempt" "$code"
          echo "✋ ${label}: 认证或权限失败（退出码 ${code}），没有换节点。" >&2
          ;;
        ratelimit)
          activity_log ratelimit "$label" "$attempt" "$code"
          echo "✋ ${label}: GitHub 限流（退出码 ${code}），没有换节点。" >&2
          ;;
        *)
          activity_log non_network_failure "$label" "$attempt" "$code"
          echo "✋ ${label}: 不是网络失败（退出码 ${code}），没有换节点。" >&2
          ;;
      esac
      return "$code"
    fi

    activity_log network_failure "$label" "$attempt" "$code"
    if [[ "$do_switch" == "1" ]]; then
      if ! switch_github_proxy "$label" "$attempt"; then
        activity_log switch_failed_stop "$label" "$attempt" "$code"
        echo "❌ ${label}: 换节点失败，停止重试，保留原命令退出码 ${code}。" >&2
        return "$code"
      fi
    fi
    if [[ "$replay" != "1" ]]; then
      if [[ "$outcome" == "no_replay" ]]; then
        activity_log replay_skipped "$label" "$attempt" "$code"
        if [[ "$mode" == "manual" ]]; then
          echo "✋ ${label}: 交互命令没有自动重跑。已尝试只切换 GitHub 节点，可以再执行一次。" >&2
        elif [[ "$class" == "network_preconnect" ]]; then
          echo "✋ ${label}: 这类命令不会自动重跑。已尝试只切换 GitHub 节点，可以再执行一次。" >&2
        else
          echo "✋ ${label}: 连接中断时命令可能已经送到 GitHub，所以没有自动重跑。已尝试只切换 GitHub 节点，可以再执行一次。" >&2
        fi
      else
        activity_log exhausted "$label" "$attempt" "$code"
        echo "❌ ${label}: 已尝试 ${attempt} 次仍失败，停止。" >&2
      fi
      return "$code"
    fi

    if [[ "$mode" == "preconnect" && "$extra_left" -gt 0 ]]; then
      extra_left=$((extra_left - 1))
    fi
    if [[ "$POST_SWITCH_DELAY" != "0" && "$POST_SWITCH_DELAY" != "0.0" ]]; then
      sleep "$POST_SWITCH_DELAY" || true
    fi
    attempt=$((attempt + 1))
  done

  activity_log exhausted "$label" "$attempt" "${code:-1}"
  echo "❌ ${label}: 超过安全次数，停止。" >&2
  return "${code:-1}"
}
