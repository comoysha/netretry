#!/usr/bin/env bash
# 用假的 git / gh / Stash 验证包装行为。不访问真实 GitHub，也不改本机代理。
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [[ -e "$ROOT/.env" ]]; then
  echo "检测到真实 .env；请运行 tests/run_tests.sh，在隔离副本中测试。" >&2
  exit 2
fi
REAL_PYTHON="$(command -v python3)"
PASS=0

run_with_timeout() {
  local secs="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@"
  elif command -v gtimeout >/dev/null 2>&1; then
    gtimeout "$secs" "$@"
  else
    "$REAL_PYTHON" - "$secs" "$@" <<'PY'
import subprocess, sys
secs = float(sys.argv[1])
cmd = sys.argv[2:]
try:
    rc = subprocess.run(cmd, timeout=secs, check=False).returncode
except subprocess.TimeoutExpired:
    rc = 124
raise SystemExit(rc)
PY
  fi
}

fail() {
  echo "FAIL: $*" >&2
  echo "---- stdout ----" >&2
  cat "$LAST_OUT" >&2 2>/dev/null || true
  echo "---- stderr ----" >&2
  cat "$LAST_ERR" >&2 2>/dev/null || true
  echo "---- git 调用 ----" >&2
  cat "$USER_LOG" >&2 2>/dev/null || true
  echo "---- gh 调用 ----" >&2
  cat "$GH_LOG" >&2 2>/dev/null || true
  exit 1
}

ok() {
  PASS=$((PASS + 1))
  echo "PASS: $*"
}

WORKDIR="$(mktemp -d)"
TEST_HOME="$(mktemp -d)"
FAKEBIN="$(mktemp -d)"
PYBIN="$(mktemp -d)"
USER_LOG="$WORKDIR/git-user.log"
GH_LOG="$WORKDIR/gh-user.log"
PYTHON_LOG="$WORKDIR/python.log"
FAKE_BEHAVIOR="$WORKDIR/git-behavior.sh"
GH_BEHAVIOR="$WORKDIR/gh-behavior.sh"
STASH_STATE="$WORKDIR/stash.json"
STASH_ERR="$WORKDIR/stash.err"
PORT_FILE="$WORKDIR/port"
LAST_OUT="$WORKDIR/stdout"
LAST_ERR="$WORKDIR/stderr"
LAST_CODE=0
LAST_LOG=""
SERVER_PID=""

cleanup() {
  if [[ -n "$SERVER_PID" ]]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$WORKDIR" "$TEST_HOME" "$FAKEBIN" "$PYBIN"
}
trap cleanup EXIT

cat > "$FAKEBIN/git" <<'EOF'
#!/usr/bin/env bash
if [[ " $* " == *" alias.config="* ]]; then
  joined=" $* "
  if [[ "$joined" == *" remote get-url "* ]]; then
    case "${!#}" in
      origin) printf '%s\n' "${FAKE_URL:-https://github.com/example/repo.git}" ;;
      upstream) printf '%s\n' "${FAKE_URL2:-}" ;;
      *) exit 2 ;;
    esac
    exit 0
  fi
  if [[ "$joined" == *" --get-regexp "* && "$joined" == *"^url"* ]]; then
    exit 0
  fi
  if [[ "$joined" == *" --get-regexp "* && "$joined" == *"^submodule"* ]]; then
    exit 0
  fi
  if [[ "$joined" == *" --get-regexp "* && "$joined" == *"remote"* ]]; then
    printf 'remote.origin.url %s\n' "${FAKE_URL:-https://github.com/example/repo.git}"
    if [[ -n "${FAKE_URL2:-}" ]]; then
      printf 'remote.upstream.url %s\n' "$FAKE_URL2"
    fi
    exit 0
  fi
  if [[ "$joined" == *" --abbrev-ref "* ]]; then
    printf 'main\n'
    exit 0
  fi
  if [[ "$joined" == *"branch.main.remote"* ]]; then
    printf 'origin\n'
    exit 0
  fi
  case "$joined" in
    *"branch.main.pushRemote"*|*"remote.pushDefault"*) exit 1 ;;
    *"remote.origin.pushurl"*) exit 1 ;;
    *"remote.origin.url"*) printf '%s\n' "${FAKE_URL:-https://github.com/example/repo.git}"; exit 0 ;;
    *"remote.upstream.url"*) printf '%s\n' "${FAKE_URL2:-}"; exit 0 ;;
  esac
  exit 0
