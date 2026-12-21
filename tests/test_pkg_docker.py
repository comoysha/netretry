#!/usr/bin/env python3
"""包管理器（npm/pnpm/uv/pip）、Docker 类目与自定义 services.toml 隔离测试。不联网。"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "lib"))

import policy
from catalog import (
    DOCKER_PROFILE,
    NPM_PROFILE,
    PIP_PROFILE,
    PNPM_PROFILE,
    UV_PROFILE,
    default_registry,
)
from catalog.registry import _parse_simple_toml, resolve_user_config_path
from mock_stash import StashState, serve, wait_for_server


class PkgManagersAndDockerCatalogTests(unittest.TestCase):
    def setUp(self):
        self.reg = default_registry(load_user_services=False)

    def test_npm_classification(self):
        self.assertEqual(NPM_PROFILE.proxy_strategy, "backoff_only")

        for argv in (
            ["install"],
            ["i", "lodash"],
            ["--prefix", "/tmp/app", "ci"],
            ["view", "react", "version"],
            ["info", "typescript"],
            ["search", "eslint"],
            ["outdated"],
            ["audit"],
            ["dist-tag", "ls", "react"],
        ):
            prof, dec = self.reg.classify_command("npm", argv)
            self.assertEqual(prof.name, "npm", argv)
            self.assertEqual((dec.action, dec.mode, dec.service), ("retry", "idempotent", "npm"), argv)

        for argv in (
            ["--version"],
            ["--help"],
            ["cache", "clean", "--force"],
            ["ls"],
            ["run", "build"],
            ["test"],
            ["--offline", "install"],
        ):
            prof, dec = self.reg.classify_command("npm", argv)
            self.assertIsNone(prof, argv)
            self.assertEqual(dec.action, "passthrough", argv)

        # publish 等危险写操作严禁归为 idempotent
        for argv in (["publish"], ["unpublish", "pkg@1.0.0"], ["login"], ["token", "create"]):
            prof, dec = self.reg.classify_command("npm", argv)
            self.assertEqual(prof.name, "npm", argv)
            self.assertEqual((dec.action, dec.mode), ("retry", "manual"), argv)

        prof_fix, dec_fix = self.reg.classify_command("npm", ["audit", "fix"])
        self.assertEqual(prof_fix.name, "npm")
        self.assertEqual((dec_fix.action, dec_fix.mode), ("retry", "preconnect"))

    def test_pnpm_classification(self):
        self.assertEqual(PNPM_PROFILE.proxy_strategy, "backoff_only")

        for argv in (
            ["install"],
            ["-C", "/tmp/ws", "add", "zod"],
            ["fetch"],
            ["view", "vite"],
            ["info", "vite"],
            ["store", "add", "lodash@4"],
            ["audit"],
        ):
            prof, dec = self.reg.classify_command("pnpm", argv)
            self.assertEqual(prof.name, "pnpm", argv)
            self.assertEqual((dec.action, dec.mode, dec.service), ("retry", "idempotent", "pnpm"), argv)

        for argv in (
            ["store", "prune"],
            ["store", "path"],
            ["ls"],
            ["run", "lint"],
            ["--offline", "install"],
            ["--version"],
        ):
            prof, dec = self.reg.classify_command("pnpm", argv)
            self.assertIsNone(prof, argv)
            self.assertEqual(dec.action, "passthrough", argv)

        for argv in (["publish"], ["publish", "--access", "public"], ["login"]):
            prof, dec = self.reg.classify_command("pnpm", argv)
            self.assertEqual(prof.name, "pnpm", argv)
            self.assertEqual((dec.action, dec.mode), ("retry", "manual"), argv)

        prof_fix, dec_fix = self.reg.classify_command("pnpm", ["audit", "--fix"])
        self.assertEqual(prof_fix.name, "pnpm")
        self.assertEqual((dec_fix.action, dec_fix.mode), ("retry", "preconnect"))

    def test_uv_and_pip_classification(self):
        self.assertEqual(UV_PROFILE.proxy_strategy, "backoff_only")
        self.assertEqual(PIP_PROFILE.proxy_strategy, "backoff_only")

        for argv in (
            ["sync"],
            ["--project", "/tmp/app", "add", "requests"],
            ["lock"],
            ["pip", "install", "httpx"],
            ["pip", "sync", "requirements.txt"],
            ["python", "install", "3.12"],
            ["tool", "install", "ruff"],
            ["self", "update"],
        ):
            prof, dec = self.reg.classify_command("uv", argv)
            self.assertEqual(prof.name, "uv", argv)
            self.assertEqual((dec.action, dec.mode, dec.service), ("retry", "idempotent", "uv"), argv)

        for argv in (
            ["cache", "clean"],
            ["venv"],
            ["tree"],
            ["run", "pytest"],
            ["pip", "list"],
            ["pip", "show", "requests"],
            ["--offline", "sync"],
            ["--version"],
        ):
            prof, dec = self.reg.classify_command("uv", argv)
            self.assertIsNone(prof, argv)
            self.assertEqual(dec.action, "passthrough", argv)

        for argv in (["publish"], ["auth", "login"]):
            prof, dec = self.reg.classify_command("uv", argv)
            self.assertEqual(prof.name, "uv", argv)
            self.assertEqual((dec.action, dec.mode), ("retry", "manual"), argv)

        for tool in ("pip", "pip3"):
            for argv in (
                ["install", "requests"],
                ["--timeout", "30", "download", "pytest"],
                ["wheel", "."],
                ["list", "--outdated"],
            ):
                prof, dec = self.reg.classify_command(tool, argv)
                self.assertEqual(prof.name, "pip", (tool, argv))
                self.assertEqual((dec.action, dec.mode, dec.service), ("retry", "idempotent", "pip"), (tool, argv))

            for argv in (["list"], ["show", "requests"], ["freeze"], ["cache", "purge"], ["--version"]):
                prof, dec = self.reg.classify_command(tool, argv)
                self.assertIsNone(prof, (tool, argv))
                self.assertEqual(dec.action, "passthrough", (tool, argv))

            prof_pub, dec_pub = self.reg.classify_command(tool, ["publish"])
            self.assertEqual(prof_pub.name, "pip")
            self.assertEqual((dec_pub.action, dec_pub.mode), ("retry", "manual"))

    def test_docker_classification(self):
        self.assertEqual(DOCKER_PROFILE.proxy_strategy, "backoff_only")

        for argv in (
            ["pull", "alpine:latest"],
            ["--context", "default", "pull", "nginx:1.27"],
            ["image", "pull", "python:3.12-slim"],
            ["search", "postgres"],
            ["manifest", "inspect", "alpine:latest"],
            ["compose", "-f", "compose.yml", "pull"],
        ):
            prof, dec = self.reg.classify_command("docker", argv)
            self.assertEqual(prof.name, "docker", argv)
            self.assertEqual((dec.action, dec.mode, dec.service), ("retry", "idempotent", "docker"), argv)

        for argv in (
            ["build", "."],
            ["buildx", "build", "."],
            ["compose", "build"],
            ["login", "registry.example.com"],
        ):
            prof, dec = self.reg.classify_command("docker", argv)
            self.assertEqual(prof.name, "docker", argv)
            self.assertEqual((dec.action, dec.mode, dec.service), ("retry", "preconnect", "docker"), argv)

        for argv in (
            ["push", "org/app:latest"],
            ["image", "push", "org/app:latest"],
            ["compose", "push"],
            ["manifest", "push", "org/app:latest"],
            ["build", "--push", "."],
            ["buildx", "build", "--push", "."],
            ["buildx", "build", "--output", "type=image,push=true", "."],
            ["login", "--password-stdin"],
        ):
            prof, dec = self.reg.classify_command("docker", argv)
            self.assertEqual(prof.name, "docker", argv)
            self.assertEqual((dec.action, dec.mode), ("retry", "manual"), argv)

        for argv in (
            ["ps"],
            ["images"],
            ["logs", "web"],
            ["run", "--rm", "alpine", "echo", "hi"],
            ["compose", "ps"],
            ["logout"],
            ["--version"],
        ):
            prof, dec = self.reg.classify_command("docker", argv)
            self.assertIsNone(prof, argv)
            self.assertEqual(dec.action, "passthrough", argv)

    def test_error_classification_for_pkg_managers_and_docker(self):
        # Docker registry TLS / EOF / 429 / deterministic
        self.assertEqual(
            policy.classify_failure(
                "Error response from daemon: Get https://registry-1.docker.io/v2/: net/http: TLS handshake timeout",
                extra_transient_patterns=DOCKER_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=DOCKER_PROFILE.extra_deterministic_patterns,
            ),
            "network_preconnect",
        )
        self.assertEqual(
            policy.classify_failure(
                "unexpected EOF while pulling layer",
                extra_transient_patterns=DOCKER_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=DOCKER_PROFILE.extra_deterministic_patterns,
            ),
            "network_transfer",
        )
        self.assertEqual(
            policy.classify_failure(
                "toomanyrequests: You have reached your pull rate limit.",
                extra_transient_patterns=DOCKER_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=DOCKER_PROFILE.extra_deterministic_patterns,
            ),
            "ratelimit",
        )
        self.assertEqual(
            policy.classify_failure(
                "Error response from daemon: manifest for alpine:nope not found: manifest unknown",
                extra_transient_patterns=DOCKER_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=DOCKER_PROFILE.extra_deterministic_patterns,
            ),
            "client_error",
        )
        self.assertEqual(
            policy.classify_failure(
                "unauthorized: authentication required",
                extra_transient_patterns=DOCKER_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=DOCKER_PROFILE.extra_deterministic_patterns,
            ),
            "auth",
        )

        # npm/pnpm/uv/pip transient & deterministic
        self.assertEqual(
            policy.classify_failure(
                "npm ERR! code ECONNRESET",
                extra_transient_patterns=NPM_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=NPM_PROFILE.extra_deterministic_patterns,
            ),
            "network_transfer",
        )
        self.assertEqual(
            policy.classify_failure(
                "ERR_PNPM_FETCH_429 Too Many Requests",
                extra_transient_patterns=PNPM_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=PNPM_PROFILE.extra_deterministic_patterns,
            ),
            "ratelimit",
        )
        self.assertEqual(
            policy.classify_failure(
                "npm ERR! code E404 Not Found",
                extra_transient_patterns=NPM_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=NPM_PROFILE.extra_deterministic_patterns,
            ),
            "client_error",
        )
        self.assertEqual(
            policy.classify_failure(
                "ERROR: No matching distribution found for nonexistent-pkg==99.0",
                extra_transient_patterns=PIP_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=PIP_PROFILE.extra_deterministic_patterns,
            ),
            "client_error",
        )
        self.assertEqual(
            policy.classify_failure(
                "urllib3.exceptions.ReadTimeoutError: HTTPSConnectionPool(host='pypi.org', port=443): Read timed out.",
                extra_transient_patterns=PIP_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=PIP_PROFILE.extra_deterministic_patterns,
            ),
            "network_transfer",
        )
        self.assertTrue(policy.is_http_5xx("ERR_PNPM_FETCH_503 Service Unavailable"))
        self.assertTrue(policy.is_http_5xx("received unexpected HTTP status: 502 Bad Gateway"))

        # pip / requests / urllib3 / npm 真实 429 与 5xx 报错
        self.assertEqual(
            policy.classify_failure(
                "ERROR: HTTP error 429 while getting https://files.pythonhosted.org/packages/a.whl",
                extra_transient_patterns=PIP_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=PIP_PROFILE.extra_deterministic_patterns,
            ),
            "ratelimit",
        )
        self.assertEqual(
            policy.classify_failure(
                "ERROR: HTTP error 503 while getting https://files.pythonhosted.org/packages/a.whl",
                extra_transient_patterns=PIP_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=PIP_PROFILE.extra_deterministic_patterns,
            ),
            "network_transfer",
        )
        self.assertTrue(policy.is_http_5xx("ERROR: HTTP error 503 while getting https://pypi.org/simple/foo/"))
        self.assertEqual(
            policy.classify_failure(
                "502 Server Error: Bad Gateway for url: https://pypi.org/simple/requests/",
                extra_transient_patterns=PIP_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=PIP_PROFILE.extra_deterministic_patterns,
            ),
            "network_transfer",
        )
        self.assertTrue(policy.is_http_5xx("502 Server Error: Bad Gateway for url: https://pypi.org/simple/requests/"))
        self.assertEqual(
            policy.classify_failure(
                "HTTPSConnectionPool(host='pypi.org', port=443): too many 502 error responses",
                extra_transient_patterns=PIP_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=PIP_PROFILE.extra_deterministic_patterns,
            ),
            "network_transfer",
        )
        self.assertTrue(policy.is_http_5xx("too many 502 error responses"))
        self.assertEqual(
            policy.classify_failure(
                "npm ERR! code E429",
                extra_transient_patterns=NPM_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=NPM_PROFILE.extra_deterministic_patterns,
            ),
            "ratelimit",
        )
        self.assertEqual(
            policy.classify_failure(
                "npm ERR! code E503",
                extra_transient_patterns=NPM_PROFILE.extra_transient_patterns,
                extra_deterministic_patterns=NPM_PROFILE.extra_deterministic_patterns,
            ),
            "network_transfer",
        )
        self.assertTrue(policy.is_http_5xx("npm ERR! code E503"))

    def test_uv_and_pip_verbose_flag_not_treated_as_version(self):
        reg = default_registry()
        for tool, argv, expected_service in (
            ("uv", ["-v", "sync"], "uv"),
            ("uv", ["-vv", "add", "httpx"], "uv"),
            ("pip", ["-v", "install", "requests"], "pip"),
            ("pip3", ["-v", "install", "requests"], "pip"),
        ):
            prof, dec = reg.classify_command(tool, argv)
            self.assertIsNotNone(prof, f"{tool} {argv} 不应被误判为 passthrough")
            self.assertEqual(prof.name, expected_service)
            self.assertEqual((dec.action, dec.mode), ("retry", "idempotent"))

        for tool, argv in (("uv", ["-V"]), ("uv", ["--version"]), ("pip", ["-V"]), ("pip3", ["--version"])):
            prof, dec = reg.classify_command(tool, argv)
            self.assertIsNone(prof)
            self.assertEqual(dec.action, "passthrough")

    def test_user_services_toml_and_fallback_parser(self):
        sample = """
        # 用户自定义类目测试
        [services.npm]
        proxy_strategy = "selector_switch"
        default_proxy_group = "DevPackages"

        [services.corp-artifactory]
        hosts = [
            "artifacts.corp.example",
            "mirror.corp.example",
        ]
        proxy_strategy = "backoff_only"
        tools = ["corpcli"]
        idempotent_commands = ["fetch", "download"]
        manual_commands = ["publish"]
        local_commands = ["status"]
        extra_transient_patterns = ["corp gateway reset"]
        """
        # 同时验证纯标准库 Python 3.10 降级解析器
        parsed = _parse_simple_toml(sample)
        self.assertEqual(parsed["services"]["npm"]["default_proxy_group"], "DevPackages")
        self.assertEqual(
            parsed["services"]["corp-artifactory"]["hosts"],
            ["artifacts.corp.example", "mirror.corp.example"],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Path(tmpdir) / "services.toml"
            cfg.write_text(sample, encoding="utf-8")
            warn_buf = io.StringIO()
            reg = default_registry(config_path=cfg, warn_stream=warn_buf)
            self.assertEqual(warn_buf.getvalue(), "")

            # 内置 npm 覆盖了 proxy_strategy 与 default_proxy_group，仍保留内置 hosts 和 NpmClassifier
            npm_prof = reg.get_profile("npm")
            self.assertIsNotNone(npm_prof)
            self.assertEqual(npm_prof.proxy_strategy, "selector_switch")
            self.assertEqual(npm_prof.default_proxy_group, "DevPackages")
            self.assertEqual(npm_prof.probe_strategy, "stash_selector")
            self.assertTrue(npm_prof.matches_host("registry.npmjs.org"))

            # 自定义类目按工具和 URL 都能匹配
            corp_prof, corp_dec = reg.classify_command("corpcli", ["fetch", "pkg"])
            self.assertEqual(corp_prof.name, "corp-artifactory")
            self.assertEqual((corp_dec.action, corp_dec.mode), ("retry", "idempotent"))

            corp_pub_prof, corp_pub_dec = reg.classify_command("corpcli", ["publish"])
            self.assertEqual(corp_pub_prof.name, "corp-artifactory")
            self.assertEqual((corp_pub_dec.action, corp_pub_dec.mode), ("retry", "manual"))

            corp_loc_prof, corp_loc_dec = reg.classify_command("corpcli", ["status"])
            self.assertIsNone(corp_loc_prof)
            self.assertEqual(corp_loc_dec.action, "passthrough")

            url_prof, _ = reg.classify_command("curl", ["https://artifacts.corp.example/a.tgz"])
            self.assertEqual(url_prof.name, "corp-artifactory")

            # 格式错误时安全降级为内置类目并给出提示
            bad_cfg = Path(tmpdir) / "broken.toml"
            bad_cfg.write_text("[services.broken\nproxy_strategy = ", encoding="utf-8")
            warn_bad = io.StringIO()
            reg_bad = default_registry(config_path=bad_cfg, warn_stream=warn_bad)
            self.assertIn("降级", warn_bad.getvalue())
            self.assertIsNotNone(reg_bad.get_profile("npm"))
            self.assertIsNotNone(reg_bad.get_profile("docker"))

            # 部分非法配置项不影响其他合法配置项
            partial_cfg = Path(tmpdir) / "partial.toml"
            partial_cfg.write_text(
                '[services.bad]\nproxy_strategy = "invalid_mode"\n\n'
                '[services.good]\nhosts = ["good.example"]\nproxy_strategy = "backoff_only"\n',
                encoding="utf-8",
            )
            warn_partial = io.StringIO()
            reg_partial = default_registry(config_path=partial_cfg, warn_stream=warn_partial)
            self.assertIn("bad", warn_partial.getvalue())
            self.assertIsNone(reg_partial.get_profile("bad"))
            self.assertIsNotNone(reg_partial.get_profile("good"))


class PkgDockerNetretryIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root_tmp = Path(self.tmp.name)
        self.fake_bin = self.root_tmp / "fake-bin"
        self.fake_bin.mkdir()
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

    def _make_fake_cli(self, name: str, script_body: str) -> Path:
        path = self.fake_bin / name
        path.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return path

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        home_dir = self.root_tmp / "home"
        home_dir.mkdir(exist_ok=True)
        env = {
            "PATH": f"{self.fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(home_dir),
            "STASH_API": self.api,
            "STASH_API_SECRET": "test-secret",
            "STASH_PROXY_GROUP": "GitHub",
            "POST_SWITCH_DELAY": "0",
            "SWITCH_COOLDOWN_SEC": "0",
            "GITHUB_SWITCH_LOG_DIR": str(self.log_dir),
            "GITHUB_SWITCH_STATE_DIR": str(self.state_dir),
            "GITHUB_SWITCH_PYTHON": sys.executable,
            "PYTHONNOUSERSITE": "1",
        }
        if extra:
            env.update(extra)
        return env

    def _run_netretry(self, args: list[str], extra_env: dict[str, str] | None = None):
        return subprocess.run(
            [str(ROOT / "bin" / "netretry"), *args],
            env=self._base_env(extra_env),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def _stash_hits(self) -> int:
        with self.state.lock:
            return len(self.state.hits)

    def _stash_puts(self) -> int:
        with self.state.lock:
            return sum(1 for h in self.state.hits if h["method"] == "PUT")

    def test_catalog_lists_stage2_profiles(self):
        proc = self._run_netretry(["catalog", "list", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        names = [item["name"] for item in json.loads(proc.stdout)]
        for expected in ("github", "npm", "pnpm", "uv", "pip", "docker", "git-generic"):
            self.assertIn(expected, names)

    def test_npm_and_docker_backoff_only_never_touch_stash(self):
        # 1) npm install 遇 429 + Retry-After 退避恢复，0 次 Stash 访问
        npm_counter = self.root_tmp / "npm_count"
        self._make_fake_cli(
            "npm",
            "import os, sys\n"
            f"p = {str(npm_counter)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "if n == 1:\n"
            "    sys.stderr.write('npm ERR! HTTP 429 Too Many Requests\\nRetry-After: 0.05\\n')\n"
            "    sys.exit(1)\n"
            "print('npm-installed')\n",
        )
        res_npm = self.root_tmp / "npm.json"
        proc_npm = self._run_netretry(
            ["run", "--attempts", "3", "--base-delay", "0.02", "--json-result", str(res_npm), "--", "npm", "install"]
        )
        self.assertEqual(proc_npm.returncode, 0, proc_npm.stderr)
        data_npm = json.loads(res_npm.read_text())
        self.assertEqual(data_npm["service"], "npm")
        self.assertEqual(data_npm["proxy_strategy"], "backoff_only")
        self.assertEqual(data_npm["stop_reason"], "success")
        self.assertEqual(data_npm["attempts"], 2)
        self.assertEqual(data_npm["switches"], 0)
        self.assertEqual(self._stash_hits(), 0)

        # 2) docker pull 遇 unexpected EOF 退避恢复，0 次 Stash 访问
        docker_counter = self.root_tmp / "docker_count"
        self._make_fake_cli(
            "docker",
            "import os, sys\n"
            f"p = {str(docker_counter)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "if n == 1:\n"
            "    sys.stderr.write('Error response from daemon: unexpected EOF\\n')\n"
            "    sys.exit(1)\n"
            "print('pulled')\n",
        )
        res_docker = self.root_tmp / "docker.json"
        proc_docker = self._run_netretry(
            [
                "run",
                "--attempts",
                "3",
                "--base-delay",
                "0.02",
                "--json-result",
                str(res_docker),
                "--",
                "docker",
                "pull",
                "alpine:latest",
            ]
        )
        self.assertEqual(proc_docker.returncode, 0, proc_docker.stderr)
        data_docker = json.loads(res_docker.read_text())
        self.assertEqual(data_docker["service"], "docker")
        self.assertEqual(data_docker["proxy_strategy"], "backoff_only")
        self.assertEqual(data_docker["attempts"], 2)
        self.assertEqual(self._stash_hits(), 0)

        # 3) docker push 绝不自动重放
        push_counter = self.root_tmp / "push_count"
        self._make_fake_cli(
            "docker",
            "import os, sys\n"
            f"p = {str(push_counter)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "sys.stderr.write('Error response from daemon: unexpected EOF\\n')\n"
            "sys.exit(1)\n",
        )
        res_push = self.root_tmp / "docker_push.json"
        proc_push = self._run_netretry(
            [
                "run",
                "--attempts",
                "3",
                "--base-delay",
                "0.01",
                "--json-result",
                str(res_push),
                "--",
                "docker",
                "push",
                "org/app:latest",
            ]
        )
        self.assertEqual(proc_push.returncode, 1)
        self.assertEqual(push_counter.read_text().strip(), "1")
        data_push = json.loads(res_push.read_text())
        self.assertEqual(data_push["stop_reason"], "no_replay")
        self.assertEqual(self._stash_hits(), 0)

    def test_custom_services_toml_enables_selector_switch_and_broken_config_degrades(self):
        npm_counter = self.root_tmp / "npm_sw_count"
        self._make_fake_cli(
            "npm",
            "import os, sys\n"
            f"p = {str(npm_counter)!r}\n"
            "n = int(open(p).read()) + 1 if os.path.exists(p) else 1\n"
            "open(p, 'w').write(str(n))\n"
            "if n == 1:\n"
            "    sys.stderr.write('npm ERR! code ECONNRESET\\n')\n"
            "    sys.exit(1)\n"
            "print('switched-ok')\n",
        )
        cfg = self.root_tmp / "custom_services.toml"
        cfg.write_text(
            '[services.npm]\nproxy_strategy = "selector_switch"\ndefault_proxy_group = "GitHub"\n',
            encoding="utf-8",
        )
        res_sw = self.root_tmp / "npm_sw.json"
        proc_sw = self._run_netretry(
            ["run", "--attempts", "3", "--json-result", str(res_sw), "--", "npm", "install"],
            extra_env={"NETRETRY_SERVICES_CONFIG": str(cfg)},
        )
        self.assertEqual(proc_sw.returncode, 0, proc_sw.stderr)
        data_sw = json.loads(res_sw.read_text())
        self.assertEqual(data_sw["service"], "npm")
        self.assertEqual(data_sw["proxy_strategy"], "selector_switch")
        self.assertEqual(data_sw["switches"], 1)
        self.assertEqual(self._stash_puts(), 1)

        # 损坏的 services.toml 不阻断执行，安全降级回内置 backoff_only
        broken_cfg = self.root_tmp / "broken_services.toml"
        broken_cfg.write_text("[services.npm\nproxy_strategy = ???\n", encoding="utf-8")
        npm_counter.unlink()
        puts_before = self._stash_puts()
        res_deg = self.root_tmp / "npm_deg.json"
        proc_deg = self._run_netretry(
            ["run", "--attempts", "3", "--base-delay", "0.02", "--json-result", str(res_deg), "--", "npm", "install"],
            extra_env={"NETRETRY_SERVICES_CONFIG": str(broken_cfg)},
        )
        self.assertEqual(proc_deg.returncode, 0, proc_deg.stderr)
        self.assertIn("降级", proc_deg.stderr)
        data_deg = json.loads(res_deg.read_text())
        self.assertEqual(data_deg["proxy_strategy"], "backoff_only")
        self.assertEqual(data_deg["switches"], 0)
        self.assertEqual(self._stash_puts(), puts_before)

    def test_services_toml_prefers_netretry_dir_with_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            legacy = fake_home / ".config" / "net-retry" / "services.toml"
            primary = fake_home / ".config" / "netretry" / "services.toml"
            env = {"HOME": str(fake_home)}

            # Neither exists -> resolves to primary.
            path, explicit = resolve_user_config_path(env=env)
            self.assertEqual(path, primary)
            self.assertFalse(explicit)

            # Only legacy exists -> falls back to legacy.
            legacy.parent.mkdir(parents=True)
            legacy.write_text("", encoding="utf-8")
            path, explicit = resolve_user_config_path(env=env)
            self.assertEqual(path, legacy)
            self.assertFalse(explicit)

            # Both exist -> prefers primary ~/.config/netretry/services.toml.
            primary.parent.mkdir(parents=True)
            primary.write_text("", encoding="utf-8")
            path, explicit = resolve_user_config_path(env=env)
            self.assertEqual(path, primary)
            self.assertFalse(explicit)


if __name__ == "__main__":
    unittest.main()
