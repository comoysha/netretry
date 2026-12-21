"""Private per-attempt metadata. No raw output, URLs, arguments or node names."""
from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import uuid

_LIB_DIR = str(Path(__file__).resolve().parent)
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import policy

TZ_SHANGHAI = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_MAX_AGE_DAYS = 7
DEFAULT_MAX_FILES = 2000
DEFAULT_KEEP_MONTHS = 6
DEFAULT_PRUNE_INTERVAL_SEC = 21600
_TSV_NAME_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])\.tsv$")


def _default_state_dir() -> Path:
    configured = (
        os.environ.get("NETRETRY_STATE_DIR")
        or os.environ.get("GITHUB_SWITCH_STATE_DIR")
        or ""
    ).strip()
    if configured:
        return Path(configured)
    xdg_state = (os.environ.get("XDG_STATE_HOME") or "").strip()
    base = Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state")
    return base / "netretry"


def _explicit_log_dir() -> str:
    return (
        os.environ.get("NETRETRY_LOG_DIR")
        or os.environ.get("GITHUB_SWITCH_LOG_DIR")
        or ""
    ).strip()


def _default_log_dir() -> Path:
    configured = _explicit_log_dir()
    if configured:
        return Path(configured)
    return _default_state_dir() / "logs"


def _default_diag_dir(log_root: Path, *, explicit_log_root: bool) -> Path:
    if explicit_log_root or _explicit_log_dir():
        return log_root / "diagnostics"
    return _default_state_dir() / "diagnostics"


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, value)


def _is_real_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def _unlink_entries(paths: list[str], *, dry_run: bool) -> tuple[int, int]:
    if dry_run:
        return len(paths), 0
    removed = 0
    failed = 0
    for path in paths:
        try:
            os.unlink(path)
            removed += 1
        except FileNotFoundError:
            # Tolerate concurrent deletion by another wrapper process.
            pass
        except OSError:
            failed += 1
    return removed, failed


def _prune_diagnostics_dir(
    diag_dir: Path,
    *,
    max_age_days: float,
    max_files: int,
    dry_run: bool,
    now_ts: float,
) -> tuple[int, int]:
    if not _is_real_dir(diag_dir):
        return 0, 0
    age_cutoff = now_ts - max_age_days * 86400.0
    to_delete: list[str] = []
    kept: list[tuple[float, str, str]] = []
    try:
        with os.scandir(diag_dir) as entries:
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_mtime < age_cutoff:
                    to_delete.append(entry.path)
                else:
                    kept.append((st.st_mtime, entry.name, entry.path))
    except OSError:
        return 0, 0

    if len(kept) > max_files:
        kept.sort(key=lambda item: (item[0], item[1]))
        excess = len(kept) - max_files
        to_delete.extend(item[2] for item in kept[:excess])
        kept = kept[excess:]

    removed, failed = _unlink_entries(to_delete, dry_run=dry_run)
    return removed, len(kept) + failed


def _prune_monthly_tsv(
    log_path: Path,
    *,
    keep_months: int,
    dry_run: bool,
    now_ts: float,
) -> tuple[int, int]:
    if not _is_real_dir(log_path):
        return 0, 0
    now_dt = datetime.datetime.fromtimestamp(now_ts, TZ_SHANGHAI)
    current_month_idx = now_dt.year * 12 + (now_dt.month - 1)
    min_kept_idx = None if keep_months <= 0 else current_month_idx - (keep_months - 1)
    to_delete: list[str] = []
    kept_count = 0
    try:
        with os.scandir(log_path) as entries:
            for entry in entries:
                match = _TSV_NAME_RE.fullmatch(entry.name)
                if match is None:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                file_idx = int(match.group(1)) * 12 + (int(match.group(2)) - 1)
                if min_kept_idx is None or file_idx < min_kept_idx:
                    to_delete.append(entry.path)
                else:
                    kept_count += 1
    except OSError:
        return 0, 0

    removed, failed = _unlink_entries(to_delete, dry_run=dry_run)
    return removed, kept_count + failed


def prune(
    log_dir: str | os.PathLike[str] | None = None,
    *,
    max_age_days: float | None = None,
    max_files: int | None = None,
    keep_months: int | None = None,
    dry_run: bool = False,
) -> dict[str, int | bool | str]:
    """Prune expired diagnostic JSON files and historical monthly TSV logs."""
    explicit = log_dir is not None
    log_path = Path(log_dir) if log_dir is not None else _default_log_dir()
    diag_dir = _default_diag_dir(log_path, explicit_log_root=explicit)
    result: dict[str, int | bool | str] = {
        "log_dir": str(log_path),
        "dry_run": bool(dry_run),
        "diagnostics_removed": 0,
        "diagnostics_remaining": 0,
        "tsv_removed": 0,
        "tsv_remaining": 0,
    }
    try:
        if not _is_real_dir(log_path) and not _is_real_dir(diag_dir):
            return result
        eff_max_days = (
            float(_env_int("GITHUB_SWITCH_DIAGNOSTICS_MAX_DAYS", DEFAULT_MAX_AGE_DAYS))
            if max_age_days is None
            else max(0.0, float(max_age_days))
        )
        eff_max_files = (
            _env_int("GITHUB_SWITCH_DIAGNOSTICS_MAX_FILES", DEFAULT_MAX_FILES)
            if max_files is None
            else max(0, int(max_files))
        )
        eff_keep_months = (
            _env_int("GITHUB_SWITCH_TSV_KEEP_MONTHS", DEFAULT_KEEP_MONTHS)
            if keep_months is None
            else max(0, int(keep_months))
        )
        now_ts = time.time()
        diag_removed, diag_remaining = _prune_diagnostics_dir(
            diag_dir,
            max_age_days=eff_max_days,
            max_files=eff_max_files,
            dry_run=dry_run,
            now_ts=now_ts,
        )
        tsv_removed, tsv_remaining = _prune_monthly_tsv(
            log_path,
            keep_months=eff_keep_months,
            dry_run=dry_run,
            now_ts=now_ts,
        )
        result["diagnostics_removed"] = diag_removed
        result["diagnostics_remaining"] = diag_remaining
        result["tsv_removed"] = tsv_removed
        result["tsv_remaining"] = tsv_remaining
    except (OSError, ValueError):
        pass
    return result