fi
printf '%s\n' "$*" >> "${USER_LOG:?}"
# shellcheck disable=SC1090
source "${FAKE_BEHAVIOR:?}"
EOF

cat > "$FAKEBIN/gh" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${GH_LOG:?}"
# shellcheck disable=SC1090
source "${GH_BEHAVIOR:?}"
EOF
chmod +x "$FAKEBIN/git" "$FAKEBIN/gh"

cat > "$PYBIN/python3" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "${PYTHON_LOG}"
exec ${REAL_PYTHON} "\$@"
EOF
chmod +x "$PYBIN/python3"

printf 'exit 0\n' > "$FAKE_BEHAVIOR"
printf 'exit 0\n' > "$GH_BEHAVIOR"
: > "$USER_LOG"
: > "$GH_LOG"

"$REAL_PYTHON" "$ROOT/tests/mock_stash.py" --state "$STASH_STATE" --port-file "$PORT_FILE" 2>"$STASH_ERR" &
SERVER_PID=$!
i=0
while [[ "$i" -lt 100 ]]; do
  [[ -s "$PORT_FILE" ]] && break
  kill -0 "$SERVER_PID" 2>/dev/null || break
  sleep 0.1
  i=$((i + 1))
done
if [[ ! -s "$PORT_FILE" ]]; then
  echo "---- mock_stash stderr ----" >&2
  cat "$STASH_ERR" >&2 2>/dev/null || true
  fail "假 Stash 没有启动"
fi
PORT="$(cat "$PORT_FILE")"

puts() {
  "$REAL_PYTHON" -c 'import json,sys; print(sum(h["method"]=="PUT" for h in json.load(open(sys.argv[1]))["hits"]))' "$STASH_STATE"
}
configs() {
  "$REAL_PYTHON" -c 'import json,sys; hits=json.load(open(sys.argv[1]))["hits"]; print(sum(1 for h in hits if h["path"]=="/configs" or h["method"] in ("PATCH","DELETE")))' "$STASH_STATE"
}
lines() {
  wc -l < "$1" | tr -d ' '
}

run_wrap() {
  local logdir state
  logdir="$(mktemp -d)"
  state="$(mktemp -d)"
  LAST_LOG="$logdir"
  : > "$USER_LOG"
  : > "$GH_LOG"
  : > "$PYTHON_LOG"
  set +e
  env \
    HOME="$TEST_HOME" \
    PATH="$FAKEBIN:/usr/bin:/bin" \
    GITHUB_SWITCH_LOG_DIR="$logdir" \
    GITHUB_SWITCH_STATE_DIR="$state" \
    STASH_API="http://127.0.0.1:$PORT" \
    STASH_API_SECRET="test-secret" \
    STASH_PROXY_GROUP="${TEST_PROXY_GROUP:-GitHub}" \
    POST_SWITCH_DELAY="0" \
    SWITCH_COOLDOWN_SEC="0" \
    MAX_TRIES="${MAX_TRIES:-5}" \
    NON_IDEMPOTENT_EXTRA_TRIES="${NON_IDEMPOTENT_EXTRA_TRIES:-1}" \
    http_proxy="http://127.0.0.1:9" \
    https_proxy="http://127.0.0.1:9" \
    all_proxy="socks5://127.0.0.1:9" \
    FAKE_URL="${FAKE_URL:-https://github.com/example/repo.git}" \
    FAKE_URL2="${FAKE_URL2:-}" \
    FAKE_BEHAVIOR="$FAKE_BEHAVIOR" \
    GH_BEHAVIOR="$GH_BEHAVIOR" \
    USER_LOG="$USER_LOG" \
    GH_LOG="$GH_LOG" \
    WRAPPER="$ROOT/bin/git" \
    "$@" >"$LAST_OUT" 2>"$LAST_ERR"
  LAST_CODE=$?
  set -e
}

assert_eq() {
  [[ "$1" == "$2" ]] || fail "$3：期望[$2] 实际[$1]"
}

git_behavior() {
  printf '%s\n' "$1" > "$FAKE_BEHAVIOR"
}
gh_behavior() {
  printf '%s\n' "$1" > "$GH_BEHAVIOR"
}

