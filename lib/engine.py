#!/usr/bin/env python3
"""通用 CLI 网络容错与重试引擎（netretry）。

支持：
- 总墙钟预算（--budget）与单轮超时 + 进程组回收（--attempt-timeout + start_new_session + os.killpg）
- Retry-After / X-RateLimit-Reset 解析与 429 / 5xx 指数退避
- proxy_strategy: selector_switch | backoff_only（backoff_only 不触发 Stash 切组）
- 防重入递归（NET_RETRY_ACTIVE=1 与 GITHUB_SWITCH_ACTIVE=1）
- --json-result <path|-> 输出脱敏结构化摘要
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Mapping
import uuid

LIB_DIR = Path(__file__).resolve().parent
ROOT_DIR = LIB_DIR.parent
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))

from catalog import DEFAULT_BACKOFF_PROFILE, ServiceProfile, ServiceRegistry, default_registry
import diagnostics
import policy
import switch_github

TZ_SHANGHAI = datetime.timezone(datetime.timedelta(hours=8))
_MAX_BACKOFF_SEC = 60.0
_MAX_POST_SWITCH_DELAY_SEC = 2.4
_HARD_ATTEMPT_CAP = 8


def _iso_shanghai(epoch: float | None = None) -> str:
    dt = (
        datetime.datetime.now(TZ_SHANGHAI)
        if epoch is None
        else datetime.datetime.fromtimestamp(epoch, TZ_SHANGHAI)
    )
    return dt.isoformat(timespec="seconds")


def _remaining_budget(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return deadline - time.monotonic()


def _read_tail(path: str, limit: int = 65536) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            data = handle.read(limit)
    except OSError:
        return ""
    return data.decode("utf-8", "replace")


def _resolve_log_dir(env: Mapping[str, str]) -> Path:
    configured = (env.get("NETRETRY_LOG_DIR") or env.get("GITHUB_SWITCH_LOG_DIR") or "").strip()
    if configured:
        return Path(configured)
    state_cfg = (env.get("NETRETRY_STATE_DIR") or env.get("GITHUB_SWITCH_STATE_DIR") or "").strip()
    if state_cfg:
        return Path(state_cfg) / "logs"
    xdg_state = (env.get("XDG_STATE_HOME") or "").strip()
    base = Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state")
    return base / "netretry" / "logs"


def _activity_log(event: str, label: str, attempt: int, code: int, operation_id: str, env: Mapping[str, str]) -> None:
    log_dir = _resolve_log_dir(env)
    try:
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        now = datetime.datetime.now(TZ_SHANGHAI)
        target = log_dir / f"{now.strftime('%Y-%m')}.tsv"
        line = f"{now.strftime('%Y-%m-%dT%H:%M:%S+08:00')}\t{event}\t{label}\t{attempt}\t{code}\t{os.getpid()}\t{operation_id}\n"
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as stream:
            stream.write(line)
    except OSError:
        pass


def _kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return


def _force_kill_process_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        return


def _run_attempt_subprocess(
    command: list[str],
    *,
    stderr_path: str,
    env: dict[str, str],
    timeout: float | None,
) -> tuple[int, bool, float, str]:
    """执行单轮子命令，独立进程组；超时后回收整个进程组。"""
    started = time.monotonic()
    wall_started = _iso_shanghai()
    try:
        proc = subprocess.Popen(
            command,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )
    except FileNotFoundError:
        print(f"netretry: 找不到 {command[0]}", file=sys.stderr)
        return 127, False, time.monotonic() - started, wall_started
    except OSError as exc:
        print(f"netretry: 无法执行 {command[0]}: {exc.strerror or exc}", file=sys.stderr)
        return 127, False, time.monotonic() - started, wall_started

    assert proc.stderr is not None

    def _pump_stderr() -> None:
        try:
            with open(stderr_path, "wb") as handle:
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    handle.write(chunk)
                    handle.flush()
                    try:
                        os.write(2, chunk)
                    except OSError:
                        pass
        except OSError:
            pass
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass

    reader = threading.Thread(target=_pump_stderr, daemon=True)
    reader.start()

    timed_out = False
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc.pid)
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            _force_kill_process_group(proc.pid)
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        code = 124
    except KeyboardInterrupt:
        _kill_process_group(proc.pid)
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            _force_kill_process_group(proc.pid)
            proc.wait()
        raise
    finally:
        reader.join(timeout=1.0)

    if not timed_out and code < 0:
        code = 128 + (-code)
    return code, timed_out, time.monotonic() - started, wall_started


def _compute_backoff(attempt: int, base_delay: float, retry_after: float | None) -> float:
    exp = min(_MAX_BACKOFF_SEC, max(0.0, base_delay) * (2 ** max(0, attempt - 1)))
    if retry_after is not None:
        return max(retry_after, exp)
    return exp


def _compute_post_switch_delay(attempt: int, post_switch_delay: float) -> float:
    base = max(0.0, float(post_switch_delay))
    if base == 0.0:
        return 0.0
    exp = min(max(0, attempt - 1), 3)
    return min(_MAX_POST_SWITCH_DELAY_SEC, base * (2 ** exp))


def _parse_float(value: str | None, default: float, low: float, high: float) -> float:
    if value is None or not str(value).strip():
        return default
    try:
        parsed = float(value)
    except ValueError:
        return default
    if parsed < low:
        return low
    if parsed > high:
        return high
    return parsed


@dataclass
class RunResult:
    operation_id: str
    service: str
    proxy_strategy: str
    stop_reason: str
    classification: str
    exit_code: int
    attempts: int
    switches: int
    retry_not_before: str | None
    diagnostic_file: str | None
    elapsed: float

    def to_dict(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "service": self.service,
            "proxy_strategy": self.proxy_strategy,
            "stop_reason": self.stop_reason,
            "classification": self.classification,
            "exit_code": self.exit_code,
            "attempts": self.attempts,
            "switches": self.switches,
            "retry_not_before": self.retry_not_before,
            "diagnostic_file": self.diagnostic_file,
            "elapsed": round(self.elapsed, 4),
        }


def _resolve_tool_name(command: list[str]) -> str:
    if not command:
        return ""
    return Path(command[0]).name


def _resolve_real_executable(command: list[str], env: Mapping[str, str]) -> str:
    if not command:
        return ""
    first = command[0]
    if "/" in first:
        return first
    found = shutil.which(first, path=env.get("PATH"))
    return found or first


def execute(
    command: list[str],
    *,
    service: str | None = None,
    budget: float | None = None,
    attempts: int | None = None,
    attempt_timeout: float | None = None,
    base_delay: float | None = None,
    registry: ServiceRegistry | None = None,
    env: Mapping[str, str] | None = None,
) -> RunResult:
    started_all = time.monotonic()
    operation_id = uuid.uuid4().hex
    source_env = dict(os.environ if env is None else env)
    reg = registry if registry is not None else default_registry(env=source_env)

    if not command:
        return RunResult(
            operation_id=operation_id,
            service=service or "none",
            proxy_strategy="backoff_only",
            stop_reason="no_command",
            classification="other",
            exit_code=2,
            attempts=0,
            switches=0,
            retry_not_before=None,
            diagnostic_file=None,
            elapsed=time.monotonic() - started_all,
        )

    deadline = (started_all + budget) if (budget is not None and budget > 0) else None
    max_tries = (
        policy.clamp_int(str(attempts), 5, 1, _HARD_ATTEMPT_CAP)
        if attempts is not None
        else policy.clamp_int(source_env.get("MAX_TRIES"), 5, 1, _HARD_ATTEMPT_CAP)
    )
    post_switch_delay = _parse_float(source_env.get("POST_SWITCH_DELAY"), 0.3, 0.0, 5.0)
    eff_base_delay = (
        max(0.0, float(base_delay))
        if base_delay is not None
        else _parse_float(source_env.get("NETRETRY_BASE_DELAY"), 0.5, 0.0, 30.0)
    )
    extra_left = policy.clamp_int(source_env.get("NON_IDEMPOTENT_EXTRA_TRIES"), 1, 0, 1)

    # 防重入嵌套：兼容 GITHUB_SWITCH_ACTIVE=1 与 NET_RETRY_ACTIVE=1
    if source_env.get("NET_RETRY_ACTIVE") == "1" or source_env.get("GITHUB_SWITCH_ACTIVE") == "1":
        child_env = dict(source_env)
        child_env["NET_RETRY_ACTIVE"] = "1"
        child_env["GITHUB_SWITCH_ACTIVE"] = "1"
        with tempfile.NamedTemporaryFile(prefix="netretry-", delete=False) as tmp:
            err_path = tmp.name
        try:
            eff_timeout = _effective_attempt_timeout(attempt_timeout, deadline)
            code, timed_out, _el, _ws = _run_attempt_subprocess(
                command, stderr_path=err_path, env=child_env, timeout=eff_timeout
            )
            return RunResult(
                operation_id=operation_id,
                service=service or "none",
                proxy_strategy="backoff_only",
                stop_reason="reentry_passthrough",
                classification="success" if code == 0 else ("timeout" if timed_out else "other"),
                exit_code=code,
                attempts=1,
                switches=0,
                retry_not_before=None,
                diagnostic_file=None,
                elapsed=time.monotonic() - started_all,
            )
        finally:
            try:
                os.unlink(err_path)
            except OSError:
                pass

    tool = _resolve_tool_name(command)
    real_exec = _resolve_real_executable(command, source_env)
    try:
        profile, decision = reg.classify_command(
            tool,
            command[1:],
            service=service,
            real=real_exec,
            env=source_env,
        )
    except KeyError as exc:
        print(str(exc), file=sys.stderr)
        return RunResult(
            operation_id=operation_id,
            service=service or "unknown",
            proxy_strategy="backoff_only",
            stop_reason="unknown_service",
            classification="other",
            exit_code=2,
            attempts=0,
            switches=0,
            retry_not_before=None,
            diagnostic_file=None,
            elapsed=time.monotonic() - started_all,
        )

    child_env = dict(source_env)
    child_env["NET_RETRY_ACTIVE"] = "1"
    child_env["GITHUB_SWITCH_ACTIVE"] = "1"
    child_env["GITHUB_SWITCH_DIAGNOSTIC_ID"] = operation_id
    if not child_env.get("GITHUB_SWITCH_TOKEN"):
        child_env["GITHUB_SWITCH_TOKEN"] = uuid.uuid4().hex

    # passthrough（例如本地 git status）：直接执行一次，不重试也不切节点。
    if decision.action != "retry":
        with tempfile.NamedTemporaryFile(prefix="netretry-", delete=False) as tmp:
            err_path = tmp.name
        try:
            eff_timeout = _effective_attempt_timeout(attempt_timeout, deadline)
            code, timed_out, _el, _ws = _run_attempt_subprocess(
                command, stderr_path=err_path, env=child_env, timeout=eff_timeout
            )
            return RunResult(
                operation_id=operation_id,
                service="none",
                proxy_strategy="backoff_only",
                stop_reason="passthrough",
                classification="success" if code == 0 else ("timeout" if timed_out else "other"),
                exit_code=code,
                attempts=1,
                switches=0,
                retry_not_before=None,
                diagnostic_file=None,
                elapsed=time.monotonic() - started_all,
            )
        finally:
            try:
                os.unlink(err_path)
            except OSError:
                pass

    active_profile: ServiceProfile = profile if profile is not None else DEFAULT_BACKOFF_PROFILE
    service_name = active_profile.name
    proxy_strategy = active_profile.proxy_strategy
    mode = decision.mode
    dest = decision.dest
    label = f"netretry:{service_name}"

    attempt = 1
    switches = 0
    last_switched_node = ""
    last_code = 1
    last_classification = "other"
    last_diagnostic_file: str | None = None
    retry_not_before: str | None = None

    while attempt <= _HARD_ATTEMPT_CAP:
        rem = _remaining_budget(deadline)
        if rem is not None and rem <= 0:
            _activity_log("budget_exhausted", label, attempt, last_code, operation_id, child_env)
            return RunResult(
                operation_id=operation_id,
                service=service_name,
                proxy_strategy=proxy_strategy,
                stop_reason="budget_exhausted",
                classification=last_classification,
                exit_code=last_code,
                attempts=attempt - 1,
                switches=switches,
                retry_not_before=retry_not_before,
                diagnostic_file=last_diagnostic_file,
                elapsed=time.monotonic() - started_all,
            )

        child_env["GITHUB_SWITCH_ATTEMPT"] = str(attempt)
        child_env["GITHUB_SWITCH_LABEL"] = label
        eff_timeout = _effective_attempt_timeout(attempt_timeout, deadline)

        with tempfile.NamedTemporaryFile(prefix="netretry-", delete=False) as tmp:
            err_path = tmp.name
        try:
            code, timed_out, attempt_elapsed, wall_started = _run_attempt_subprocess(
                command, stderr_path=err_path, env=child_env, timeout=eff_timeout
            )
            last_code = code

            # diagnostics.record 从 os.environ 读取 ID 与 attempt，因此用临时上下文同步环境变量。
            diag_file = _record_diagnostic(
                err_path,
                code,
                wall_started,
                attempt_elapsed,
                operation_id=operation_id,
                attempt=attempt,
                log_dir=child_env.get("NETRETRY_LOG_DIR") or child_env.get("GITHUB_SWITCH_LOG_DIR"),
                state_dir=child_env.get("NETRETRY_STATE_DIR") or child_env.get("GITHUB_SWITCH_STATE_DIR"),
                profile=active_profile,
                classification_override="timeout" if timed_out else None,
            )
            if diag_file:
                last_diagnostic_file = diag_file

            if code == 0:
                _activity_log("success", label, attempt, 0, operation_id, child_env)
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason="success",
                    classification="success",
                    exit_code=0,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=None,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )

            stderr_text = _read_tail(err_path)
        finally:
            try:
                os.unlink(err_path)
            except OSError:
                pass

        if timed_out:
            last_classification = "timeout"
            rem_after = _remaining_budget(deadline)
            if rem_after is not None and rem_after <= 0:
                _activity_log("budget_exhausted", label, attempt, code, operation_id, child_env)
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason="budget_exhausted",
                    classification="timeout",
                    exit_code=code,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=retry_not_before,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )
            classification = "network_preconnect"
        else:
            classification = policy.classify_failure(
                stderr_text,
                extra_transient_patterns=active_profile.extra_transient_patterns,
                extra_deterministic_patterns=active_profile.extra_deterministic_patterns,
            )
            last_classification = classification

        retry_after = policy.parse_retry_after(stderr_text)
        clone_blocked = bool(mode == "clone" and dest and dest != "-" and os.path.exists(dest))

        # 429 / Rate Limit：不切换 Stash 节点，遵循 Retry-After / X-RateLimit-Reset 或指数退避。
        if classification == "ratelimit":
            _activity_log("ratelimit", label, attempt, code, operation_id, child_env)
            can_retry = attempt < max_tries and attempt < _HARD_ATTEMPT_CAP and (
                mode == "idempotent"
                or (mode == "clone" and not clone_blocked)
                or (mode == "preconnect" and extra_left > 0)
            )
            wait_sec = _compute_backoff(attempt, eff_base_delay, retry_after)
            retry_not_before = _iso_shanghai(time.time() + wait_sec)
            if not can_retry:
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason="rate_limited",
                    classification="ratelimit",
                    exit_code=code,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=retry_not_before,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )
            rem_before_sleep = _remaining_budget(deadline)
            if rem_before_sleep is not None and wait_sec > rem_before_sleep:
                _activity_log("budget_exhausted", label, attempt, code, operation_id, child_env)
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason="budget_exhausted",
                    classification="ratelimit",
                    exit_code=code,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=retry_not_before,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )
            if deadline is None and wait_sec > _MAX_BACKOFF_SEC:
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason="rate_limited",
                    classification="ratelimit",
                    exit_code=code,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=retry_not_before,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )
            if wait_sec > 0:
                time.sleep(wait_sec)
            if mode == "preconnect" and extra_left > 0:
                extra_left -= 1
            attempt += 1
            continue

        plan = policy.failure_plan(
            mode=mode,
            kind=classification,
            attempt=attempt,
            max_tries=max_tries,
            extra_left=extra_left,
            clone_blocked=clone_blocked,
        )

        if plan["outcome"] == "non_network":
            stop_reason = classification if classification in ("auth", "client_error") else "non_network"
            event = "auth_failure" if classification == "auth" else "non_network_failure"
            _activity_log(event, label, attempt, code, operation_id, child_env)
            return RunResult(
                operation_id=operation_id,
                service=service_name,
                proxy_strategy=proxy_strategy,
                stop_reason=stop_reason,
                classification=last_classification,
                exit_code=code,
                attempts=attempt,
                switches=switches,
                retry_not_before=None,
                diagnostic_file=last_diagnostic_file,
                elapsed=time.monotonic() - started_all,
            )

        _activity_log("network_failure", label, attempt, code, operation_id, child_env)

        # 按 proxy_strategy 决定是否触发 Stash 切组；backoff_only 绝不触发 Stash 切换。
        if plan["switch"] and proxy_strategy == "selector_switch":
            rem_switch = _remaining_budget(deadline)
            if rem_switch is not None and rem_switch <= 0:
                _activity_log("budget_exhausted", label, attempt, code, operation_id, child_env)
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason="budget_exhausted",
                    classification=last_classification,
                    exit_code=code,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=retry_not_before,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )
            group = active_profile.resolve_proxy_group(child_env)
            sw_result = switch_github.switch_proxy(
                group=group,
                strategy=proxy_strategy,
                env=child_env,
                timeout=rem_switch,
                emit_output=True,
                emit_stdout_kind=False,
            )
            if sw_result.code != 0:
                _activity_log("switch_failed_stop", label, attempt, code, operation_id, child_env)
                stop = "budget_exhausted" if sw_result.kind == "budget_exhausted" else "switch_failed"
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason=stop,
                    classification=last_classification,
                    exit_code=code,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=retry_not_before,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )
            if sw_result.switched:
                switches += 1
                last_switched_node = sw_result.switched_to
                _activity_log("switch_success", label, attempt, 0, operation_id, child_env)
            elif sw_result.kind == "cooldown":
                _activity_log("switch_cooldown", label, attempt, 0, operation_id, child_env)
            elif sw_result.kind == "single":
                _activity_log("switch_single", label, attempt, 0, operation_id, child_env)
        elif not plan["switch"] and proxy_strategy == "selector_switch" and last_switched_node:
            switch_github.mark_node_failed(last_switched_node, env=child_env)
            last_switched_node = ""

        if not plan["replay"]:
            stop_reason = "no_replay" if plan["outcome"] == "no_replay" else "exhausted"
            event = "replay_skipped" if stop_reason == "no_replay" else "exhausted"
            _activity_log(event, label, attempt, code, operation_id, child_env)
            return RunResult(
                operation_id=operation_id,
                service=service_name,
                proxy_strategy=proxy_strategy,
                stop_reason=stop_reason,
                classification=last_classification,
                exit_code=code,
                attempts=attempt,
                switches=switches,
                retry_not_before=retry_not_before,
                diagnostic_file=last_diagnostic_file,
                elapsed=time.monotonic() - started_all,
            )

        # 决定下一次尝试前的退避等待时间。
        if proxy_strategy == "backoff_only" or policy.is_http_5xx(stderr_text) or retry_after is not None:
            wait_sec = _compute_backoff(attempt, eff_base_delay, retry_after)
        else:
            wait_sec = _compute_post_switch_delay(attempt, post_switch_delay)

        if wait_sec > 0:
            rem_sleep = _remaining_budget(deadline)
            if rem_sleep is not None and wait_sec > rem_sleep:
                retry_not_before = _iso_shanghai(time.time() + wait_sec)
                _activity_log("budget_exhausted", label, attempt, code, operation_id, child_env)
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason="budget_exhausted",
                    classification=last_classification,
                    exit_code=code,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=retry_not_before,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )
            if deadline is None and wait_sec > _MAX_BACKOFF_SEC:
                retry_not_before = _iso_shanghai(time.time() + wait_sec)
                _activity_log("exhausted", label, attempt, code, operation_id, child_env)
                return RunResult(
                    operation_id=operation_id,
                    service=service_name,
                    proxy_strategy=proxy_strategy,
                    stop_reason="rate_limited",
                    classification=last_classification,
                    exit_code=code,
                    attempts=attempt,
                    switches=switches,
                    retry_not_before=retry_not_before,
                    diagnostic_file=last_diagnostic_file,
                    elapsed=time.monotonic() - started_all,
                )
            time.sleep(wait_sec)

        if mode == "preconnect" and extra_left > 0:
            extra_left -= 1
        attempt += 1

    _activity_log("exhausted", label, attempt, last_code, operation_id, child_env)
    return RunResult(
        operation_id=operation_id,
        service=service_name,
        proxy_strategy=proxy_strategy,
        stop_reason="exhausted",
        classification=last_classification,
        exit_code=last_code,
        attempts=attempt - 1,
        switches=switches,
        retry_not_before=retry_not_before,
        diagnostic_file=last_diagnostic_file,
        elapsed=time.monotonic() - started_all,
    )


def _effective_attempt_timeout(attempt_timeout: float | None, deadline: float | None) -> float | None:
    rem = _remaining_budget(deadline)
    if attempt_timeout is not None and rem is not None:
        return max(0.01, min(float(attempt_timeout), rem))
    if attempt_timeout is not None:
        return max(0.01, float(attempt_timeout))
    if rem is not None:
        return max(0.01, rem)
    return None


def _record_diagnostic(
    stderr_path: str,
    code: int,
    started_at: str,
    elapsed: float,
    *,
    operation_id: str,
    attempt: int,
    log_dir: str | None,
    state_dir: str | None = None,
    profile: ServiceProfile,
    classification_override: str | None = None,
) -> str | None:
    saved = {
        key: os.environ.get(key)
        for key in (
            "GITHUB_SWITCH_DIAGNOSTIC_ID",
            "GITHUB_SWITCH_ATTEMPT",
            "GITHUB_SWITCH_LOG_DIR",
            "NETRETRY_LOG_DIR",
            "GITHUB_SWITCH_STATE_DIR",
            "NETRETRY_STATE_DIR",
        )
    }
    try:
        os.environ["GITHUB_SWITCH_DIAGNOSTIC_ID"] = operation_id
        os.environ["GITHUB_SWITCH_ATTEMPT"] = str(attempt)
        if log_dir:
            os.environ["NETRETRY_LOG_DIR"] = log_dir
            os.environ["GITHUB_SWITCH_LOG_DIR"] = log_dir
        else:
            os.environ.pop("NETRETRY_LOG_DIR", None)
            os.environ.pop("GITHUB_SWITCH_LOG_DIR", None)
        if state_dir:
            os.environ["NETRETRY_STATE_DIR"] = state_dir
            os.environ["GITHUB_SWITCH_STATE_DIR"] = state_dir
        else:
            os.environ.pop("NETRETRY_STATE_DIR", None)
            os.environ.pop("GITHUB_SWITCH_STATE_DIR", None)
        return diagnostics.record(
            stderr_path,
            code,
            started_at,
            elapsed,
            extra_transient_patterns=profile.extra_transient_patterns,
            extra_deterministic_patterns=profile.extra_deterministic_patterns,
            classification_override=classification_override,
        )
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _write_json_result(target: str, result: RunResult) -> None:
    payload = json.dumps(result.to_dict(), ensure_ascii=False) + "\n"
    if target == "-":
        sys.stdout.write(payload)
        sys.stdout.flush()
        return
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(payload)
    os.replace(tmp_path, path)


def _parse_run_args(argv: list[str]) -> tuple[dict[str, object], list[str]]:
    opts: dict[str, object] = {
        "service": None,
        "budget": None,
        "attempts": None,
        "attempt_timeout": None,
        "base_delay": None,
        "json_result": None,
    }
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            cmd = argv[i + 1 :]
            _validate_run_opts(opts)
            return opts, cmd
        if arg in ("-h", "--help"):
            _print_usage()
            raise SystemExit(0)
        if arg == "--service" and i + 1 < len(argv):
            opts["service"] = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--service="):
            opts["service"] = arg.split("=", 1)[1]
            i += 1
            continue
        if arg == "--budget" and i + 1 < len(argv):
            opts["budget"] = float(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--budget="):
            opts["budget"] = float(arg.split("=", 1)[1])
            i += 1
            continue
        if arg == "--attempts" and i + 1 < len(argv):
            opts["attempts"] = int(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--attempts="):
            opts["attempts"] = int(arg.split("=", 1)[1])
            i += 1
            continue
        if arg == "--attempt-timeout" and i + 1 < len(argv):
            opts["attempt_timeout"] = float(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--attempt-timeout="):
            opts["attempt_timeout"] = float(arg.split("=", 1)[1])
            i += 1
            continue
        if arg == "--base-delay" and i + 1 < len(argv):
            opts["base_delay"] = float(argv[i + 1])
            i += 2
            continue
        if arg.startswith("--base-delay="):
            opts["base_delay"] = float(arg.split("=", 1)[1])
            i += 1
            continue
        if arg == "--json-result" and i + 1 < len(argv):
            opts["json_result"] = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--json-result="):
            opts["json_result"] = arg.split("=", 1)[1]
            i += 1
            continue
        if arg.startswith("-"):
            raise ValueError(f"未知选项: {arg}")
        _validate_run_opts(opts)
        return opts, argv[i:]
    _validate_run_opts(opts)
    return opts, []


def _validate_run_opts(opts: dict[str, object]) -> None:
    budget = opts["budget"]
    if isinstance(budget, float) and (not math.isfinite(budget) or budget <= 0):
        raise ValueError("--budget 必须大于 0")
    attempt_timeout = opts["attempt_timeout"]
    if isinstance(attempt_timeout, float) and (not math.isfinite(attempt_timeout) or attempt_timeout <= 0):
        raise ValueError("--attempt-timeout 必须大于 0")
    attempts = opts["attempts"]
    if isinstance(attempts, int) and attempts <= 0:
        raise ValueError("--attempts 必须大于 0")
    base_delay = opts["base_delay"]
    if isinstance(base_delay, float) and (not math.isfinite(base_delay) or base_delay < 0):
        raise ValueError("--base-delay 不能为负数")


def _print_usage() -> None:
    sys.stdout.write(
        "用法:\n"
        "  netretry run [--service <name>] [--budget <sec>] [--attempts <N>] "
        "[--attempt-timeout <sec>] [--base-delay <sec>] [--json-result <path|->] -- <cmd...>\n"
        "  netretry catalog list [--json]\n"
        "  netretry status\n"
    )


def _cmd_catalog(argv: list[str]) -> int:
    if not argv or argv[0] != "list":
        print("用法: netretry catalog list [--json]", file=sys.stderr)
        return 2
    as_json = "--json" in argv[1:]
    reg = default_registry(env=os.environ)
    profiles = reg.list_profiles()
    if as_json:
        sys.stdout.write(json.dumps([p.to_dict() for p in profiles], ensure_ascii=False, indent=2) + "\n")
        return 0
    for profile in profiles:
        hosts = ", ".join(profile.hosts) if profile.hosts else "*"
        group = profile.resolve_proxy_group(os.environ) or "-"
        sys.stdout.write(
            f"{profile.name}\tstrategy={profile.proxy_strategy}\tgroup={group}\tprobe={profile.probe_strategy}\thosts={hosts}\n"
        )
    return 0


def _cmd_status(argv: list[str]) -> int:
    if argv:
        print("用法: netretry status", file=sys.stderr)
        return 2
    status_bin = ROOT_DIR / "bin" / "netretry-status"
    if not status_bin.exists():
        status_bin = ROOT_DIR / "bin" / "github-switch-status"
    if not status_bin.exists():
        print("找不到 netretry-status", file=sys.stderr)
        return 1
    completed = subprocess.run([sys.executable, str(status_bin)], check=False)
    return completed.returncode


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        _print_usage()
        return 0
    sub = args[0]
    if sub == "catalog":
        return _cmd_catalog(args[1:])
    if sub == "status":
        return _cmd_status(args[1:])
    if sub == "run":
        try:
            opts, command = _parse_run_args(args[1:])
        except ValueError as exc:
            print(f"netretry: {exc}", file=sys.stderr)
            return 2
        if not command:
            print("netretry run: 缺少待执行命令", file=sys.stderr)
            return 2
        result = execute(
            command,
            service=opts["service"],  # type: ignore[arg-type]
            budget=opts["budget"],  # type: ignore[arg-type]
            attempts=opts["attempts"],  # type: ignore[arg-type]
            attempt_timeout=opts["attempt_timeout"],  # type: ignore[arg-type]
            base_delay=opts["base_delay"],  # type: ignore[arg-type]
        )
        json_target = opts["json_result"]
        if isinstance(json_target, str) and json_target:
            _write_json_result(json_target, result)
        return result.exit_code
    print(f"netretry: 未知子命令 {sub}", file=sys.stderr)
    _print_usage()
    return 2


if __name__ == "__main__":
    sys.exit(main())
