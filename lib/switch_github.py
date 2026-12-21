#!/usr/bin/env python3
"""Switch only a designated manual Selector group on a Clash/Mihomo/Stash controller.

Does not modify TUN, running mode, system proxy, or other policy groups.
Does not close existing connections.
Node names are read dynamically at runtime and never hardcoded in the repository.
Pure Python 3.10+ standard library (zero third-party dependencies).
"""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from dataclasses import dataclass
import fcntl
import http.client
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Mapping
import urllib.error
from urllib.parse import quote, urlparse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))

import policy

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
DEFAULT_FAIL_TTL_SEC = 120
DEFAULT_PROBE_CANDIDATES = 8
MAX_PROBE_CANDIDATES = 20
DEFAULT_PROBE_URL = "https://api.github.com/zen"
MAX_SINGLE_PROBE_SEC = 2.0
MAX_PROBE_BUDGET_SEC = 4.0
MIN_PROBE_BUDGET_SEC = 0.2
PROBE_WORKERS = 4


class ControllerRequestError(Exception):
    """Controller request failure without leaking URL, headers, or secret."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        del req, fp, code, msg, headers, newurl
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    # Never inherit http_proxy/https_proxy/all_proxy and never follow 3xx redirects.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )


@dataclass(frozen=True)
class SwitchResult:
    code: int
    kind: str
    switched: bool = False
    message: str = ""
    switched_to: str = ""


def _env_first(source: Mapping[str, str], *names: str, default: str = "") -> str:
    for name in names:
        val = source.get(name)
        if val is not None and val.strip() != "":
            return val.strip()
    return default


def state_dir(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    configured = _env_first(source, "NETRETRY_STATE_DIR", "GITHUB_SWITCH_STATE_DIR")
    if configured:
        path = Path(configured)
    else:
        xdg_state = _env_first(source, "XDG_STATE_HOME")
        base = Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state")
        path = base / "netretry"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def validate_api(api: str, env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    parsed = urlparse(api)
    if parsed.scheme not in ("http", "https"):
        raise SystemExit("代理控制 API 地址只接受 http 或 https")
    if parsed.username or parsed.password:
        raise SystemExit("代理控制 API 地址不能带账号密码")
    host = (parsed.hostname or "").lower()
    allow_remote = _env_first(source, "NETRETRY_PROXY_ALLOW_REMOTE", "STASH_API_ALLOW_REMOTE") == "1"
    if host not in LOOPBACK and not allow_remote:
        raise SystemExit("代理控制 API 默认只允许本机地址，避免把密钥送到别处")
    return api.rstrip("/")


def request(
    api: str,
    secret: str,
    method: str,
    path: str,
    body: dict | None = None,
    timeout: float = 8,
) -> tuple[int, bytes]:
    data: bytes | None = None
    headers = {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        api + path,
        data=data,
        headers=headers,
        method=method,
    )
    opener = _build_opener()
    try:
        with opener.open(req, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        finally:
            exc.close()
        return int(exc.code), payload
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
        # Never chain original exception to avoid leaking URL/headers/secret.
        raise ControllerRequestError(type(exc).__name__) from None


def load_cooldown(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _safe_epoch(raw: object) -> float:
    if isinstance(raw, bool) or raw is None:
        return 0.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.0


def load_failed_nodes(path: Path) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    cleaned: dict[str, float] = {}
    for name, ts in data.items():
        if not isinstance(name, str) or not name:
            continue
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        value = float(ts)
        if math.isfinite(value):
            cleaned[name] = value
    return cleaned


def _write_json_atomic_0600(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=True)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def record_failed_node(path: Path, name: str, now_ts: float, ttl_sec: int) -> dict[str, float]:
    entries = load_failed_nodes(path)
    if ttl_sec <= 0:
        if entries:
            _write_json_atomic_0600(path, {})
        return {}
    pruned = {node: ts for node, ts in entries.items() if now_ts - ts < ttl_sec}
    if name:
        pruned[name] = float(now_ts)
    if pruned or path.exists():
        _write_json_atomic_0600(path, pruned)
    return pruned


def mark_node_failed(name: str, *, env: Mapping[str, str] | None = None, timeout: float = 0.5) -> bool:
    """Record a failed node in failed_nodes.json while holding switch.lock."""
    if not name:
        return False
    source = os.environ if env is None else env
    fail_ttl_sec = policy.clamp_int(source.get("SWITCH_FAIL_TTL_SEC"), DEFAULT_FAIL_TTL_SEC, 0, 600)
    if fail_ttl_sec <= 0:
        return False
    directory = state_dir(env=source)
    lock_path = directory / "switch.lock"
    failed_path = directory / "failed_nodes.json"
    deadline = time.monotonic() + max(0.05, float(timeout))
    with lock_path.open("a+") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
        try:
            record_failed_node(failed_path, name, time.time(), fail_ttl_sec)
            return True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _resolve_probe_url(env: Mapping[str, str]) -> str:
    raw = (env.get("SWITCH_PROBE_URL") or "").strip()
    if not raw:
        return DEFAULT_PROBE_URL
    parsed = urlparse(raw)
    if parsed.scheme in ("http", "https") and parsed.hostname:
        return raw
    return DEFAULT_PROBE_URL


def _probe_candidate_delay(
    api: str,
    secret: str,
    name: str,
    *,
    probe_url: str,
    timeout_sec: float,
) -> int | None:
    """Probe single node delay. Returns ms >= 0 (0 if alive without delay), else None."""
    eff_timeout = max(0.1, min(MAX_SINGLE_PROBE_SEC, float(timeout_sec)))
    timeout_ms = max(100, min(2000, int(eff_timeout * 1000)))
    encoded_name = quote(name, safe="")
    encoded_url = quote(probe_url, safe="")
    path = f"/proxies/{encoded_name}/delay?timeout={timeout_ms}&url={encoded_url}"
    try:
        code, raw = request(api, secret, "GET", path, timeout=eff_timeout)
    except ControllerRequestError:
        return None
    if code != 200:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    delay = data.get("delay")
    if not isinstance(delay, bool) and isinstance(delay, (int, float)) and math.isfinite(delay) and delay > 0:
        return int(round(delay))
    if data.get("alive") is True:
        return 0
    return None


def _pick_probed_node(
    api: str,
    secret: str,
    candidates: list[str],
    *,
    probe_candidates: int,
    probe_url: str,
    budget_sec: float,
    preferred_set: set[str] | None = None,
) -> tuple[str, int | None]:
    """Concurrently probe up to N candidates within budget; fall back to candidates[0]."""
    fallback = candidates[0]
    if probe_candidates <= 0 or budget_sec < MIN_PROBE_BUDGET_SEC:
        return fallback, None

    batch = candidates[:probe_candidates]
    if not batch:
        return fallback, None

    probe_budget = min(MAX_PROBE_BUDGET_SEC, max(0.0, float(budget_sec)))
    deadline = time.monotonic() + probe_budget
    preferred = preferred_set or set()

    results: dict[str, int] = {}
    if len(batch) == 1:
        per_timeout = min(MAX_SINGLE_PROBE_SEC, max(0.1, deadline - time.monotonic()))
        delay_ms = _probe_candidate_delay(api, secret, batch[0], probe_url=probe_url, timeout_sec=per_timeout)
        if delay_ms is not None:
            results[batch[0]] = delay_ms
    else:
        workers = min(PROBE_WORKERS, len(batch))
        executor = ThreadPoolExecutor(max_workers=workers)
        pending = {}
        try:
            for name in batch:
                rem = deadline - time.monotonic()
                if rem < 0.1:
                    break
                per_timeout = min(MAX_SINGLE_PROBE_SEC, rem)
                future = executor.submit(
                    _probe_candidate_delay,
                    api,
                    secret,
                    name,
                    probe_url=probe_url,
                    timeout_sec=per_timeout,
                )
                pending[future] = name
            while pending:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                done, not_done = wait_futures(pending.keys(), timeout=rem, return_when=FIRST_COMPLETED)
                if not done:
                    break
                for future in done:
                    name = pending.pop(future)
                    try:
                        delay_ms = future.result()
                    except Exception:
                        delay_ms = None
                    if delay_ms is not None:
                        results[name] = delay_ms
                del not_done
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    if not results:
        return fallback, None

    index_map = {name: idx for idx, name in enumerate(batch)}
    best = min(
        results.items(),
        key=lambda item: (
            0 if item[0] in preferred else 1,
            0 if item[1] > 0 else 1,
            item[1],
            index_map.get(item[0], len(batch)),
        ),
    )
    return best[0], best[1]


def switch_proxy(
    *,
    group: str | None = None,
    strategy: str = "selector_switch",
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    emit_output: bool = True,
    emit_stdout_kind: bool = True,
) -> SwitchResult:
    if strategy == "backoff_only":
        if emit_output and emit_stdout_kind:
            print("backoff_only", flush=True)
        return SwitchResult(code=0, kind="backoff_only", switched=False)
    if strategy != "selector_switch":
        msg = f"不支持的代理策略: {strategy}"
        if emit_output:
            print(msg, file=sys.stderr)
        return SwitchResult(code=2, kind="invalid_strategy", switched=False, message=msg)

    source = os.environ if env is None else env
    raw_api = _env_first(source, "NETRETRY_PROXY_API", "STASH_API", default="http://127.0.0.1:9090")
    api = validate_api(raw_api, env=source)
    secret = _env_first(source, "NETRETRY_PROXY_SECRET", "STASH_API_SECRET")
    if group is None:
        target_group = _env_first(source, "NETRETRY_PROXY_GROUP", "STASH_PROXY_GROUP", default="GitHub")
    else:
        target_group = group.strip()
        if not target_group:
            msg = "未配置 Selector 策略组，无法切换节点"
            if emit_output:
                print(msg, file=sys.stderr)
            return SwitchResult(code=2, kind="missing_group", switched=False, message=msg)
    if not secret:
        msg = "缺少代理控制 API Secret（NETRETRY_PROXY_SECRET / STASH_API_SECRET）"
        if emit_output:
            print(msg, file=sys.stderr)
        return SwitchResult(code=2, kind="missing_secret", switched=False, message=msg)
    blocked = policy.group_is_switchable(target_group, "Selector")
    if blocked and target_group.strip().upper() in {name.upper() for name in policy._DISALLOWED_GROUPS}:
        if emit_output:
            print(blocked, file=sys.stderr)
        return SwitchResult(code=2, kind="disallowed_group", switched=False, message=blocked)

    directory = state_dir(env=source)
    lock_path = directory / "switch.lock"
    cooldown_path = directory / "cooldown.json"
    failed_path = directory / "failed_nodes.json"
    cooldown = policy.clamp_int(source.get("SWITCH_COOLDOWN_SEC"), 3, 0, 30)
    fail_ttl_sec = policy.clamp_int(source.get("SWITCH_FAIL_TTL_SEC"), DEFAULT_FAIL_TTL_SEC, 0, 600)
    probe_candidates = policy.clamp_int(
        source.get("SWITCH_PROBE_CANDIDATES"), DEFAULT_PROBE_CANDIDATES, 0, MAX_PROBE_CANDIDATES
    )
    probe_url = _resolve_probe_url(source)
    token = _env_first(source, "NETRETRY_TOKEN", "GITHUB_SWITCH_TOKEN")

    lock_wait = 5.0 if timeout is None else max(0.05, min(5.0, float(timeout)))
    started = time.monotonic()

    with lock_path.open("a+") as lock:
        # Another controller request may be slow; never wait forever behind it.
        deadline = started + lock_wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    msg = "等待切换锁超时"
                    if emit_output:
                        print(msg, file=sys.stderr)
                    return SwitchResult(code=124, kind="lock_timeout", switched=False, message=msg)
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        try:
            req_timeout = 8.0
            if timeout is not None:
                remaining = float(timeout) - (time.monotonic() - started)
                if remaining <= 0:
                    msg = "切换预算已耗尽"
                    if emit_output:
                        print(msg, file=sys.stderr)
                    return SwitchResult(code=124, kind="budget_exhausted", switched=False, message=msg)
                req_timeout = max(0.1, min(8.0, remaining))
            return _switch_locked(
                api,
                secret,
                target_group,
                cooldown_path,
                cooldown,
                token,
                req_timeout=req_timeout,
                emit_output=emit_output,
                emit_stdout_kind=emit_stdout_kind,
                failed_path=failed_path,
                fail_ttl_sec=fail_ttl_sec,
                probe_candidates=probe_candidates,
                probe_url=probe_url,
            )
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _switch_locked(
    api: str,
    secret: str,
    group: str,
    cooldown_path: Path,
    cooldown: int,
    token: str,
    *,
    req_timeout: float = 8.0,
    emit_output: bool = True,
    emit_stdout_kind: bool = True,
    failed_path: Path | None = None,
    fail_ttl_sec: int = DEFAULT_FAIL_TTL_SEC,
    probe_candidates: int = DEFAULT_PROBE_CANDIDATES,
    probe_url: str = DEFAULT_PROBE_URL,
) -> SwitchResult:
    op_started = time.monotonic()
    previous = load_cooldown(cooldown_path)
    now_ts = time.time()
    if (
        cooldown > 0
        and token
        and previous.get("token")
        and previous.get("token") != token
        and previous.get("group") == group
        and now_ts - _safe_epoch(previous.get("epoch")) < cooldown
    ):
        if emit_output:
            if emit_stdout_kind:
                print("cooldown", flush=True)
            print(f"🔀 proxy[{group}]: 其他任务刚切换过，这次沿用当前节点", file=sys.stderr)
        return SwitchResult(code=0, kind="cooldown", switched=False)

    code, raw = request(api, secret, "GET", "/proxies", timeout=req_timeout)
    if code != 200:
        msg = f"读取节点列表失败（HTTP {code}）"
        if emit_output:
            print(msg, file=sys.stderr)
        return SwitchResult(code=1, kind="api_error", switched=False, message=msg)
    try:
        proxies = json.loads(raw).get("proxies") or {}
    except (ValueError, AttributeError):
        msg = "控制器返回的节点列表无法识别"
        if emit_output:
            print(msg, file=sys.stderr)
        return SwitchResult(code=1, kind="invalid_response", switched=False, message=msg)
    if group not in proxies:
        msg = f"找不到策略组 {group}"
        if emit_output:
            print(msg, file=sys.stderr)
        return SwitchResult(code=1, kind="missing_group", switched=False, message=msg)
    info = proxies[group] or {}
    # Strictly rely on live type returned by controller GET. Never PUT if not Selector.
    reported_type = info.get("type")
    reason = policy.group_is_switchable(group, "" if reported_type is None else str(reported_type))
    if reason:
        if emit_output:
            print(reason, file=sys.stderr)
        return SwitchResult(code=2, kind="non_selector", switched=False, message=reason)
    current = str(info.get("now") or "")
    usable = policy.usable_nodes(list(info.get("all") or []), group)
    if not usable:
        msg = "策略组里没有可切换的节点"
        if emit_output:
            print(msg, file=sys.stderr)
        return SwitchResult(code=1, kind="no_usable_nodes", switched=False, message=msg)
    if len(usable) == 1:
        if emit_output:
            if emit_stdout_kind:
                print("single", flush=True)
            print(f"⚠️  proxy[{group}]: 只有一个可用节点，无法再换", file=sys.stderr)
        return SwitchResult(code=0, kind="single", switched=False)

    eff_failed_path = failed_path if failed_path is not None else cooldown_path.with_name("failed_nodes.json")
    failed = record_failed_node(eff_failed_path, current, now_ts, fail_ttl_sec)
    candidates = policy.rank_candidates(
        usable,
        current,
        proxies_meta=proxies,
        failed=failed,
        now_ts=now_ts,
        fail_ttl_sec=fail_ttl_sec,
    )
    if not candidates:
        if emit_output:
            if emit_stdout_kind:
                print("single", flush=True)
            print(f"⚠️  proxy[{group}]: 没有另一个可用节点", file=sys.stderr)
        return SwitchResult(code=0, kind="single", switched=False)

    current_key = policy.provider_key(current, proxies.get(current)) if current else ""
    preferred_set: set[str] = set()
    if current_key:
        for name in candidates:
            key = policy.provider_key(name, proxies.get(name))
            if key and key != current_key:
                preferred_set.add(name)

    remaining_after_get = req_timeout - (time.monotonic() - op_started)
    probe_budget = remaining_after_get * 0.5
    nxt, probed_delay = _pick_probed_node(
        api,
        secret,
        candidates,
        probe_candidates=probe_candidates,
        probe_url=probe_url,
        budget_sec=probe_budget,
        preferred_set=preferred_set,
    )
    if not nxt or nxt == current:
        if emit_output:
            if emit_stdout_kind:
                print("single", flush=True)
            print(f"⚠️  proxy[{group}]: 没有另一个可用节点", file=sys.stderr)
        return SwitchResult(code=0, kind="single", switched=False)

    put_timeout = max(0.1, min(req_timeout, req_timeout - (time.monotonic() - op_started)))
    encoded = quote(group, safe="")
    code, _body = request(api, secret, "PUT", f"/proxies/{encoded}", {"name": nxt}, timeout=put_timeout)
    if code not in (200, 204):
        msg = f"切换失败（HTTP {code}）"
        if emit_output:
            print(msg, file=sys.stderr)
        return SwitchResult(code=1, kind="put_failed", switched=False, message=msg)

    _write_json_atomic_0600(cooldown_path, {"token": token, "epoch": now_ts, "group": group})
    if emit_output:
        if emit_stdout_kind:
            print("switched", flush=True)
        probe_note = ""
        if probed_delay is not None:
            probe_note = f" (probed {probed_delay}ms)" if probed_delay > 0 else " (probed)"
        print(f"🔀 proxy[{group}]: {current} -> {nxt}{probe_note}", file=sys.stderr)

    return SwitchResult(code=0, kind="switched", switched=True, switched_to=nxt)


def perform_switch(group: str | None = None, strategy: str = "selector_switch") -> int:
    result = switch_proxy(group=group, strategy=strategy, emit_output=True)
    return result.code


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--group", default=None, help="指定要切换的 Selector 策略组")
    parser.add_argument(
        "--strategy",
        default="selector_switch",
        choices=("selector_switch", "backoff_only"),
        help="代理策略（backoff_only 不触发节点切换）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        return perform_switch(group=args.group, strategy=args.strategy)
    except SystemExit as exc:
        if exc.code not in (0, None):
            message = exc.code if isinstance(exc.code, str) else "无法切换"
            print(message, file=sys.stderr)
            return 2
        return 0
    except ControllerRequestError as exc:
        # Never print URL, headers, or original exception text.
        print(f"无法切换: 本机 API 请求失败（{exc}）", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"无法切换: {exc.strerror or exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