# 本地 git：一次、原样退出、不换节点、不启动 Python。
git_behavior 'printf "hello world\n"; printf "proxy=%s\n" "$http_proxy"; exit 9'
before="$(puts)"
logdir="$(mktemp -d)"
: > "$USER_LOG"
: > "$PYTHON_LOG"
set +e
env HOME="$TEST_HOME" PATH="$PYBIN:$FAKEBIN:/usr/bin:/bin" GITHUB_SWITCH_PYTHON="$PYBIN/python3" \
  GITHUB_SWITCH_LOG_DIR="$logdir" GITHUB_SWITCH_STATE_DIR="$(mktemp -d)" \
  STASH_API="http://127.0.0.1:$PORT" STASH_API_SECRET="test-secret" \
  POST_SWITCH_DELAY=0 SWITCH_COOLDOWN_SEC=0 \
  http_proxy="http://127.0.0.1:9" \
  FAKE_BEHAVIOR="$FAKE_BEHAVIOR" USER_LOG="$USER_LOG" \
  "$ROOT/bin/git" status -- "my file" >"$LAST_OUT" 2>"$LAST_ERR"
LAST_CODE=$?
set -e
assert_eq "$LAST_CODE" "9" "本地 git 退出码"
assert_eq "$(cat "$LAST_OUT")" "$(printf 'hello world\nproxy=http://127.0.0.1:9')" "本地 git 输出和代理变量"
assert_eq "$(cat "$USER_LOG")" "status -- my file" "参数原样传递"
assert_eq "$(lines "$PYTHON_LOG")" "0" "本地 git 不应启动 Python"
assert_eq "$(puts)" "$before" "本地 git 不应切换节点"
[[ -z "$(find "$logdir" -name '*.tsv' -print)" ]] || fail "本地 git 不应写记录"
ok "本地 git 保持原行为"

# 没有密钥时，本地 git 仍然可用。
git_behavior 'exit 0'
set +e
env -u STASH_API_SECRET HOME="$TEST_HOME" PATH="$FAKEBIN:/usr/bin:/bin" \
  GITHUB_SWITCH_LOG_DIR="$(mktemp -d)" \
  FAKE_BEHAVIOR="$FAKE_BEHAVIOR" USER_LOG="$USER_LOG" \
  "$ROOT/bin/git" status >"$LAST_OUT" 2>"$LAST_ERR"
LAST_CODE=$?
set -e
assert_eq "$LAST_CODE" "0" "没有密钥时本地 git"
ok "没有 Stash 密钥也能执行本地 git"

# GitHub fetch：连接失败后换节点并重试成功。
git_behavior 'n=$(wc -l < "$USER_LOG" | tr -d " "); if [[ "$n" == "1" ]]; then echo "fatal: unable to access '\''https://github.com/example/repo.git/'\'': Failed to connect to github.com port 443: Connection refused" >&2; exit 128; fi; printf "fetched\n"; exit 0'
before="$(puts)"
MAX_TRIES=5 run_wrap "$ROOT/bin/git" fetch origin
assert_eq "$LAST_CODE" "0" "fetch 重试后应成功"
assert_eq "$(cat "$LAST_OUT")" "fetched" "fetch 成功输出"
assert_eq "$(lines "$USER_LOG")" "2" "fetch 应执行两次"
assert_eq "$(puts)" "$((before + 1))" "fetch 应切换一次"
assert_eq "$(configs)" "0" "不应改 Stash 配置或删除连接"
grep -q "第 2 次尝试成功" "$LAST_ERR" || fail "应提示重试成功"
log_text="$(cat "$LAST_LOG"/*.tsv)"
grep -q $'network_failure' <<<"$log_text" || fail "应记录网络失败"
grep -q $'switch_success' <<<"$log_text" || fail "应记录切换成功"
grep -q "node-a" <<<"$log_text" && fail "记录里不应出现节点名"
ok "网络失败会换节点并重试"

