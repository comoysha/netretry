#!/usr/bin/env python3
"""假 Stash 上的节点切换。不连接真实代理，也不改本机网络。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from mock_stash import StashState, serve, wait_for_server


def run_switch(api: str, state_dir: str, extra: dict | None = None, timeout: float = 3):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": state_dir,
        "STASH_API": api,
        "STASH_API_SECRET": "test-secret",
        "STASH_PROXY_GROUP": "GitHub",
        "GITHUB_SWITCH_STATE_DIR": state_dir,
        "GITHUB_SWITCH_TOKEN": "token-a",
        "SWITCH_COOLDOWN_SEC": "0",
        "PYTHONNOUSERSITE": "1",
    }
    if extra:
        env.update(extra)
    return subprocess.run(
        [sys.executable, str(ROOT / "lib" / "switch_github.py")],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = StashState()
        self.server = serve(self.state)
        self.port = self.server.server_address[1]
        self.api = f"http://127.0.0.1:{self.port}"
        self._wait()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _wait(self):
        if not wait_for_server(self.api, self.state):
            self.fail("假 Stash 没有启动")

    def methods(self):
        return [(hit["method"], hit["path"]) for hit in self.state.hits]

    def test_network_switch_rotates_only_the_group(self):
        result = run_switch(self.api, self.tmp.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "switched")
        self.assertIn("node-a -> node-b", result.stderr)
        self.assertNotIn("test-secret", result.stdout + result.stderr)
        self.assertEqual(self.state.now, "node-b")
        self.assertIn(("PUT", "/proxies/GitHub"), self.methods())
        self.assertNotIn(("PUT", "/proxies/GLOBAL"), self.methods())
        self.assertFalse(any(path == "/configs" for _method, path in self.methods()))
        self.assertFalse(any(method in ("DELETE", "PATCH") for method, _path in self.methods()))
        body = next(hit["body"] for hit in self.state.hits if hit["method"] == "PUT")
        self.assertEqual(json.loads(body), {"name": "node-b"})
        self.assertTrue(all(hit["authorization"] == "Bearer test-secret" for hit in self.state.hits))
        via_proxy = run_switch(
            self.api,
            str(Path(self.tmp.name) / "proxy"),
            {"all_proxy": "socks5://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"},
        )
        self.assertEqual(via_proxy.returncode, 0, via_proxy.stderr)
        self.assertEqual(via_proxy.stdout.strip(), "switched")

    def test_direct_and_junk_are_not_selected(self):
        self.state.nodes = ["node-a", "DIRECT", "套餐到期", "REJECT", "node-b"]
        result = run_switch(self.api, self.tmp.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.state.now, "node-b")

    def test_single_node_does_not_put(self):
        self.state.nodes = ["node-a", "DIRECT", "套餐到期"]
        result = run_switch(self.api, self.tmp.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "single")
        self.assertFalse(any(method == "PUT" for method, _path in self.methods()))

    def test_cooldown_blocks_other_commands_not_the_same_one(self):
        state_dir = self.tmp.name
        first = run_switch(self.api, state_dir, {"SWITCH_COOLDOWN_SEC": "30", "GITHUB_SWITCH_TOKEN": "one"})
        self.assertEqual(first.returncode, 0, first.stderr)
        second = run_switch(self.api, state_dir, {"SWITCH_COOLDOWN_SEC": "30", "GITHUB_SWITCH_TOKEN": "two"})
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout.strip(), "cooldown")
        same = run_switch(self.api, state_dir, {"SWITCH_COOLDOWN_SEC": "30", "GITHUB_SWITCH_TOKEN": "one"})
        self.assertEqual(same.stdout.strip(), "switched")
        puts = [hit for hit in self.state.hits if hit["method"] == "PUT"]
        self.assertEqual(len(puts), 2)
        self.assertEqual(self.state.now, "node-a")

    def test_concurrent_switches_do_not_double_rotate(self):
        results = []

        def once(token):
            results.append(
                run_switch(
                    self.api,
                    self.tmp.name,
                    {"SWITCH_COOLDOWN_SEC": "30", "GITHUB_SWITCH_TOKEN": token},
                )
            )

        threads = [threading.Thread(target=once, args=(token,)) for token in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        puts = [hit for hit in self.state.hits if hit["method"] == "PUT"]
        self.assertEqual(len(puts), 1, self.state.hits)
        self.assertTrue(all(item.returncode == 0 for item in results), results)

    def test_auth_failure_of_stash_does_not_rotate(self):
        self.state.fail_get = 401
        result = run_switch(self.api, self.tmp.name)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(method == "PUT" for method, _path in self.methods()))
        self.assertNotIn("test-secret", result.stdout + result.stderr)

    def test_urltest_with_63_leaves_gets_but_never_puts(self):
        leaves = [f"leaf-{index:02d}" for index in range(1, 64)]
        self.assertEqual(len(leaves), 63)
        refused_types = ("URLTest", "urltest", "Fallback", "LoadBalance", "Relay", "")
        for kind in refused_types:
            with self.state.lock:
                self.state.hits.clear()
                self.state.group_type = kind
                self.state.nodes = list(leaves)
                self.state.now = leaves[0]
                self.state.flush()
            result = run_switch(self.api, str(Path(self.tmp.name) / f"kind-{kind or 'missing'}"))
            self.assertEqual(result.returncode, 2, (kind, result.stderr))
            self.assertIn("不是手动选择", result.stderr)
            self.assertEqual(self.methods(), [("GET", "/proxies")], kind)
            self.assertFalse(any(hit["method"] == "PUT" for hit in self.state.hits), kind)
            self.assertFalse(any("type" in hit["body"] for hit in self.state.hits), kind)
            self.assertEqual(self.state.group_type, kind)
            self.assertEqual(self.state.now, leaves[0])

        with self.state.lock:
            self.state.hits.clear()
            self.state.group_type = "selector"
            self.state.nodes = ["node-a", "node-b"]
            self.state.now = "node-a"
        allowed = run_switch(self.api, str(Path(self.tmp.name) / "selector-lower"))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        body = next(hit["body"] for hit in self.state.hits if hit["method"] == "PUT")
        self.assertEqual(json.loads(body), {"name": "node-b"})
        self.assertNotIn("type", body)

    def test_refuses_global_group_and_autoselect(self):
        refused = run_switch(self.api, self.tmp.name, {"STASH_PROXY_GROUP": "GLOBAL"})
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(self.methods(), [])
        self.state.group_type = "URLTest"
        auto = run_switch(self.api, str(Path(self.tmp.name) / "auto"))
        self.assertEqual(auto.returncode, 2)
        self.assertFalse(any(method == "PUT" for method, _path in self.methods()))

    def test_redirect_is_not_followed(self):
        self.state.redirect = True
        result = run_switch(self.api, self.tmp.name)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([hit["path"] for hit in self.state.hits], ["/proxies"])

    def test_refuses_non_loopback_without_connecting(self):
        result = run_switch("http://example.invalid:9", self.tmp.name, timeout=3)
        self.assertEqual(result.returncode, 2)
        self.assertIn("本机", result.stderr)
        leaked = run_switch("http://user:secretpass@127.0.0.1:9", self.tmp.name, timeout=3)
        self.assertEqual(leaked.returncode, 2)
        self.assertNotIn("secretpass", leaked.stdout + leaked.stderr)

    def test_never_closes_existing_connections(self):
        self.state.connections = [
            {"id": "1", "metadata": {"host": "github.com"}},
            {"id": "2", "metadata": {"host": "notgithub.com"}},
            {"id": "3", "metadata": {"host": "example.com"}},
            {"id": "4", "metadata": {"host": "api.github.com"}},
        ]
        result = run_switch(self.api, self.tmp.name, {"STASH_CLOSE_GITHUB_CONNECTIONS": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        deleted = [path for method, path in self.methods() if method == "DELETE"]
        self.assertEqual(deleted, [])
        self.assertFalse(any(path == "/connections" for _method, path in self.methods()))

    def test_backoff_only_strategy_and_group_flag(self):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": self.tmp.name,
            "STASH_API": self.api,
            "STASH_API_SECRET": "test-secret",
            "STASH_PROXY_GROUP": "GitHub",
            "GITHUB_SWITCH_STATE_DIR": self.tmp.name,
            "GITHUB_SWITCH_TOKEN": "token-b",
            "SWITCH_COOLDOWN_SEC": "0",
            "PYTHONNOUSERSITE": "1",
        }
        res = subprocess.run(
            [sys.executable, str(ROOT / "lib" / "switch_github.py"), "--strategy", "backoff_only"],
            env=env,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "backoff_only")
        self.assertEqual(self.methods(), [], "backoff_only 不得请求 Stash")

        blocked = subprocess.run(
            [sys.executable, str(ROOT / "lib" / "switch_github.py"), "--group", "PROXY"],
            env=env,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        self.assertEqual(blocked.returncode, 2)
        self.assertEqual(self.methods(), [])

    def test_cross_provider_jump_and_failed_nodes_file_mode(self):
        with self.state.lock:
            self.state.nodes = ["a1", "a2", "a3", "b1"]
            self.state.now = "a1"
            self.state.node_meta = {
                "a1": {"address": "a1.alpha.example"},
                "a2": {"address": "a2.alpha.example"},
                "a3": {"address": "a3.alpha.example"},
                "b1": {"address": "b1.beta.example"},
            }
            self.state.delays = {
                "a2": {"status": 504, "body": {"message": "timeout"}},
                "a3": {"status": 504, "body": {"message": "timeout"}},
                "b1": 95,
            }
            self.state.flush()
        result = run_switch(self.api, self.tmp.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "switched")
        self.assertEqual(self.state.now, "b1")
        self.assertIn("a1 -> b1 (probed 95ms)", result.stderr)
        self.assertNotIn("test-secret", result.stdout + result.stderr)

        failed_file = Path(self.tmp.name) / "failed_nodes.json"
        self.assertTrue(failed_file.exists())
        self.assertEqual(failed_file.stat().st_mode & 0o777, 0o600)
        recorded = json.loads(failed_file.read_text(encoding="utf-8"))
        self.assertIn("a1", recorded)

    def test_failed_nodes_ttl_avoidance_and_expiry_recovery(self):
        import time

        state_dir = Path(self.tmp.name)
        with self.state.lock:
            self.state.nodes = ["a1", "b1", "b2", "c1"]
            self.state.now = "a1"
            self.state.node_meta = {
                "a1": {"address": "a1.alpha.example"},
                "b1": {"address": "b1.beta.example"},
                "b2": {"address": "b2.beta.example"},
                "c1": {"address": "c1.gamma.example"},
            }
            self.state.delays = {}
            self.state.flush()

        # b1 刚失败（避让期内），c1 早已过期（可恢复候选）。
        now = time.time()
        failed_file = state_dir / "failed_nodes.json"
        failed_file.write_text(json.dumps({"b1": now - 5, "c1": now - 300}), encoding="utf-8")
        os.chmod(failed_file, 0o600)

        res = run_switch(
            self.api,
            str(state_dir),
            {"SWITCH_FAIL_TTL_SEC": "120", "SWITCH_PROBE_CANDIDATES": "0"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        # 避开仍在 TTL 内的 b1，优先跨上游且按上游交错选中 b2（而非 b1）。
        self.assertEqual(self.state.now, "b2")
        updated = json.loads(failed_file.read_text(encoding="utf-8"))
        self.assertIn("a1", updated)
        self.assertIn("b1", updated)
        self.assertNotIn("c1", updated, "过期节点应自动清理")
        self.assertEqual(failed_file.stat().st_mode & 0o777, 0o600)

    def test_delay_probe_picks_fastest_alive_and_falls_back_on_errors(self):
        # 1) 跳过死节点，选中延迟最低的可用节点（且支持自定义 probe url）。
        with self.state.lock:
            self.state.nodes = ["a1", "b1", "b2", "b3"]
            self.state.now = "a1"
            self.state.node_meta = {
                "a1": {"address": "a1.alpha.example"},
                "b1": {"address": "b1.beta.example"},
                "b2": {"address": "b2.beta.example"},
                "b3": {"address": "b3.beta.example"},
            }
            self.state.delays = {
                "b1": {"status": 504, "body": {"message": "timeout"}},
                "b2": 220,
                "b3": 80,
            }
            self.state.flush()
        custom_url = "https://github.com/robots.txt"
        res1 = run_switch(
            self.api,
            str(Path(self.tmp.name) / "probe-ok"),
            {"SWITCH_PROBE_URL": custom_url, "SWITCH_PROBE_CANDIDATES": "3"},
        )
        self.assertEqual(res1.returncode, 0, res1.stderr)
        self.assertEqual(self.state.now, "b3")
        self.assertIn("(probed 80ms)", res1.stderr)
        delay_hits = [h for h in self.state.hits if h["path"].endswith("/delay")]
        self.assertEqual(len(delay_hits), 3)
        self.assertTrue(all("url=https%3A%2F%2Fgithub.com%2Frobots.txt" in h["query"] for h in delay_hits))

        # 2) alive=True 但无 delay 数值也算可用。
        with self.state.lock:
            self.state.hits.clear()
            self.state.now = "a1"
            self.state.delays = {
                "b1": {"status": 404, "body": {}},
                "b2": {"status": 200, "alive": True},
                "b3": {"status": 504, "body": {}},
            }
            self.state.flush()
        res2 = run_switch(self.api, str(Path(self.tmp.name) / "probe-alive"))
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(self.state.now, "b2")
        self.assertIn("(probed)", res2.stderr)

        # 3) 全部 404 / 失败时安全回退到 candidates[0] (b1)。
        with self.state.lock:
            self.state.hits.clear()
            self.state.now = "a1"
            self.state.delays = {
                "b1": {"status": 404, "body": {}},
                "b2": {"status": 503, "body": {}},
                "b3": {"status": 504, "body": {}},
            }
            self.state.flush()
        res3 = run_switch(self.api, str(Path(self.tmp.name) / "probe-fallback"))
        self.assertEqual(res3.returncode, 0, res3.stderr)
        self.assertEqual(self.state.now, "b1")
        self.assertNotIn("probed", res3.stderr)
        self.assertNotIn("test-secret", res3.stdout + res3.stderr)

    def test_delay_probe_timeout_budget_falls_back(self):
        with self.state.lock:
            self.state.nodes = ["a1", "a2", "b1"]
            self.state.now = "a1"
            self.state.node_meta = {
                "a1": {"address": "a1.alpha.example"},
                "a2": {"address": "a2.alpha.example"},
                "b1": {"address": "b1.beta.example"},
            }
            self.state.delays = {
                "b1": {"status": 200, "delay": 50, "sleep": 1.2},
                "a2": {"status": 200, "delay": 60, "sleep": 1.2},
            }
            self.state.flush()
        sys.path.insert(0, str(ROOT / "lib"))
        import switch_github

        env = {
            "STASH_API": self.api,
            "STASH_API_SECRET": "test-secret",
            "STASH_PROXY_GROUP": "GitHub",
            "GITHUB_SWITCH_STATE_DIR": str(Path(self.tmp.name) / "probe-timeout"),
            "GITHUB_SWITCH_TOKEN": "tok-budget",
            "SWITCH_COOLDOWN_SEC": "0",
            "SWITCH_PROBE_CANDIDATES": "2",
        }
        sw = switch_github.switch_proxy(env=env, timeout=0.6, emit_output=False)
        self.assertEqual(sw.code, 0, sw.message)
        self.assertTrue(sw.switched)
        # 探测超时后安全回退到优先级首候选 b1。
        self.assertEqual(self.state.now, "b1")

    def test_probe_disabled_when_candidates_zero(self):
        with self.state.lock:
            self.state.nodes = ["a1", "b1", "b2"]
            self.state.now = "a1"
            self.state.delays = {"b1": 10, "b2": 5}
            self.state.flush()
        res = run_switch(self.api, self.tmp.name, {"SWITCH_PROBE_CANDIDATES": "0"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.state.now, "b1")
        self.assertFalse(any(h["path"].endswith("/delay") for h in self.state.hits))

    def test_generic_netretry_env_vars_override_legacy(self):
        with self.state.lock:
            self.state.nodes = ["node-a", "node-b"]
            self.state.now = "node-a"
            self.state.group = "CustomGroup"
            self.state.flush()
        res = run_switch(
            "http://127.0.0.1:9",
            self.tmp.name,
            {
                "STASH_API": "http://127.0.0.1:9",
                "STASH_API_SECRET": "wrong-secret",
                "STASH_PROXY_GROUP": "GitHub",
                "NETRETRY_PROXY_API": self.api,
                "NETRETRY_PROXY_SECRET": "right-secret",
                "NETRETRY_PROXY_GROUP": "CustomGroup",
            },
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "switched")
        self.assertEqual(self.state.now, "node-b")
        self.assertTrue(all(h["authorization"] == "Bearer right-secret" for h in self.state.hits))
        self.assertNotIn("right-secret", res.stdout + res.stderr)

    def test_corrupted_cooldown_json_does_not_crash(self):
        with self.state.lock:
            self.state.nodes = ["node-a", "node-b"]
            self.state.now = "node-a"
            self.state.flush()
        for idx, payload in enumerate(('{"token": "other", "group": "GitHub", "epoch": "bad"}', '["not-a-dict"]')):
            state_dir = Path(self.tmp.name) / f"bad-cooldown-{idx}"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "cooldown.json").write_text(payload, encoding="utf-8")
            res = run_switch(self.api, str(state_dir), {"SWITCH_COOLDOWN_SEC": "10"})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "switched")


if __name__ == "__main__":
    unittest.main()
