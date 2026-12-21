#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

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
    echo "Error: Python 3.10+ interpreter not found." >&2
    exit 2
  fi
  if ! "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
    echo "Error: Python 3.10+ is required, got: $cand" >&2
    exit 2
  fi
  printf '%s\n' "$cand"
}

PYTHON="$(resolve_python)"

echo "==> Checking Python version & zero-dependency runtime"
"$PYTHON" -c 'import sys; print(f"Python {sys.version.split()[0]}")'

echo "==> Running bash syntax checks"
for script in \
  "$ROOT/bin/netretry" \
  "$ROOT/bin/git" \
  "$ROOT/bin/gh" \
  "$ROOT/bin/gitr" \
  "$ROOT/bin/ghr" \
  "$ROOT/lib/common.sh" \
  "$ROOT/install.sh" \
  "$ROOT/tests/wrapper_cases.sh" \
  "$ROOT/scripts/dev/checks.sh"; do
  bash -n "$script"
done

echo "==> Running Python unit & integration tests (isolated copy)"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/netretry-checks.XXXXXX")"
cleanup() { rm -rf "$TEST_ROOT"; }
trap cleanup EXIT
chmod 700 "$TEST_ROOT"

cp -R "$ROOT/bin" "$ROOT/lib" "$ROOT/config" "$ROOT/docs" "$ROOT/tests" "$TEST_ROOT/"
cp "$ROOT/install.sh" "$ROOT/pyproject.toml" "$ROOT/README.md" "$ROOT/LICENSE" "$TEST_ROOT/"
chmod +x \
  "$TEST_ROOT/bin/netretry" \
  "$TEST_ROOT/bin/git" \
  "$TEST_ROOT/bin/gh" \
  "$TEST_ROOT/bin/gitr" \
  "$TEST_ROOT/bin/ghr" \
  "$TEST_ROOT/bin/netretry-status" \
  "$TEST_ROOT/install.sh" \
  "$TEST_ROOT/tests/wrapper_cases.sh" \
  "$TEST_ROOT/tests/mock_stash.py"

(
  cd "$TEST_ROOT"
  export NETRETRY_PYTHON="$PYTHON"
  export GITHUB_SWITCH_PYTHON="$PYTHON"
  export PATH="$(dirname "$PYTHON"):${PATH:-/usr/bin:/bin}"
  "$PYTHON" tests/test_diagnostics.py
  "$PYTHON" tests/test_policy.py
  "$PYTHON" tests/test_switch.py
  "$PYTHON" tests/test_catalog.py
  "$PYTHON" tests/test_pkg_docker.py
  "$PYTHON" tests/test_engine.py
  "$PYTHON" tests/test_lifecycle.py
  bash tests/wrapper_cases.sh
)

echo "==> Running privacy guard"
"$PYTHON" "$ROOT/scripts/dev/privacy_guard.py"

echo "All checks passed."