# A failed controller switch must not replay the same failing route.
git_behavior 'echo "RPC failed; curl 92 HTTP/2 stream closed" >&2; exit 128'
TEST_PROXY_GROUP="MissingGroup" run_wrap "$ROOT/bin/git" fetch origin
assert_eq "$LAST_CODE" "128" "切换失败保留原退出码"
assert_eq "$(lines "$USER_LOG")" "1" "切换失败不得原地重跑"
grep -q switch_failed_stop "$LAST_LOG"/*.tsv || fail "缺少停止原因"
[[ "$(find "$LAST_LOG/diagnostics" -name '*.json' | wc -l | tr -d ' ')" == 1 ]] || fail "缺少逐轮诊断"
ok "切换失败停止且保留诊断"

# 非 GitHub 远端：失败也不切换。
git_behavior 'echo "Failed to connect to gitlab.com port 443: Connection refused" >&2; exit 128'
before="$(puts)"
FAKE_URL="https://gitlab.com/example/repo.git" run_wrap "$ROOT/bin/git" fetch origin
assert_eq "$LAST_CODE" "128" "非 GitHub 退出码"
assert_eq "$(lines "$USER_LOG")" "1" "非 GitHub 不重试"
assert_eq "$(puts)" "$before" "非 GitHub 不切换"
grep -q "换节点" "$LAST_ERR" && fail "非 GitHub 不应出现换节点提示"
ok "非 GitHub 不切换"

# clone 在连续 -C 的实际目录留下结果后，不得从 wrapper 原 cwd 判断为可重跑。
clone_root="$WORKDIR/clone-root"
mkdir -p "$clone_root/nested"
git_behavior 'mkdir -p "$2/${3#-C}/checkout"; echo "error: RPC failed; curl 56 Recv failure: Connection reset by peer" >&2; exit 128'
before="$(puts)"
run_wrap "$ROOT/bin/git" -C "$clone_root" -Cnested clone https://github.com/example/repo.git checkout
assert_eq "$LAST_CODE" "128" "clone 中断退出码"
assert_eq "$(lines "$USER_LOG")" "1" "实际目标目录存在时 clone 不得重跑"
[[ -d "$clone_root/nested/checkout" ]] || fail "假 clone 没有在实际 -C 目录写入目标"
assert_eq "$(puts)" "$((before + 1))" "clone 中断仅切换一次节点"
ok "连续 -C 的 clone 结果存在时不重跑"

# 认证、权限、429 不切换。
git_behavior 'echo "fatal: unable to access '\''https://user:LOCALTESTSECRET@github.com/example/repo.git/'\'': The requested URL returned error: 401" >&2; exit 128'
before="$(puts)"
run_wrap "$ROOT/bin/git" fetch origin
assert_eq "$LAST_CODE" "128" "401 退出码"
assert_eq "$(lines "$USER_LOG")" "1" "401 不重试"
assert_eq "$(puts)" "$before" "401 不切换"
grep -q "没有换节点" "$LAST_ERR" || fail "401 应说明没有换节点"
grep -q "LOCALTESTSECRET" "$LAST_LOG"/*.tsv && fail "记录了不该保存的内容"
ok "认证失败不切换"

git_behavior 'printf "%s\n" "git@github.com: Permission denied (publickey)." "fatal: Could not read from remote repository." >&2; exit 128'
before="$(puts)"
run_wrap "$ROOT/bin/git" fetch origin
assert_eq "$LAST_CODE" "128" "公钥失败退出码"
assert_eq "$(lines "$USER_LOG")" "1" "公钥失败不重试"
assert_eq "$(puts)" "$before" "公钥失败不切换"
ok "公钥失败不切换"

git_behavior 'echo "fatal: unable to access '\''https://github.com/example/repo.git/'\'': The requested URL returned error: 403" >&2; exit 128'
before="$(puts)"
run_wrap "$ROOT/bin/git" fetch origin
assert_eq "$LAST_CODE" "128" "403 退出码"
assert_eq "$(puts)" "$before" "403 不切换"
assert_eq "$(lines "$USER_LOG")" "1" "403 不重试"
ok "403 不切换"

gh_behavior 'echo "HTTP 429: API rate limit exceeded" >&2; exit 4'
before="$(puts)"
run_wrap "$ROOT/bin/gh" api /rate_limit
assert_eq "$LAST_CODE" "4" "429 退出码"
assert_eq "$(lines "$GH_LOG")" "1" "429 不重试"
assert_eq "$(puts)" "$before" "429 不切换"
grep -q "限流" "$LAST_ERR" || fail "429 应说明是限流"
ok "限流不切换"

# 写入：传输中断不重跑；连接还没建立才再试一次。
git_behavior 'echo "error: RPC failed; curl 56 Recv failure: Connection reset by peer" >&2; exit 128'
before="$(puts)"
run_wrap "$ROOT/bin/git" push origin HEAD
assert_eq "$LAST_CODE" "128" "push 中断退出码"
assert_eq "$(lines "$USER_LOG")" "1" "push 中断不重跑"
assert_eq "$(puts)" "$((before + 1))" "push 中断仍可换一次节点"
grep -q "没有自动重跑" "$LAST_ERR" || fail "应说明没有自动重跑"
ok "写入中断不重跑"

git_behavior 'n=$(wc -l < "$USER_LOG" | tr -d " "); if [[ "$n" == "1" ]]; then echo "Failed to connect to github.com port 443: Connection refused" >&2; exit 128; fi; printf "pushed\n"; exit 0'
before="$(puts)"
NON_IDEMPOTENT_EXTRA_TRIES=9 run_wrap "$ROOT/bin/git" push origin HEAD
assert_eq "$LAST_CODE" "0" "push 连接失败后应再试一次"
assert_eq "$(lines "$USER_LOG")" "2" "写入最多自动再试一次"
assert_eq "$(puts)" "$((before + 1))" "push 连接失败切换一次"
ok "写入只在连接未建立时再试一次"

# 重试次数有上限。
git_behavior 'echo "Failed to connect to github.com port 443: Connection refused" >&2; exit 128'
before="$(puts)"
MAX_TRIES=99 run_wrap "$ROOT/bin/git" fetch origin
assert_eq "$LAST_CODE" "128" "耗尽后的退出码"
assert_eq "$(lines "$USER_LOG")" "8" "最多 8 次"
assert_eq "$(puts)" "$((before + 7))" "最后一次失败不再多切一次"
grep -q "停止" "$LAST_ERR" || fail "应提示停止"
ok "重试次数有上限"

# gh 读取会重试，写入不重跑。
gh_behavior 'n=$(wc -l < "$GH_LOG" | tr -d " "); if [[ "$n" == "1" ]]; then echo "Failed to connect to api.github.com port 443: Connection refused" >&2; exit 1; fi; printf "viewed\n"; exit 0'
before="$(puts)"
run_wrap "$ROOT/bin/gh" pr view 12
assert_eq "$LAST_CODE" "0" "gh 读取重试"
assert_eq "$(cat "$LAST_OUT")" "viewed" "gh 输出"
assert_eq "$(lines "$GH_LOG")" "2" "gh 读取两次"
assert_eq "$(puts)" "$((before + 1))" "gh 读取切换"
ok "gh 读取失败会换节点"

gh_behavior 'echo "error: RPC failed; curl 56 Recv failure: Connection reset by peer" >&2; exit 1'
before="$(puts)"
run_wrap "$ROOT/bin/gh" api -X POST /repos/example/repo/issues
assert_eq "$LAST_CODE" "1" "gh 写入退出码"
assert_eq "$(lines "$GH_LOG")" "1" "gh 写入不重跑"
assert_eq "$(puts)" "$((before + 1))" "gh 写入可换节点"
grep -q " -X POST " "$GH_LOG" || fail "gh 参数没有原样传递"
ok "gh 写入不重跑"

# 紧凑 -f/-F 也是隐式 POST；传输中断时只切节点，不重放写入。
for field in '-ftitle=x' '-Fquery=mutation { createIssue }'; do
  before="$(puts)"
  run_wrap "$ROOT/bin/gh" api /repos/example/repo/issues "$field"
  assert_eq "$LAST_CODE" "1" "紧凑字段写入退出码"
  assert_eq "$(lines "$GH_LOG")" "1" "紧凑字段隐式 POST 不得重跑"
  assert_eq "$(puts)" "$((before + 1))" "紧凑字段写入仅切换一次节点"
done
ok "紧凑字段隐式 POST 不重跑"

# 企业版主机不切换。
gh_behavior 'echo "Failed to connect to ghe.example.com: Connection refused" >&2; exit 1'
before="$(puts)"
GH_HOST=ghe.example.com run_wrap "$ROOT/bin/gh" pr view 1
assert_eq "$LAST_CODE" "1" "企业版退出码"
assert_eq "$(lines "$GH_LOG")" "1" "企业版不重试"
assert_eq "$(puts)" "$before" "企业版不切换"
ok "企业版 GitHub 不切换"

# 包装不能递归：PATH 里只有自己时停下；自己排在前面时改用后面的真实程序。
onlydir="$(mktemp -d)"
tools="$(mktemp -d)"
ln -s "$ROOT/bin/git" "$onlydir/git"
for cmd in dirname readlink basename dd; do
  if [[ -x "/usr/bin/$cmd" ]]; then
    ln -s "/usr/bin/$cmd" "$tools/$cmd"
  elif [[ -x "/bin/$cmd" ]]; then
    ln -s "/bin/$cmd" "$tools/$cmd"
  fi
done
set +e
run_with_timeout 3 env HOME="$TEST_HOME" PATH="$onlydir:$tools" GITHUB_SWITCH_EXTRA_PATH= \
  /bin/bash "$ROOT/bin/git" status >"$LAST_OUT" 2>"$LAST_ERR"
LAST_CODE=$?
set -e
assert_eq "$LAST_CODE" "127" "找不到真实 git 时应退出 127"
grep -q "找不到真正的 git" "$LAST_ERR" || fail "应提示找不到真实 git"
ok "找不到真实程序时停止，而不是递归"

# A proxy shim can forward to our wrapper even with the nested-call flag set.
# Fail immediately on a wrong selection, never actually recurse.
shim="$WORKDIR/.multica-shims"
real_tools="$WORKDIR/tool manager/shims"
mkdir -p "$shim" "$real_tools" "$WORKDIR/links"
ln -s "$shim/gh" "$WORKDIR/links/gh"
for tool in git gh; do
  printf '%s\n' '#!/bin/bash' 'echo shim >> "$TRACE"; exit 91' > "$shim/$tool"
  printf '%s\n' '#!/bin/bash' 'echo "${0##*/} $*" >> "$TRACE"' > "$real_tools/$tool"
  chmod +x "$shim/$tool" "$real_tools/$tool"
