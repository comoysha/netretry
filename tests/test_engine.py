#!/usr/bin/env python3
"""lib/engine.py 与 bin/netretry 隔离集成测试（预算、退避、进程组回收、backoff_only、防重入、脱敏）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "lib"))

from mock_stash import StashState, serve, wait_for_server


class EngineNetretryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root_tmp = Path(self.tmp.name)
        self.log_dir = self.root_tmp / "logs"
        self.state_dir = self.root_tmp / "state"
        self.state = StashState()
        self.server = serve(self.state)
        self.port = self.server.server_address[1]
        self.api = f"http://127.0.0.1:{self.port}"
        self._wait_stash()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _wait_stash(self):
        if not wait_for_server(self.api, self.state):
            self.fail("假 Stash 没有启动")

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root_tmp / "home"),
            "STASH_API": self.api,
            "STASH_API_SECRET": "super-secret-stash-token",
            "STASH_PROXY_GROUP": "GitHub",
            "POST_SWITCH_DELAY": "0",
            "SWITCH_COOLDOWN_SEC": "0",
            "GITHUB_SWITCH_LOG_DIR": str(self.log_dir),
            "GITHUB_SWITCH_STATE_DIR": str(self.state_dir),
            "GITHUB_SWITCH_PYTHON": sys.executable,
            "PYTHONNOUSERSITE": "1",
        }
        (self.root_tmp / "home").mkdir(exist_ok=True)
        if extra:
            env.update(extra)
        return env

    def _run_netretry(self, args: list[str], extra_env: dict[str, str] | None = None, timeout: float = 15):
        return subprocess.run(
            [str(ROOT / "bin" / "netretry"), *args],
            env=self._base_env(extra_env),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _stash_puts(self) -> int:
        with self.state.lock:
            return sum(1 for h in self.state.hits if h["method"] == "PUT")

    def _stash_hits(self) -> int:
        with self.state.lock:
            return len(self.state.hits)

    def test_budget_truncation_and_sanitized_json_result(self):
        counter_file = self.root_tmp / "budget_count"
        result_file = self.root_tmp / "result.json"
        script = self.root_tmp / "fail_slow.py"
        script.write_text(
            "import sys, time\n"
            f"p = {str(counter_file)!r}\n"
            "n = int(open(p).read()) + 1 if __import__('os').path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "sys.stderr.write('HTTP 502 Bad Gateway https://user:TOPSECRET@example.com/private/path\\n')\n"
            "time.sleep(0.2)\n"
            "sys.exit(1)\n"
        )
        started = time.monotonic()
        proc = self._run_netretry(
            [
                "run",
                "--service",
                "git-generic",
                "--budget",
                "0.7",
                "--attempts",
                "5",
                "--base-delay",
                "0.8",
                "--json-result",
                str(result_file),
                "--",
                sys.executable,
                str(script),
                "--secret-arg",
                "TOPSECRET",
            ]
        )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 1)
        self.assertLess(elapsed, 2.5)
        raw_json = result_file.read_text()
        data = json.loads(raw_json)
        self.assertEqual(data["service"], "git-generic")
        self.assertEqual(data["stop_reason"], "budget_exhausted")
        self.assertEqual(data["classification"], "network_transfer")
        self.assertEqual(data["switches"], 0)
        self.assertEqual(self._stash_hits(), 0, "backoff_only 不应访问 Stash")
        self.assertIsNotNone(data["diagnostic_file"])
        self.assertTrue(Path(data["diagnostic_file"]).exists())
        # 严格脱敏：不得出现 URL、凭据、参数或节点名。
        for forbidden in ("TOPSECRET", "example.com", "super-secret-stash-token", "node-a", "--secret-arg"):
            self.assertNotIn(forbidden, raw_json)
            self.assertNotIn(forbidden, Path(data["diagnostic_file"]).read_text())

    def test_retry_after_backoff_and_budget_stop(self):
        # 1) 短 Retry-After 在预算内完成退避并成功，且不触发 Stash 切换。
        counter_file = self.root_tmp / "rl_count"
        result_file = self.root_tmp / "rl_ok.json"
        script = self.root_tmp / "rl_recover.py"
        script.write_text(
            "import os, sys\n"
            f"p = {str(counter_file)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "if n == 1:\n"
            "    sys.stderr.write('HTTP 429 Too Many Requests\\nRetry-After: 0.2\\n')\n"
            "    sys.exit(22)\n"
            "print('recovered')\n"
        )
        started = time.monotonic()
        proc = self._run_netretry(
            [
                "run",
                "--service",
                "github",
                "--budget",
                "3",
                "--attempts",
                "3",
                "--base-delay",
                "0.05",
                "--json-result",
                str(result_file),
                "--",
                sys.executable,
                str(script),
            ]
        )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("recovered", proc.stdout)
        self.assertGreaterEqual(elapsed, 0.18)
        self.assertEqual(self._stash_puts(), 0, "429 限流不应切换 Stash")
        data = json.loads(result_file.read_text())
        self.assertEqual(data["stop_reason"], "success")
        self.assertEqual(data["attempts"], 2)
        self.assertEqual(data["switches"], 0)

        # 2) 长 Retry-After 超出预算：立即按 budget_exhausted 停止，并给出 retry_not_before。
        long_rl = self.root_tmp / "rl_long.py"
        long_rl.write_text("import sys\nsys.stderr.write('HTTP 429\\nRetry-After: 120\\n')\nsys.exit(22)\n")
        result_long = self.root_tmp / "rl_long.json"
        t0 = time.monotonic()
        proc2 = self._run_netretry(
            [
                "run",
                "--service",
                "github",
                "--budget",
                "2",
                "--attempts",
                "3",
                "--json-result",
                str(result_long),
                "--",
                sys.executable,
                str(long_rl),
            ]
        )
        self.assertEqual(proc2.returncode, 22)
        self.assertLess(time.monotonic() - t0, 1.5, "超出预算的 Retry-After 不应死等")
        data2 = json.loads(result_long.read_text())
        self.assertEqual(data2["stop_reason"], "budget_exhausted")
        self.assertEqual(data2["classification"], "ratelimit")
        self.assertIsNotNone(data2["retry_not_before"])
        self.assertEqual(self._stash_puts(), 0)

    def test_attempt_timeout_kills_entire_process_group(self):
        pid_file = self.root_tmp / "grandchild.pid"
        result_file = self.root_tmp / "timeout.json"
        spawner = self.root_tmp / "spawn_child.py"
        spawner.write_text(
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(30)\n"
        )
        started = time.monotonic()
        proc = self._run_netretry(
            [
                "run",
                "--service",
                "git-generic",
                "--attempts",
                "1",
                "--attempt-timeout",
                "0.4",
                "--json-result",
                str(result_file),
                "--",
                sys.executable,
                str(spawner),
            ]
        )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 124)
        self.assertLess(elapsed, 3.0)
        self.assertTrue(pid_file.exists(), "孙进程 PID 文件未写入")
        grandchild_pid = int(pid_file.read_text().strip())
        # 给内核极短时间回收进程表
        alive = True
        for _ in range(20):
            try:
                os.kill(grandchild_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        self.assertFalse(alive, f"孙进程 {grandchild_pid} 未随进程组一起回收")
        data = json.loads(result_file.read_text())
        self.assertEqual(data["classification"], "timeout")
        self.assertEqual(data["exit_code"], 124)

    def test_selector_switch_vs_backoff_only(self):
        # selector_switch（github）在网络失败时切换 Stash 并重试成功。
        count_gh = self.root_tmp / "gh_count"
        script_gh = self.root_tmp / "gh_flaky.py"
        script_gh.write_text(
            "import os, sys\n"
            f"p = {str(count_gh)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "if n == 1:\n"
            "    sys.stderr.write('Failed to connect to github.com port 443: Connection refused\\n')\n"
            "    sys.exit(128)\n"
            "print('gh-ok')\n"
        )
        res_gh = self.root_tmp / "gh_ok.json"
        proc = self._run_netretry(
            [
                "run",
                "--service",
                "github",
                "--attempts",
                "3",
                "--json-result",
                str(res_gh),
                "--",
                sys.executable,
                str(script_gh),
            ]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "gh-ok")
        self.assertNotIn("switched", proc.stdout)
        data = json.loads(res_gh.read_text())
        self.assertEqual(data["stop_reason"], "success")
        self.assertEqual(data["switches"], 1)
        self.assertEqual(self._stash_puts(), 1)

        # backoff_only（git-generic）在 502 时只退避重试，不碰 Stash。
        puts_before = self._stash_puts()
        hits_before = self._stash_hits()
        count_bo = self.root_tmp / "bo_count"
        script_bo = self.root_tmp / "bo_flaky.py"
        script_bo.write_text(
            "import os, sys\n"
            f"p = {str(count_bo)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "if n == 1:\n"
            "    sys.stderr.write('HTTP 502 Bad Gateway\\n')\n"
            "    sys.exit(128)\n"
            "print('bo-ok')\n"
        )
        res_bo = self.root_tmp / "bo_ok.json"
        proc2 = self._run_netretry(
            [
                "run",
                "--service",
                "git-generic",
                "--attempts",
                "3",
                "--base-delay",
                "0.05",
                "--json-result",
                str(res_bo),
                "--",
                sys.executable,
                str(script_bo),
            ]
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        data2 = json.loads(res_bo.read_text())
        self.assertEqual(data2["stop_reason"], "success")
        self.assertEqual(data2["attempts"], 2)
        self.assertEqual(data2["switches"], 0)
        self.assertEqual(self._stash_puts(), puts_before)
        self.assertEqual(self._stash_hits(), hits_before)

    def test_reentry_guard_prevents_nested_retry(self):
        counter_file = self.root_tmp / "reentry_count"
        script = self.root_tmp / "reentry_fail.py"
        script.write_text(
            "import os, sys\n"
            f"p = {str(counter_file)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "sys.stderr.write('Failed to connect to github.com port 443: Connection refused\\n')\n"
            "sys.exit(128)\n"
        )
        for active_var in ("NET_RETRY_ACTIVE", "GITHUB_SWITCH_ACTIVE"):
            if counter_file.exists():
                counter_file.unlink()
            res_file = self.root_tmp / f"reentry_{active_var}.json"
            proc = self._run_netretry(
                [
                    "run",
                    "--service",
                    "github",
                    "--attempts",
                    "5",
                    "--json-result",
                    str(res_file),
                    "--",
                    sys.executable,
                    str(script),
                ],
                extra_env={active_var: "1"},
            )
            self.assertEqual(proc.returncode, 128)
            self.assertEqual(counter_file.read_text().strip(), "1", f"{active_var}=1 不应重试")
            data = json.loads(res_file.read_text())
            self.assertEqual(data["stop_reason"], "reentry_passthrough")
            self.assertEqual(data["switches"], 0)

        # 验证子进程同时收到 NET_RETRY_ACTIVE=1 与 GITHUB_SWITCH_ACTIVE=1。
        env_check = self._run_netretry(
            [
                "run",
                "--service",
                "git-generic",
                "--",
                sys.executable,
                "-c",
                "import os; print(os.environ.get('NET_RETRY_ACTIVE'), os.environ.get('GITHUB_SWITCH_ACTIVE'))",
            ]
        )
        self.assertEqual(env_check.returncode, 0)
        self.assertEqual(env_check.stdout.strip(), "1 1")

    def test_catalog_list_status_and_json_stdout(self):
        cat = self._run_netretry(["catalog", "list", "--json"])
        self.assertEqual(cat.returncode, 0, cat.stderr)
        items = json.loads(cat.stdout)
        names = [item["name"] for item in items]
        self.assertIn("github", names)
        self.assertIn("git-generic", names)

        cat_text = self._run_netretry(["catalog", "list"])
        self.assertEqual(cat_text.returncode, 0, cat_text.stderr)
        self.assertIn("github", cat_text.stdout)
        self.assertIn("git-generic", cat_text.stdout)

        status = self._run_netretry(["status"])
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("netretry 网络容错与自动换节点记录", status.stdout)

        # --json-result - 直接输出到 stdout
        res = self._run_netretry(
            ["run", "--service", "git-generic", "--json-result", "-", "--", sys.executable, "-c", "pass"]
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        parsed = json.loads(res.stdout.strip())
        self.assertEqual(parsed["stop_reason"], "success")
        self.assertEqual(parsed["service"], "git-generic")

    def test_status_reads_netretry_state_dir_default_logs(self):
        # Verify default four-directory layout: <state>/logs/*.tsv and <state>/diagnostics/*.json
        logs_dir = self.state_dir / "logs"
        diag_dir = self.state_dir / "diagnostics"
        env_clean = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root_tmp / "home-clean"),
            "NETRETRY_STATE_DIR": str(self.state_dir),
            "NETRETRY_PYTHON": sys.executable,
            "PYTHONNOUSERSITE": "1",
        }
        (self.root_tmp / "home-clean").mkdir(exist_ok=True)
        res = subprocess.run(
            [str(ROOT / "bin" / "netretry"), "run", "--service", "git-generic", "--", sys.executable, "-c", "pass"],
            env=env_clean,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(list(logs_dir.glob("*.tsv")), "expected TSV log in <state>/logs")
        self.assertTrue(list(diag_dir.glob("*.json")), "expected diagnostic JSON in <state>/diagnostics")

    def test_selector_switch_does_not_pollute_json_result_stdout(self):
        count_file = self.root_tmp / "gh_json_count"
        script = self.root_tmp / "gh_json_flaky.py"
        script.write_text(
            "import os, sys\n"
            f"p = {str(count_file)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "if n == 1:\n"
            "    sys.stderr.write('Failed to connect to github.com port 443: Connection refused\\n')\n"
            "    sys.exit(128)\n"
        )
        proc = self._run_netretry(
            [
                "run",
                "--service",
                "github",
                "--attempts",
                "3",
                "--json-result",
                "-",
                "--",
                sys.executable,
                str(script),
            ]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("switched", proc.stdout)
        parsed = json.loads(proc.stdout.strip())
        self.assertEqual(parsed["stop_reason"], "success")
        self.assertEqual(parsed["switches"], 1)
        self.assertIn("proxy[GitHub]", proc.stderr)

    def test_long_retry_after_without_budget_stops_without_sleeping(self):
        script = self.root_tmp / "long_ra.py"
        script.write_text(
            "import sys\n"
            "sys.stderr.write('HTTP 429 Too Many Requests\\nRetry-After: 3600\\n')\n"
            "sys.exit(1)\n"
        )
        res_file = self.root_tmp / "long_ra.json"
        started = time.monotonic()
        proc = self._run_netretry(
            [
                "run",
                "--service",
                "git-generic",
                "--attempts",
                "3",
                "--json-result",
                str(res_file),
                "--",
                sys.executable,
                str(script),
            ]
        )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 1)
        self.assertLess(elapsed, 2.0, f"无预算时超长 Retry-After 不应死等，实际耗时 {elapsed:.2f}s")
        data = json.loads(res_file.read_text())
        self.assertEqual(data["stop_reason"], "rate_limited")
        self.assertEqual(data["classification"], "ratelimit")
        self.assertEqual(data["attempts"], 1)
        self.assertIsNotNone(data["retry_not_before"])

    def test_invalid_run_numeric_options_rejected(self):
        for bad_args in (
            ["run", "--budget", "0", "--", sys.executable, "-c", "pass"],
            ["run", "--budget", "-2", "--", sys.executable, "-c", "pass"],
            ["run", "--attempt-timeout", "0", "--", sys.executable, "-c", "pass"],
            ["run", "--attempts", "0", "--", sys.executable, "-c", "pass"],
            ["run", "--base-delay", "-1", "--", sys.executable, "-c", "pass"],
        ):
            proc = self._run_netretry(bad_args)
            self.assertEqual(proc.returncode, 2, f"期望拒绝参数 {bad_args}，实际返回 {proc.returncode}")

    def test_selector_switch_without_group_fails_instead_of_switching_github(self):
        cfg = self.root_tmp / "services_no_group.toml"
        cfg.write_text(
            '[services.custom-switch]\n'
            'hosts = ["custom.example"]\n'
            'proxy_strategy = "selector_switch"\n',
            encoding="utf-8",
        )
        script = self.root_tmp / "fail_net.py"
        script.write_text(
            "import sys\n"
            "sys.stderr.write('Failed to connect to custom.example port 443: Connection refused\\n')\n"
            "sys.exit(1)\n"
        )
        res_file = self.root_tmp / "no_group.json"
        puts_before = self._stash_puts()
        proc = self._run_netretry(
            [
                "run",
                "--service",
                "custom-switch",
                "--attempts",
                "3",
                "--json-result",
                str(res_file),
                "--",
                sys.executable,
                str(script),
            ],
            extra_env={"NETRETRY_SERVICES_CONFIG": str(cfg)},
        )
        self.assertEqual(proc.returncode, 1)
        data = json.loads(res_file.read_text())
        self.assertEqual(data["stop_reason"], "switch_failed")
        self.assertEqual(data["switches"], 0)
        self.assertEqual(self._stash_puts(), puts_before)

    def test_post_switch_delay_backoff_curve_and_zero_boundary(self):
        import engine

        self.assertEqual(engine._compute_post_switch_delay(1, 0.0), 0.0)
        self.assertEqual(engine._compute_post_switch_delay(4, 0.0), 0.0)
        self.assertAlmostEqual(engine._compute_post_switch_delay(1, 0.3), 0.3)
        self.assertAlmostEqual(engine._compute_post_switch_delay(2, 0.3), 0.6)
        self.assertAlmostEqual(engine._compute_post_switch_delay(3, 0.3), 1.2)
        self.assertAlmostEqual(engine._compute_post_switch_delay(4, 0.3), 2.4)
        self.assertAlmostEqual(engine._compute_post_switch_delay(5, 0.3), 2.4)
        self.assertAlmostEqual(engine._compute_post_switch_delay(2, 2.0), 2.4)

    def test_selector_switch_backoff_respects_budget_and_records_failed_node(self):
        with self.state.lock:
            self.state.nodes = ["n1", "n2", "n3", "n4"]
            self.state.now = "n1"
            self.state.node_meta = {
                "n1": {"address": "n1.alpha.example"},
                "n2": {"address": "n2.alpha.example"},
                "n3": {"address": "n3.beta.example"},
                "n4": {"address": "n4.gamma.example"},
            }
            self.state.delays = {}
            self.state.flush()

        script = self.root_tmp / "gh_always_fail.py"
        script.write_text(
            "import sys\n"
            "sys.stderr.write('Failed to connect to github.com port 443: Connection refused\\n')\n"
            "sys.exit(128)\n"
        )
        res_exhaust = self._run_netretry(
            [
                "run",
                "--service",
                "github",
                "--attempts",
                "2",
                "--json-result",
                str(self.root_tmp / "exhaust.json"),
                "--",
                sys.executable,
                str(script),
            ],
            extra_env={"POST_SWITCH_DELAY": "0"},
        )
        self.assertEqual(res_exhaust.returncode, 128)
        data = json.loads((self.root_tmp / "exhaust.json").read_text(encoding="utf-8"))
        self.assertEqual(data["stop_reason"], "exhausted")
        self.assertEqual(data["switches"], 1)
        failed_file = self.state_dir / "failed_nodes.json"
        self.assertTrue(failed_file.exists())
        self.assertEqual(failed_file.stat().st_mode & 0o777, 0o600)
        recorded = json.loads(failed_file.read_text(encoding="utf-8"))
        # 第一次失败的 n1 和切换后第二次仍失败的 n3 都应被记录避让。
        self.assertIn("n1", recorded)
        self.assertIn("n3", recorded)

        # 验证短退避在预算不足时会触发 budget_exhausted 而不是死等。
        res_budget = self._run_netretry(
            [
                "run",
                "--service",
                "github",
                "--budget",
                "0.6",
                "--attempts",
                "4",
                "--json-result",
                str(self.root_tmp / "sw_budget.json"),
                "--",
                sys.executable,
                str(script),
            ],
            extra_env={"POST_SWITCH_DELAY": "0.4"},
        )
        self.assertEqual(res_budget.returncode, 128)
        data_b = json.loads((self.root_tmp / "sw_budget.json").read_text(encoding="utf-8"))
        self.assertEqual(data_b["stop_reason"], "budget_exhausted")

    def test_config_env_exports_tuning_and_diagnostics_vars(self):
        cfg_dir = self.root_tmp / "cfg"
        cfg_dir.mkdir()
        services_toml = cfg_dir / "custom-services.toml"
        services_toml.write_text("", encoding="utf-8")
        cfg_file = cfg_dir / "config.env"
        cfg_file.write_text(
            "\n".join(
                [
                    "NETRETRY_BASE_DELAY=0.4",
                    "SWITCH_FAIL_TTL_SEC=77",
                    "SWITCH_PROBE_CANDIDATES=3",
                    "SWITCH_PROBE_URL=https://example.invalid/probe",
                    "GITR_BASE_DELAY=0.25",
                    "GHR_BASE_DELAY=0.35",
                    "GITHUB_SWITCH_DIAGNOSTICS_MAX_DAYS=2",
                    "GITHUB_SWITCH_DIAGNOSTICS_MAX_FILES=50",
                    "GITHUB_SWITCH_TSV_KEEP_MONTHS=3",
                    "GITHUB_SWITCH_DIAGNOSTICS_PRUNE_INTERVAL_SEC=120",
                    f"NETRETRY_SERVICES_CONFIG={services_toml}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        dump_script = self.root_tmp / "dump_env.py"
        dump_script.write_text(
            "import json, os\n"
            "keys = [\n"
            "  'NETRETRY_BASE_DELAY',\n"
            "  'SWITCH_FAIL_TTL_SEC',\n"
            "  'SWITCH_PROBE_CANDIDATES',\n"
            "  'SWITCH_PROBE_URL',\n"
            "  'GITR_BASE_DELAY',\n"
            "  'GHR_BASE_DELAY',\n"
            "  'GITHUB_SWITCH_DIAGNOSTICS_MAX_DAYS',\n"
            "  'GITHUB_SWITCH_DIAGNOSTICS_MAX_FILES',\n"
            "  'GITHUB_SWITCH_TSV_KEEP_MONTHS',\n"
            "  'GITHUB_SWITCH_DIAGNOSTICS_PRUNE_INTERVAL_SEC',\n"
            "  'NETRETRY_SERVICES_CONFIG',\n"
            "]\n"
            "print(json.dumps({k: os.environ.get(k) for k in keys}))\n",
            encoding="utf-8",
        )
        proc = self._run_netretry(
            ["run", "--service", "git-generic", "--", sys.executable, str(dump_script)],
            extra_env={
                "NETRETRY_CONFIG_DIR": str(cfg_dir),
                "NETRETRY_CONFIG": str(cfg_file),
                # Verify explicit env overrides win over config.env.
                "SWITCH_FAIL_TTL_SEC": "99",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        env_seen = json.loads(proc.stdout.strip())
        self.assertEqual(env_seen["NETRETRY_BASE_DELAY"], "0.4")
        self.assertEqual(env_seen["SWITCH_FAIL_TTL_SEC"], "99")
        self.assertEqual(env_seen["SWITCH_PROBE_CANDIDATES"], "3")
        self.assertEqual(env_seen["SWITCH_PROBE_URL"], "https://example.invalid/probe")
        self.assertEqual(env_seen["GITR_BASE_DELAY"], "0.25")
        self.assertEqual(env_seen["GHR_BASE_DELAY"], "0.35")
        self.assertEqual(env_seen["GITHUB_SWITCH_DIAGNOSTICS_MAX_DAYS"], "2")
        self.assertEqual(env_seen["GITHUB_SWITCH_DIAGNOSTICS_MAX_FILES"], "50")
        self.assertEqual(env_seen["GITHUB_SWITCH_TSV_KEEP_MONTHS"], "3")
        self.assertEqual(env_seen["GITHUB_SWITCH_DIAGNOSTICS_PRUNE_INTERVAL_SEC"], "120")
        self.assertEqual(env_seen["NETRETRY_SERVICES_CONFIG"], str(services_toml))

        # Verify engine.py itself consumes NETRETRY_BASE_DELAY from config.env (timing check).
        fail_twice = self.root_tmp / "fail_once.py"
        counter = self.root_tmp / "cfg_delay_count"
        fail_twice.write_text(
            "import os, sys\n"
            f"p = {str(counter)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "if n == 1:\n"
            "    sys.stderr.write('HTTP 502 Bad Gateway\\n')\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        t0 = time.monotonic()
        res_delay = self._run_netretry(
            [
                "run",
                "--service",
                "git-generic",
                "--attempts",
                "2",
                "--",
                sys.executable,
                str(fail_twice),
            ],
            extra_env={
                "NETRETRY_CONFIG_DIR": str(cfg_dir),
                "NETRETRY_CONFIG": str(cfg_file),
            },
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(res_delay.returncode, 0, res_delay.stderr)
        self.assertEqual(counter.read_text(encoding="utf-8").strip(), "2")
        self.assertGreaterEqual(elapsed, 0.35)


if __name__ == "__main__":
    unittest.main()
