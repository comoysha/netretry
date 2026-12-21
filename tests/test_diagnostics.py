"""Offline regressions for correlated diagnostics, pruning, and bounded switch locks."""
import datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import diagnostics


class DiagnosticTests(unittest.TestCase):
    def test_private_summary_survives_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            error = Path(tmp) / "stderr"
            operation = "a" * 32
            with patch.dict(os.environ, {"GITHUB_SWITCH_DIAGNOSTIC_ID": operation,
                    "GITHUB_SWITCH_ATTEMPT": "1", "GITHUB_SWITCH_LOG_DIR": tmp}):
                error.write_text("RPC failed; curl 92 HTTP/2 502 https://user:secret@host/private BUSINESS\nAuthorization: Bearer PRIVATE")
                diagnostics.record(str(error), 128, "2026-11-17T17:00:00+08:00", 1.5)
                os.environ["GITHUB_SWITCH_ATTEMPT"] = "2"
                error.write_text("")
                diagnostics.record(str(error), 0, "2026-11-17T17:00:02+08:00", 0.5)
            files = sorted((Path(tmp) / "diagnostics").glob("*.json"))
            self.assertEqual(len(files), 2)
            raw = files[0].read_text()
            data = json.loads(raw)
            self.assertEqual(data["curl_codes"], ["92"])
            self.assertEqual(data["http_codes"], ["502"])
            self.assertEqual(data["classification"], "network_transfer")
            self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
            self.assertTrue(data["ended_at"].endswith("+08:00"))
            self.assertFalse(any(value in raw for value in ("secret", "BUSINESS", "PRIVATE", "host")))
            self.assertEqual(json.loads(files[1].read_text())["classification"], "success")

    def test_log_failure_and_invalid_id_do_not_break_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            error = Path(tmp) / "error"
            error.write_text("RPC failed")
            with patch.dict(os.environ, {"GITHUB_SWITCH_DIAGNOSTIC_ID": "b" * 32,
                    "GITHUB_SWITCH_ATTEMPT": "1", "GITHUB_SWITCH_LOG_DIR": str(error)}):
                diagnostics.record(str(error), 1, "now", 0)
            with patch.dict(os.environ, {"GITHUB_SWITCH_DIAGNOSTIC_ID": "../../bad"}):
                diagnostics.record(str(error), 1, "now", 0)

    def test_status_reads_mixed_old_and_new_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "2026-11.tsv").write_text(
                "2026-11-17T17:00:00+08:00\tsuccess\tgit\t1\t0\n"
                "2026-11-17T17:00:01+08:00\tsuccess\tgit\t2\t0\t123\toperation\n"
                "2026-11-17T17:00:02+08:00\tswitch_failed_stop\tgit\t1\t128\t123\toperation\n")
            result = subprocess.run([sys.executable, str(ROOT / "bin/netretry-status")],
                env={**os.environ, "GITHUB_SWITCH_LOG_DIR": tmp}, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("一次就成功：1 次", result.stdout)
            self.assertIn("失败后重试成功：1 次", result.stdout)
            self.assertIn("切换失败后停止", result.stdout)
            compat = subprocess.run([sys.executable, str(ROOT / "bin/github-switch-status")],
                env={**os.environ, "NETRETRY_LOG_DIR": tmp}, capture_output=True, text=True)
            self.assertEqual(compat.returncode, 0, compat.stderr)
            self.assertEqual(compat.stdout, result.stdout)

    def test_switch_lock_wait_is_bounded_without_controller_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(Path(tmp) / "switch.lock", "a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                started = time.monotonic()
                result = subprocess.run([sys.executable, str(ROOT / "lib/switch_github.py")],
                    env={**os.environ, "STASH_API": "http://127.0.0.1:9", "STASH_API_SECRET": "fake",
                         "GITHUB_SWITCH_STATE_DIR": tmp}, capture_output=True, text=True, timeout=8)
                self.assertEqual(result.returncode, 124, result.stderr)
                self.assertIn("等待切换锁超时", result.stderr)
                self.assertLess(time.monotonic() - started, 7)

    @staticmethod
    def _write_dated_file(path: Path, mtime: float, content: str = "{}\n") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    @staticmethod
    def _month_label(offset_months: int) -> str:
        now = datetime.datetime.now(diagnostics.TZ_SHANGHAI)
        idx = now.year * 12 + (now.month - 1) + offset_months
        year, month0 = divmod(idx, 12)
        return f"{year:04d}-{month0 + 1:02d}"

    def test_prune_expires_old_json_and_preserves_window_and_non_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            diag_dir = root / "diagnostics"
            now = time.time()
            old = self._write_dated_file(diag_dir / "old-1.json", now - 8 * 86400)
            fresh = self._write_dated_file(diag_dir / "fresh-1.json", now - 2 * 86400)
            marker = self._write_dated_file(diag_dir / ".last_prune", now - 30 * 86400, "0\n")
            subdir = diag_dir / "nested.json"
            subdir.mkdir()

            stats = diagnostics.prune(root, max_age_days=7, max_files=2000, keep_months=6)
            self.assertEqual(stats["diagnostics_removed"], 1)
            self.assertEqual(stats["diagnostics_remaining"], 1)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(marker.exists())
            self.assertTrue(subdir.is_dir())

    def test_prune_caps_diagnostics_by_max_files_keeping_newest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            diag_dir = root / "diagnostics"
            now = time.time()
            created = []
            for idx in range(5):
                # All within max_age_days window, ordered oldest (0) -> newest (4).
                p = self._write_dated_file(diag_dir / f"item-{idx}.json", now - (500 - idx * 10))
                created.append(p)

            with patch.dict(os.environ, {"GITHUB_SWITCH_DIAGNOSTICS_MAX_FILES": "2"}):
                stats = diagnostics.prune(root)

            self.assertEqual(stats["diagnostics_removed"], 3)
            self.assertEqual(stats["diagnostics_remaining"], 2)
            self.assertFalse(any(p.exists() for p in created[:3]))
            self.assertTrue(all(p.exists() for p in created[3:]))

    def test_prune_removes_old_monthly_tsv_and_keeps_recent_and_non_monthly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recent = [root / f"{self._month_label(-offset)}.tsv" for offset in range(6)]
            expired = [root / f"{self._month_label(-offset)}.tsv" for offset in (6, 8, 15)]
            non_monthly = [
                root / "notes.tsv",
                root / "2026-13.tsv",
                root / "2026-00.tsv",
                root / "2026-01-01.tsv",
            ]
            for path in recent + expired + non_monthly:
                path.write_text("row\n", encoding="utf-8")

            with patch.dict(os.environ, {"GITHUB_SWITCH_TSV_KEEP_MONTHS": "6"}):
                stats = diagnostics.prune(root)

            self.assertEqual(stats["tsv_removed"], 3)
            self.assertEqual(stats["tsv_remaining"], 6)
            self.assertTrue(all(p.exists() for p in recent))
            self.assertFalse(any(p.exists() for p in expired))
            self.assertTrue(all(p.exists() for p in non_monthly))

    def test_prune_never_follows_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = Path(tmp)
            diag_dir = root / "diagnostics"
            diag_dir.mkdir()
            outside_root = Path(outside)
            outside_json = self._write_dated_file(outside_root / "secret.json", 1.0)
            outside_tsv = outside_root / "old.tsv"
            outside_tsv.write_text("keep\n", encoding="utf-8")
            outside_dir = outside_root / "ext_diag"
            outside_dir.mkdir()
            outside_dir_json = self._write_dated_file(outside_dir / "nested.json", 1.0)

            json_link = diag_dir / "link.json"
            tsv_link = root / f"{self._month_label(-24)}.tsv"
            json_link.symlink_to(outside_json)
            tsv_link.symlink_to(outside_tsv)

            stats = diagnostics.prune(root, max_age_days=7, keep_months=6)
            self.assertEqual(stats["diagnostics_removed"], 0)
            self.assertEqual(stats["tsv_removed"], 0)
            self.assertTrue(outside_json.exists())
            self.assertTrue(outside_tsv.exists())
            self.assertTrue(json_link.is_symlink())
            self.assertTrue(tsv_link.is_symlink())

            # Symlinked diagnostics directory itself must also be skipped safely.
            with tempfile.TemporaryDirectory() as sym_root_tmp:
                sym_root = Path(sym_root_tmp)
                (sym_root / "diagnostics").symlink_to(outside_dir)
                sym_stats = diagnostics.prune(sym_root, max_age_days=7)
                self.assertEqual(sym_stats["diagnostics_removed"], 0)
                self.assertTrue(outside_dir_json.exists())

    def test_record_throttles_prune_and_triggers_when_interval_elapsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            diag_dir = root / "diagnostics"
            err = root / "stderr"
            err.write_text("RPC failed", encoding="utf-8")
            now = time.time()
            old_one = self._write_dated_file(diag_dir / "expired-1.json", now - 10 * 86400)

            env = {
                "GITHUB_SWITCH_LOG_DIR": tmp,
                "GITHUB_SWITCH_DIAGNOSTICS_PRUNE_INTERVAL_SEC": "3600",
                "GITHUB_SWITCH_DIAGNOSTIC_ID": "c" * 32,
                "GITHUB_SWITCH_ATTEMPT": "1",
            }
            with patch.dict(os.environ, env):
                first = diagnostics.record(str(err), 1, "2026-12-14T00:00:00+08:00", 0.2)
                self.assertIsNotNone(first)
                self.assertFalse(old_one.exists())
                marker = diag_dir / ".last_prune"
                self.assertTrue(marker.is_file())

                # Within throttle interval: must skip scanning and leave newly placed expired file untouched.
                old_two = self._write_dated_file(diag_dir / "expired-2.json", now - 10 * 86400)
                os.environ["GITHUB_SWITCH_ATTEMPT"] = "2"
                with patch("diagnostics.prune", wraps=diagnostics.prune) as spy_prune:
                    second = diagnostics.record(str(err), 0, "2026-12-14T00:00:01+08:00", 0.1)
                self.assertIsNotNone(second)
                spy_prune.assert_not_called()
                self.assertTrue(old_two.exists())

                # Expire marker mtime: next record() must run prune and delete old_two.
                expired_marker_ts = time.time() - 3700
                os.utime(marker, (expired_marker_ts, expired_marker_ts))
                os.environ["GITHUB_SWITCH_ATTEMPT"] = "3"
                third = diagnostics.record(str(err), 0, "2026-12-14T01:05:00+08:00", 0.1)
                self.assertIsNotNone(third)
                self.assertFalse(old_two.exists())

                # Interval=0 runs prune on every record().
                old_three = self._write_dated_file(diag_dir / "expired-3.json", now - 10 * 86400)
                os.environ["GITHUB_SWITCH_DIAGNOSTICS_PRUNE_INTERVAL_SEC"] = "0"
                os.environ["GITHUB_SWITCH_ATTEMPT"] = "4"
                fourth = diagnostics.record(str(err), 0, "2026-12-14T01:06:00+08:00", 0.1)
                self.assertIsNotNone(fourth)
                self.assertFalse(old_three.exists())

    def test_cli_prune_dry_run_json_and_real_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            diag_dir = root / "diagnostics"
            now = time.time()
            old_json = self._write_dated_file(diag_dir / "old.json", now - 10 * 86400)
            keep_json = self._write_dated_file(diag_dir / "keep.json", now - 60)
            old_tsv = root / f"{self._month_label(-10)}.tsv"
            keep_tsv = root / f"{self._month_label(0)}.tsv"
            old_tsv.write_text("old\n", encoding="utf-8")
            keep_tsv.write_text("keep\n", encoding="utf-8")

            dry = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "lib/diagnostics.py"),
                    "prune",
                    "--dry-run",
                    "--json",
                    "--log-dir",
                    tmp,
                    "--max-days",
                    "7",
                    "--max-files",
                    "2000",
                    "--keep-months",
                    "6",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            dry_data = json.loads(dry.stdout)
            self.assertTrue(dry_data["dry_run"])
            self.assertEqual(dry_data["diagnostics_removed"], 1)
            self.assertEqual(dry_data["diagnostics_remaining"], 1)
            self.assertEqual(dry_data["tsv_removed"], 1)
            self.assertEqual(dry_data["tsv_remaining"], 1)
            self.assertTrue(old_json.exists())
            self.assertTrue(old_tsv.exists())

            real = subprocess.run(
                [sys.executable, str(ROOT / "lib/diagnostics.py"), "prune", "--json", "--log-dir", tmp],
                capture_output=True,
                text=True,
            )
            self.assertEqual(real.returncode, 0, real.stderr)
            real_data = json.loads(real.stdout)
            self.assertFalse(real_data["dry_run"])
            self.assertEqual(real_data["diagnostics_removed"], 1)
            self.assertEqual(real_data["diagnostics_remaining"], 1)
            self.assertEqual(real_data["tsv_removed"], 1)
            self.assertEqual(real_data["tsv_remaining"], 1)
            self.assertFalse(old_json.exists())
            self.assertFalse(old_tsv.exists())
            self.assertTrue(keep_json.exists())
            self.assertTrue(keep_tsv.exists())

            real_text = subprocess.run(
                [sys.executable, str(ROOT / "lib/diagnostics.py"), "prune", "--dry-run", "--log-dir", tmp],
                capture_output=True,
                text=True,
            )
            self.assertEqual(real_text.returncode, 0, real_text.stderr)
            self.assertIn("diagnostics_removed=0", real_text.stdout)
            self.assertIn("diagnostics_remaining=1", real_text.stdout)

    def test_prune_errors_never_break_record_or_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            err = root / "stderr"
            err.write_text("RPC failed", encoding="utf-8")
            env = {
                "GITHUB_SWITCH_LOG_DIR": tmp,
                "GITHUB_SWITCH_DIAGNOSTICS_PRUNE_INTERVAL_SEC": "0",
                "GITHUB_SWITCH_DIAGNOSTIC_ID": "d" * 32,
                "GITHUB_SWITCH_ATTEMPT": "1",
            }
            with patch.dict(os.environ, env):
                with patch("diagnostics.prune", side_effect=OSError("disk error")):
                    recorded = diagnostics.record(str(err), 1, "2026-12-14T00:00:00+08:00", 0.1)
                self.assertIsNotNone(recorded)
                self.assertTrue(Path(recorded).is_file())

            with tempfile.TemporaryDirectory() as race_tmp:
                race_root = Path(race_tmp)
                self._write_dated_file(race_root / "diagnostics" / "race.json", 1.0)
                with patch("diagnostics.os.unlink", side_effect=FileNotFoundError("race")):
                    stats = diagnostics.prune(race_root, max_age_days=7)
                self.assertEqual(stats["diagnostics_removed"], 0)
                self.assertEqual(stats["diagnostics_remaining"], 0)

                with patch("diagnostics.os.unlink", side_effect=PermissionError("readonly")):
                    stats_perm = diagnostics.prune(race_root, max_age_days=7)
                self.assertEqual(stats_perm["diagnostics_removed"], 0)
                self.assertEqual(stats_perm["diagnostics_remaining"], 1)

                with patch("diagnostics.os.scandir", side_effect=PermissionError("denied")):
                    stats_err = diagnostics.prune(race_root)
                self.assertEqual(stats_err["diagnostics_removed"], 0)
                self.assertEqual(stats_err["tsv_removed"], 0)


if __name__ == "__main__":
    unittest.main()