done
check_proxy_path() {
  local label="$1" active="$2" arg="$3" tool="${1%r}" trace="$WORKDIR/trace"
  local search="$shim/:$WORKDIR/links:$ROOT/bin:$tools" code=0
  local -a settings=(HOME="$TEST_HOME" TRACE="$trace" NET_RETRY_ACTIVE="$active"
    GITHUB_SWITCH_ACTIVE=0 NETRETRY_EXTRA_PATH= NETRETRY_PYTHON="$WORKDIR/missing")
  : > "$trace"
  run_with_timeout 5 env "${settings[@]}" PATH="$search:$real_tools" \
    /bin/bash "$ROOT/bin/$label" "$arg" >"$LAST_OUT" 2>"$LAST_ERR" || code=$?
  assert_eq "$code" 0 "$label $arg should bypass the proxy"
  assert_eq "$(cat "$trace")" "$tool $arg" "$label should call only the real tool once"
  : > "$trace"
  run_with_timeout 5 env "${settings[@]}" PATH="$search" \
    /bin/bash "$ROOT/bin/$label" "$arg" >"$LAST_OUT" 2>"$LAST_ERR" || code=$?
  assert_eq "$code" 127 "$label $arg should fail without a real tool"
  [[ ! -s "$trace" ]] || fail "$label called a proxy without a real tool"
}
check_proxy_path gh 0 api
check_proxy_path ghr 1 api
check_proxy_path git 0 status
check_proxy_path git 1 fetch
check_proxy_path git 0 fetch
check_proxy_path gitr 0 fetch
ok "proxy shims are skipped for wrappers, aliases and nested calls"