def _touch_prune_marker(marker: Path, now_ts: float) -> None:
    tmp_path = marker.parent / f".last_prune.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    fd: int | None = None
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = None
            stream.write(f"{now_ts:.6f}\n")
        os.utime(tmp_path, (now_ts, now_ts))
        os.replace(tmp_path, marker)
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _maybe_prune(log_dir: Path, diag_dir: Path) -> None:
    try:
        interval = _env_int("GITHUB_SWITCH_DIAGNOSTICS_PRUNE_INTERVAL_SEC", DEFAULT_PRUNE_INTERVAL_SEC)
        marker = diag_dir / ".last_prune"
        now_ts = time.time()
        if interval > 0:
            try:
                st = os.lstat(marker)
            except OSError:
                st = None
            if st is not None and stat.S_ISREG(st.st_mode) and (now_ts - st.st_mtime) < interval:
                return
        # Update marker before scanning so concurrent wrapper processes skip duplicate work.
        _touch_prune_marker(marker, now_ts)
        prune(log_dir) if diag_dir == log_dir / "diagnostics" else prune(None)
    except Exception:
        return


def summarize(
    text: str,
    *,
    extra_transient_patterns: tuple[str, ...] = (),
    extra_deterministic_patterns: tuple[str, ...] = (),
) -> dict:
    # Extract numeric protocol/error codes, never arbitrary remote message content.
    return {
        "classification": policy.classify_failure(
            text,
            extra_transient_patterns=extra_transient_patterns,
            extra_deterministic_patterns=extra_deterministic_patterns,
        ),
        "curl_codes": sorted(set(re.findall(r"\bcurl (\d{1,3})\b", text, re.I))),
        "http_codes": sorted(
            {
                code
                for pair in re.findall(
                    r"\bHTTP(?:/\d+(?:\.\d+)?)?\s+(\d{3})\b|returned error:\s*(\d{3})\b",
                    text,
                    re.I,
                )
                for code in pair
                if code
            }
        ),
    }


def record(
    stderr_path: str,
    code: int,
    started_at: str,
    elapsed: float,
    *,
    extra_transient_patterns: tuple[str, ...] = (),
    extra_deterministic_patterns: tuple[str, ...] = (),
    classification_override: str | None = None,
) -> str | None:
    operation = os.environ.get("GITHUB_SWITCH_DIAGNOSTIC_ID", "")
    if not re.fullmatch(r"[a-f0-9]{32}", operation):
        return None
    try:
        with open(stderr_path, "rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 65536))
            error = stream.read(65536).decode("utf-8", "replace")
        log_root = _default_log_dir()
        directory = _default_diag_dir(log_root, explicit_log_root=False)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        attempt = int(os.environ.get("GITHUB_SWITCH_ATTEMPT", "0"))
        payload = {
            "operation_id": operation,
            "attempt": attempt,
            "pid": os.getpid(),
            "started_at": started_at,
            "ended_at": datetime.datetime.now(TZ_SHANGHAI).isoformat(),
            "elapsed": elapsed,
            "exit_code": code,
            **summarize(
                error,
                extra_transient_patterns=extra_transient_patterns,
                extra_deterministic_patterns=extra_deterministic_patterns,
            ),
        }
        if code == 0:
            payload["classification"] = "success"
        elif classification_override:
            payload["classification"] = classification_override
        # Separate exclusive files survive interruption and avoid interleaved JSON writes.
        target = directory / f"{operation}-{attempt}.json"
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.write("\n")
        _maybe_prune(log_root, directory)
        return str(target)
    except (OSError, ValueError):
        return None  # Diagnostics must never break the caller.


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"value must be >= 0, got {parsed}")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage netretry diagnostics and logs.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    prune_parser = subparsers.add_parser("prune", help="Prune expired diagnostic JSON and monthly TSV files.")
    prune_parser.add_argument("--dry-run", action="store_true", help="Report counts without deleting files.")
    prune_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary.")
    prune_parser.add_argument("--log-dir", default=None, help="Override log directory path.")
    prune_parser.add_argument(
        "--max-days",
        type=_non_negative_int,
        default=None,
        help="Max age in days for diagnostic JSON files.",
    )
    prune_parser.add_argument(
        "--max-files",
        type=_non_negative_int,
        default=None,
        help="Max remaining diagnostic JSON files.",
    )
    prune_parser.add_argument(
        "--keep-months",
        type=_non_negative_int,
        default=None,
        help="Recent monthly TSV files to keep.",
    )

    args = parser.parse_args(argv)
    if args.command == "prune":
        stats = prune(
            args.log_dir,
            max_age_days=args.max_days,
            max_files=args.max_files,
            keep_months=args.keep_months,
            dry_run=args.dry_run,
        )
        if args.as_json:
            print(json.dumps(stats, ensure_ascii=False))
        else:
            prefix = "[dry-run] " if stats["dry_run"] else ""
            print(
                f"{prefix}log_dir={stats['log_dir']} "
                f"diagnostics_removed={stats['diagnostics_removed']} "
                f"diagnostics_remaining={stats['diagnostics_remaining']} "
                f"tsv_removed={stats['tsv_removed']} "
                f"tsv_remaining={stats['tsv_remaining']}"
            )
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