# 旧包装标记 (# github-auto-switch-wrapper) 同样跳过，避免过渡期套娃。
legacydir="$(mktemp -d)"
cat > "$legacydir/git" <<'EOF'
#!/usr/bin/env bash
# github-auto-switch-wrapper
echo "SHOULD_NOT_RUN_LEGACY" >&2
exit 99
EOF
chmod +x "$legacydir/git"
git_behavior 'exit 0'
: > "$USER_LOG"
set +e
run_with_timeout 3 env HOME="$TEST_HOME" PATH="$legacydir:$FAKEBIN:/usr/bin:/bin" \
  GITHUB_SWITCH_LOG_DIR="$(mktemp -d)" GITHUB_SWITCH_STATE_DIR="$(mktemp -d)" \
  FAKE_BEHAVIOR="$FAKE_BEHAVIOR" USER_LOG="$USER_LOG" \
  /bin/bash "$ROOT/bin/git" status -- skip-legacy >"$LAST_OUT" 2>"$LAST_ERR"
LAST_CODE=$?
set -e
assert_eq "$LAST_CODE" "0" "跳过旧包装标记后应成功"
assert_eq "$(cat "$USER_LOG")" "status -- skip-legacy" "应跳过旧标记包装器"
ok "过渡期跳过旧包装标记"

git_behavior 'exit 0'
: > "$USER_LOG"
set +e
run_with_timeout 3 env HOME="$TEST_HOME" PATH="$onlydir:$FAKEBIN:/usr/bin:/bin" \
  GITHUB_SWITCH_LOG_DIR="$(mktemp -d)" GITHUB_SWITCH_STATE_DIR="$(mktemp -d)" \
  FAKE_BEHAVIOR="$FAKE_BEHAVIOR" USER_LOG="$USER_LOG" \
  git status -- from-path >"$LAST_OUT" 2>"$LAST_ERR"
LAST_CODE=$?
set -e
assert_eq "$LAST_CODE" "0" "包装排在 PATH 前面时仍应成功"
assert_eq "$(cat "$USER_LOG")" "status -- from-path" "应调用后面的真实 git"
ok "PATH 前面的包装不会调用自己"

git_behavior 'if [[ "$1" == "nested" ]]; then "$WRAPPER" status -- nested-ok; exit 0; fi; exit 0'
: > "$USER_LOG"
set +e
run_with_timeout 3 env HOME="$TEST_HOME" PATH="$FAKEBIN:/usr/bin:/bin" \
  GITHUB_SWITCH_LOG_DIR="$(mktemp -d)" GITHUB_SWITCH_STATE_DIR="$(mktemp -d)" \
  STASH_API="http://127.0.0.1:$PORT" STASH_API_SECRET="test-secret" \
  POST_SWITCH_DELAY=0 FAKE_URL="https://github.com/example/repo.git" \
  FAKE_BEHAVIOR="$FAKE_BEHAVIOR" USER_LOG="$USER_LOG" WRAPPER="$ROOT/bin/git" \
  "$ROOT/bin/git" nested >"$LAST_OUT" 2>"$LAST_ERR"
LAST_CODE=$?
set -e
assert_eq "$LAST_CODE" "0" "嵌套 git"
assert_eq "$(cat "$USER_LOG")" "$(printf 'nested\nstatus -- nested-ok')" "嵌套调用应落到真实 git"
ok "嵌套调用不再套一层重试"

# gitr / ghr 入口保留，并带上自己的名字。
git_behavior 'echo "The requested URL returned error: 401" >&2; exit 128'
run_wrap "$ROOT/bin/gitr" fetch origin
grep -q $'auth_failure\tgitr' "$LAST_LOG"/*.tsv || fail "gitr 应记在自己的名字下"
ok "gitr 入口可用"

gh_behavior 'echo "HTTP 429: rate limit" >&2; exit 1'
run_wrap "$ROOT/bin/ghr" pr list
grep -q $'ratelimit\tghr' "$LAST_LOG"/*.tsv || fail "ghr 应记在自己的名字下"
ok "ghr 入口可用"

# 零 plutil / 零 dd / 零 python：本地 git 快路径与无故障远程命令都不读代理密钥。
SPYBIN="$(mktemp -d)"
SPY_LOG="$WORKDIR/spy.log"
for spy in plutil dd dirname readlink basename; do
  real_spy="$(command -v "$spy" 2>/dev/null || true)"
  [[ -n "$real_spy" ]] || continue
  printf '#!/bin/bash\nprintf "%%s\\n" "%s" >> "%s"\nexec %s "$@"\n' "$spy" "$SPY_LOG" "$real_spy" > "$SPYBIN/$spy"
  chmod +x "$SPYBIN/$spy"
done
spy_run() {
  : > "$SPY_LOG"
  : > "$PYTHON_LOG"
  : > "$USER_LOG"
  set +e
  env -u STASH_API_SECRET HOME="$TEST_HOME" PATH="$PYBIN:$SPYBIN:$FAKEBIN:/usr/bin:/bin" GITHUB_SWITCH_PYTHON="$PYBIN/python3" \
    GITHUB_SWITCH_LOG_DIR="$(mktemp -d)" GITHUB_SWITCH_STATE_DIR="$(mktemp -d)" \
    STASH_API="http://127.0.0.1:$PORT" \
    POST_SWITCH_DELAY=0 SWITCH_COOLDOWN_SEC=0 \
    FAKE_BEHAVIOR="$FAKE_BEHAVIOR" GH_BEHAVIOR="$GH_BEHAVIOR" USER_LOG="$USER_LOG" GH_LOG="$GH_LOG" \
    "$@" > "$LAST_OUT" 2> "$LAST_ERR"
  LAST_CODE=$?
  set -e
}
git_behavior 'exit 0'
spysrc="$(mktemp -d)"
ln -s "$ROOT/bin/git" "$spysrc/git"
spy_run "$spysrc/git" status
assert_eq "$LAST_CODE" "0" "软链调用本地 git 应成功"
assert_eq "$(lines "$SPY_LOG")" "0" "本地 git 不应调用 plutil/dd/dirname/readlink/basename"
assert_eq "$(lines "$PYTHON_LOG")" "0" "本地 git 不应启动 python3"
assert_eq "$(lines "$USER_LOG")" "1" "本地 git 只应调用一次真实 git"
ok "本地 git 零 fork 快路径（软链）"

# 无故障的远程命令不读 Stash 密钥
spy_run "$ROOT/bin/git" fetch origin
assert_eq "$LAST_CODE" "0" "无故障 fetch 应成功"
grep -q '^plutil$' "$SPY_LOG" && fail "无故障 fetch 不应调用 plutil"
gh_behavior 'exit 0'
spy_run "$ROOT/bin/gh" pr view 12
assert_eq "$LAST_CODE" "0" "无故障 gh 应成功"
grep -q '^plutil$' "$SPY_LOG" && fail "无故障 gh 不应调用 plutil"
ok "无故障远程命令不读 Stash 密钥"

# config.env 读取与环境变量优先级验证（外部 env 不可被 config.env 覆盖）。
cfg_home="$(mktemp -d)"
mkdir -p "$cfg_home/.config/netretry"
cat > "$cfg_home/.config/netretry/config.env" <<EOF
NETRETRY_PROXY_API=http://127.0.0.1:9
NETRETRY_PROXY_SECRET=wrong-from-config
NETRETRY_PROXY_GROUP=GitHub
POST_SWITCH_DELAY=0
SWITCH_COOLDOWN_SEC=0
EOF
git_behavior 'n=$(wc -l < "$USER_LOG" | tr -d " "); if [[ "$n" == "1" ]]; then echo "Failed to connect to github.com port 443: Connection refused" >&2; exit 128; fi; printf "cfg-ok\n"; exit 0'
: > "$USER_LOG"
set +e
env HOME="$cfg_home" PATH="$FAKEBIN:/usr/bin:/bin" \
  NETRETRY_PROXY_API="http://127.0.0.1:$PORT" \
  NETRETRY_PROXY_SECRET="override-secret" \
  NETRETRY_STATE_DIR="$(mktemp -d)" \
  NETRETRY_LOG_DIR="$(mktemp -d)" \
  FAKE_BEHAVIOR="$FAKE_BEHAVIOR" USER_LOG="$USER_LOG" \
  "$ROOT/bin/git" fetch origin >"$LAST_OUT" 2>"$LAST_ERR"
LAST_CODE=$?
set -e
assert_eq "$LAST_CODE" "0" "外部 env 应覆盖 config.env"
assert_eq "$(cat "$LAST_OUT")" "cfg-ok" "env 覆盖输出"
ok "config.env 保留外部环境变量优先级"

for script in "$ROOT/bin/git" "$ROOT/bin/gh" "$ROOT/bin/gitr" "$ROOT/bin/ghr" "$ROOT/bin/netretry" "$ROOT/install.sh" "$ROOT/lib/common.sh"; do
  bash -n "$script" || fail "语法错误 $script"
done
ok "脚本语法"

echo "wrapper cases: $PASS passed"
