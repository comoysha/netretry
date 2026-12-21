#!/usr/bin/env python3
"""分类、目标和重试预算。不联网。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import policy
from git_probe import RealGitProbe


class FakeProbe(policy.RemoteProbe):
    def __init__(self, urls=None, default="origin", push=None, fetch_rules=None, push_rules=None, subs=None, fail=False):
        self.urls = urls or {}
        self.default_name = default
        self.push = push or {}
        self.fetch_rules = fetch_rules or []
        self.push_rules = push_rules or []
        self.subs = subs
        self.fail = fail

    def remotes(self):
        if self.fail:
            return None
        return list(self.urls)

    def fetch_url(self, name):
        return self.urls.get(name)

    def push_url(self, name):
        return self.push.get(name) or self.urls.get(name)

    def default_remote(self):
        if self.default_name in self.urls:
            return self.default_name
        return None

    def instead_of(self, kind):
        if kind == "push":
            return list(self.push_rules)
        return list(self.fetch_rules)

    def submodule_urls(self):
        return self.subs


class ClassifyTests(unittest.TestCase):
    def test_auth_and_permission_are_not_network(self):
        samples = [
            "fatal: unable to access 'https://user:LOCALTESTSECRET@github.com/a/b.git/': The requested URL returned error: 401",
            "HTTP 401: Bad credentials (https://api.github.com/user)",
            "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.\nPlease make sure you have the correct access rights",
            "fatal: Authentication timed out",
            "support for password authentication was removed",
            "The requested URL returned error: 403",
            "fatal: unable to access 'https://github.com/a/b.git/': The requested URL returned error: 404",
        ]
        for sample in samples:
            kind = policy.classify_failure(sample)
            self.assertNotIn(kind, ("network_preconnect", "network_transfer"), sample)

    def test_rate_limit_is_not_network_even_with_403(self):
        text = "HTTP 403: You have exceeded a secondary rate limit. Please wait a few minutes."
        self.assertEqual(policy.classify_failure(text), "ratelimit")
        self.assertEqual(policy.classify_failure("HTTP 429: API rate limit exceeded"), "ratelimit")

    def test_broad_old_patterns_do_not_match_by_themselves(self):
        self.assertEqual(policy.classify_failure("fatal: unable to access 'https://github.com/a/b.git/'"), "other")
        self.assertEqual(policy.classify_failure("the editor hit EOF"), "other")
        self.assertEqual(policy.classify_failure(""), "other")

    def test_preconnect_and_transfer(self):
        refused = "fatal: unable to access 'https://github.com/a/b.git/': Failed to connect to github.com port 443: Connection refused"
        self.assertEqual(policy.classify_failure(refused), "network_preconnect")
        timed = "fatal: unable to access 'https://github.com/a/b.git/': Failed to connect to github.com port 443 after 10 ms: Operation timed out"
        self.assertEqual(policy.classify_failure(timed), "network_preconnect")
        kex = "kex_exchange_identification: Connection closed by remote host\nfatal: Could not read from remote repository."
        self.assertEqual(policy.classify_failure(kex), "network_preconnect")
        reset = "error: RPC failed; curl 56 Recv failure: Connection reset by peer\nfatal: early EOF"
        self.assertEqual(policy.classify_failure(reset), "network_transfer")
        both = "Failed to connect to github.com\nRecv failure: Connection reset by peer"
        self.assertEqual(policy.classify_failure(both), "network_transfer")
        self.assertEqual(policy.classify_failure("HTTP 502: Bad Gateway"), "network_transfer")


class HostTests(unittest.TestCase):
    def test_hosts(self):
        self.assertTrue(policy.host_is_github("github.com"))
        self.assertTrue(policy.host_is_github("api.github.com"))
        self.assertTrue(policy.host_is_github("objects.githubusercontent.com"))
        self.assertTrue(policy.host_is_github("ghcr.io"))
        self.assertFalse(policy.host_is_github("notgithub.com"))
        self.assertFalse(policy.host_is_github("github.com.evil.example"))
        self.assertFalse(policy.host_is_github("gitlab.com"))
        self.assertFalse(policy.host_is_github("1.2.3.4"))


class DecideTests(unittest.TestCase):
    def test_local_git_passthrough(self):
        probe = FakeProbe({"origin": "https://github.com/a/b.git"})
        for argv in (["status"], ["-C", "/tmp/repo", "commit", "-m", "x"], ["--version"], ["diff", "--", "my file"]):
            decision = policy.decide_git(argv, probe)
            self.assertEqual(decision.action, "passthrough", argv)

    def test_github_fetch_and_non_github(self):
        github = FakeProbe({"origin": "https://github.com/a/b.git", "upstream": "https://gitlab.com/a/b.git"})
        fetch = policy.decide_git(["fetch", "origin"], github)
        self.assertEqual((fetch.action, fetch.mode), ("retry", "idempotent"))
        other = policy.decide_git(["fetch", "upstream"], github)
        self.assertEqual(other.action, "passthrough")
        mixed = policy.decide_git(["fetch", "--all"], github)
        self.assertEqual(mixed.action, "passthrough")
        explicit = policy.decide_git(["ls-remote", "https://github.com/a/b.git"], github)
        self.assertEqual(explicit.mode, "idempotent")
        depth = policy.decide_git(["fetch", "--depth", "1", "upstream"], github)
        self.assertEqual(depth.action, "passthrough")

    def test_push_uses_push_url_and_push_instead_of(self):
        probe = FakeProbe(
            {"origin": "https://github.com/a/b.git"},
            push={"origin": "https://gitlab.com/a/b.git"},
        )
        decision = policy.decide_git(["push", "origin", "HEAD"], probe)
        self.assertEqual(decision.action, "passthrough")

        rewritten = FakeProbe(
            {"origin": "https://github.com/a/b.git"},
            push_rules=[("https://gitlab.com/", "https://github.com/")],
        )
        pushed = policy.decide_git(["push"], rewritten)
        self.assertEqual(pushed.action, "passthrough")
        fetched = policy.decide_git(["fetch"], rewritten)
        self.assertEqual(fetched.action, "retry")

    def test_instead_of_to_github(self):
        probe = FakeProbe(
            {"origin": "https://example.test/a/b.git"},
            fetch_rules=[("https://github.com/", "https://example.test/")],
        )
        decision = policy.decide_git(["fetch"], probe)
        self.assertEqual((decision.action, decision.mode), ("retry", "idempotent"))

    def test_clone_dest_and_unknown_remote(self):
        probe = FakeProbe({"origin": "https://github.com/a/b.git"}, fail=True)
        clone = policy.decide_git(["clone", "--depth", "1", "https://github.com/a/b.git", "my dir"], probe)
        self.assertEqual(clone.action, "retry")
        self.assertEqual(clone.mode, "clone")
        self.assertEqual(clone.dest, str(Path.cwd() / "my dir"))
        unknown = policy.decide_git(["fetch"], probe)
        self.assertEqual(unknown.action, "passthrough")

    def test_clone_destination_follows_repeated_chdir(self):
        probe = FakeProbe()
        with tempfile.TemporaryDirectory() as directory:
            nested = Path(directory) / "nested"
            nested.mkdir()
            argv = ["-C", directory, "-Cnested", "clone", "https://github.com/a/b.git", "checkout"]
            decision = policy.decide_git(argv, probe)
            self.assertEqual(decision.dest, str(nested.resolve() / "checkout"))
            invalid = policy.decide_git(["-C", str(nested / "missing"), "clone", "https://github.com/a/b.git"], probe)
            self.assertEqual(invalid.action, "passthrough")

    def test_pull_is_not_idempotent(self):
        probe = FakeProbe({"origin": "https://github.com/a/b.git"})
        decision = policy.decide_git(["pull", "--rebase", "origin", "main"], probe)
        self.assertEqual(decision.mode, "preconnect")

    def test_gh_compact_fields_imply_post(self):
        for flag in ("-ftitle=x", "-Fquery=mutation { x }", "--field=title=x", "--raw-field=title=x"):
            with self.subTest(flag=flag):
                decision = policy.decide_gh(["api", "/repos/a/b/issues", flag])
                self.assertEqual(decision.mode, "preconnect")
        explicit_get = policy.decide_gh(["api", "/repos/a/b/issues", "-ftitle=x", "--method=GET"])
        self.assertEqual(explicit_get.mode, "idempotent")
        explicit_post = policy.decide_gh(["api", "/repos/a/b/issues", "-Fquery=x", "-XPOST"])
        self.assertEqual(explicit_post.mode, "preconnect")

    def test_gh_read_write_and_enterprise(self):
        view = policy.decide_gh(["pr", "view", "1"])
        self.assertEqual(view.mode, "idempotent")
        create = policy.decide_gh(["pr", "create", "--title", "x"])
        self.assertEqual(create.mode, "preconnect")
        get = policy.decide_gh(["api", "/user"])
        self.assertEqual(get.mode, "idempotent")
        post = policy.decide_gh(["api", "-X", "POST", "/repos/a/b/issues"])
        self.assertEqual(post.mode, "preconnect")
        field = policy.decide_gh(["api", "-f", "title=x", "/repos/a/b/issues"])
        self.assertEqual(field.mode, "preconnect")
        login = policy.decide_gh(["auth", "login"])
        self.assertEqual(login.mode, "manual")
        enterprise = policy.decide_gh(["pr", "view", "1"], {"GH_HOST": "ghe.example.com"})
        self.assertEqual(enterprise.action, "passthrough")
        flag = policy.decide_gh(["--hostname", "ghe.example.com", "pr", "view", "1"])
        self.assertEqual(flag.action, "passthrough")
        other = policy.decide_gh(["api", "https://gitlab.com/api/v4/projects"])
        self.assertEqual(other.action, "passthrough")
        local = policy.decide_gh(["help"])
        self.assertEqual(local.action, "passthrough")


class PlanTests(unittest.TestCase):
    def plan(self, **kwargs):
        base = dict(mode="idempotent", kind="network_transfer", attempt=1, max_tries=5, extra_left=1, clone_blocked=False)
        base.update(kwargs)
        return policy.failure_plan(**base)

    def test_reads_retry_and_stop_at_cap(self):
        self.assertTrue(self.plan(attempt=1)["replay"])
        self.assertTrue(self.plan(attempt=1)["switch"])
        last = self.plan(attempt=5, max_tries=5)
        self.assertFalse(last["replay"])
        self.assertFalse(last["switch"])
        self.assertEqual(last["outcome"], "exhausted")

    def test_auth_never_switches(self):
        plan = self.plan(kind="auth")
        self.assertEqual(plan["outcome"], "non_network")
        self.assertFalse(plan["switch"])
        self.assertFalse(self.plan(kind="ratelimit")["switch"])
        self.assertFalse(self.plan(kind="client_error")["switch"])

    def test_writes_do_not_replay_transfer(self):
        plan = self.plan(mode="preconnect", kind="network_transfer")
        self.assertFalse(plan["replay"])
        self.assertTrue(plan["switch"])
        self.assertEqual(plan["outcome"], "no_replay")
        again = self.plan(mode="preconnect", kind="network_preconnect", attempt=1, extra_left=1)
        self.assertTrue(again["replay"])
        done = self.plan(mode="preconnect", kind="network_preconnect", attempt=2, extra_left=0)
        self.assertFalse(done["replay"])
        self.assertFalse(done["switch"])

    def test_clone_blocked_after_directory_exists(self):
        blocked = self.plan(mode="clone", kind="network_transfer", clone_blocked=True)
        self.assertFalse(blocked["replay"])
        self.assertTrue(blocked["switch"])
        self.assertFalse(self.plan(mode="clone", kind="network_preconnect", clone_blocked=True)["replay"])
        open_clone = self.plan(mode="clone", kind="network_transfer", clone_blocked=False)
        self.assertTrue(open_clone["replay"])

    def test_manual_never_replays(self):
        plan = self.plan(mode="manual", kind="network_preconnect")
        self.assertFalse(plan["replay"])
        self.assertTrue(plan["switch"])

    def test_clamp(self):
        self.assertEqual(policy.clamp_int("99", 5, 1, 8), 8)
        self.assertEqual(policy.clamp_int("0", 5, 1, 8), 1)
        self.assertEqual(policy.clamp_int("nope", 5, 1, 8), 5)


class NodeTests(unittest.TestCase):
    def test_skips_direct_and_junk(self):
        names = policy.usable_nodes(["node-a", "DIRECT", "套餐到期", "node-b", "GitHub"], "GitHub")
        self.assertEqual(names, ["node-a", "node-b"])
        self.assertEqual(policy.next_node(names, "node-a"), "node-b")
        self.assertEqual(policy.next_node(names, "node-b"), "node-a")
        self.assertIsNotNone(policy.group_is_switchable("GLOBAL", "Selector"))
        self.assertIsNotNone(policy.group_is_switchable("GitHub", "URLTest"))
        self.assertIsNotNone(policy.group_is_switchable("GitHub", ""))
        self.assertIsNotNone(policy.group_is_switchable("GitHub", None))
        self.assertIsNone(policy.group_is_switchable("GitHub", "Selector"))
        self.assertIsNone(policy.group_is_switchable("GitHub", "selector"))


class RealGitProbeTests(unittest.TestCase):
    def test_command_line_config_context_is_preserved(self):
        git = shutil.which("git") or "/usr/bin/git"
        with tempfile.TemporaryDirectory() as repo:
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env.update(HOME=repo, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            subprocess.run([git, "-c", "init.defaultBranch=main", "init", repo], env=env, check=True, capture_output=True)
            subprocess.run([git, "-C", repo, "remote", "add", "origin", "https://github.com/a/b.git"], env=env, check=True)
            env["TEST_REMOTE_URL"] = "https://github.com/"
            forms = [
                ["-c", "url.https://gitlab.com/.insteadOf=https://github.com/"],
                ["-curl.https://gitlab.com/.insteadOf=https://github.com/"],
                ["--config-env", "url.https://gitlab.com/.insteadOf=TEST_REMOTE_URL"],
                ["--config-env=url.https://gitlab.com/.insteadOf=TEST_REMOTE_URL"],
                ["-c", "url.https://gitlab.com/.insteadOf=https://github.com/"],
            ]
            for options in forms:
                with self.subTest(options=options):
                    argv = ["-C", repo, *options, "fetch", "origin"]
                    probe = RealGitProbe(git, argv, env=env)
                    self.assertEqual(policy.decide_git(argv, probe).action, "passthrough")
            argv = ["-C", repo, "-c", "remote.origin.url=https://github.com/a/b.git", "fetch", "origin"]
            self.assertEqual(policy.decide_git(argv, RealGitProbe(git, argv, env=env)).action, "retry")

    def test_fetch_uses_first_url_and_push_checks_every_url(self):
        git = shutil.which("git") or "/usr/bin/git"
        with tempfile.TemporaryDirectory() as repo:
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env.update(HOME=repo, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            def local(*args):
                return subprocess.check_output([git, "-C", repo, *args], env=env, text=True).strip()
            subprocess.run([git, "-c", "init.defaultBranch=main", "init", repo], env=env, check=True, capture_output=True)
            local("remote", "add", "origin", "https://gitlab.com/a/b.git")
            local("remote", "set-url", "--add", "origin", "https://github.com/a/b.git")
            def decision(command):
                argv = ["-C", repo, command, "origin"]
                return policy.decide_git(argv, RealGitProbe(git, argv, env=env))
            self.assertEqual(local("remote", "get-url", "origin"), "https://gitlab.com/a/b.git")
            self.assertEqual(decision("fetch").action, "passthrough")
            local("config", "--replace-all", "remote.origin.url", "https://github.com/a/b.git")
            local("remote", "set-url", "--add", "origin", "https://gitlab.com/a/b.git")
            self.assertEqual(local("remote", "get-url", "origin"), "https://github.com/a/b.git")
            self.assertEqual(decision("fetch").action, "retry")
            self.assertEqual(decision("push").action, "passthrough")
            local("config", "remote.origin.pushurl", "https://github.com/a/b.git")
            local("config", "--add", "remote.origin.pushurl", "https://gitlab.com/a/b.git")
            self.assertEqual(decision("push").action, "passthrough")

    def test_default_push_remote_precedence(self):
        git = shutil.which("git") or "/usr/bin/git"
        with tempfile.TemporaryDirectory() as repo:
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env.update(HOME=repo, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            def local(*args):
                return subprocess.check_output([git, "-C", repo, *args], env=env, text=True).strip()
            subprocess.run([git, "-c", "init.defaultBranch=main", "init", repo], env=env, check=True, capture_output=True)
            local("remote", "add", "origin", "https://github.com/a/b.git")
            local("remote", "add", "other", "https://gitlab.com/a/b.git")
            local("config", "branch.main.remote", "origin")
            local("config", "remote.pushDefault", "other")
            local("config", "push.default", "current")
            argv = ["-C", repo, "push"]
            self.assertEqual(policy.decide_git(argv, RealGitProbe(git, argv, env=env)).action, "passthrough")
            local("config", "branch.main.pushRemote", "origin")
            self.assertEqual(policy.decide_git(argv, RealGitProbe(git, argv, env=env)).action, "retry")
            local("config", "branch.main.pushRemote", "other")
            local("config", "remote.pushDefault", "origin")
            self.assertEqual(policy.decide_git(argv, RealGitProbe(git, argv, env=env)).action, "passthrough")

    def test_effective_remote_urls_are_not_rewritten_twice(self):
        git = shutil.which("git") or "/usr/bin/git"
        with tempfile.TemporaryDirectory() as repo:
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env.update(HOME=repo, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            subprocess.run([git, "-c", "init.defaultBranch=main", "init", repo], env=env, check=True, capture_output=True)
            for args in (["remote", "add", "origin", "https://example.test/a/b.git"],
                         ["config", "url.https://github.com/.insteadOf", "https://example.test/"],
                         ["config", "url.https://gitlab.com/.insteadOf", "https://github.com/"]):
                subprocess.run([git, "-C", repo, *args], env=env, check=True, capture_output=True)
            effective = subprocess.check_output([git, "-C", repo, "remote", "get-url", "origin"], env=env, text=True).strip()
            self.assertEqual(effective, "https://github.com/a/b.git")
            argv = ["-C", repo, "fetch", "origin"]
            self.assertEqual(policy.decide_git(argv, RealGitProbe(git, argv, env=env)).action, "retry")

    def test_local_instead_of_is_applied(self):
        git = "git"
        with tempfile.TemporaryDirectory() as repo:
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env["PATH"] = os.environ.get("PATH", "")
            env["HOME"] = repo
            env["GIT_CONFIG_GLOBAL"] = os.devnull
            env["GIT_CONFIG_SYSTEM"] = os.devnull
            env["GIT_CONFIG_NOSYSTEM"] = "1"
            subprocess.check_call(
                [git, "-c", "init.defaultBranch=main", "init"],
                cwd=repo,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.check_call(
                [git, "remote", "add", "origin", "https://example.test/a/b.git"],
                cwd=repo,
                env=env,
            )
            subprocess.check_call(
                [git, "config", "url.https://github.com/.insteadOf", "https://example.test/"],
                cwd=repo,
                env=env,
            )
            probe = RealGitProbe(git, ["-C", repo, "fetch"], env=env)
            decision = policy.decide_git(["-C", repo, "fetch"], probe)
        self.assertEqual(decision.action, "retry")
        self.assertEqual(decision.mode, "idempotent")

    def test_provider_key_dynamic_extraction(self):
        self.assertEqual(policy.provider_key("a1", {"address": "a1.edge.alpha.example:443"}), "alpha.example")
        self.assertEqual(policy.provider_key("a2", {"address": "https://a2.node.alpha.example/x"}), "alpha.example")
        self.assertEqual(policy.provider_key("u1", {"address": "jp1.provider-x.co.uk"}), "provider-x.co.uk")
        self.assertEqual(policy.provider_key("s1", {"server": "node1.beta.example"}), "beta.example")
        self.assertEqual(policy.provider_key("ip1", {"address": "203.0.113.10:443"}), "")
        self.assertEqual(policy.provider_key("ip6", {"address": "[2001:db8::1]:443"}), "")
        self.assertEqual(policy.provider_key("bad", {"address": "http://[invalid"}), "")
        self.assertEqual(policy.provider_key("short", {"address": "localhost"}), "")
        self.assertEqual(policy.provider_key("none", None), "")

    def test_rank_candidates_cross_provider_avoidance_and_fallback(self):
        names = ["a1", "a2", "a3", "b1", "b2", "c1"]
        meta = {
            "a1": {"address": "a1.alpha.example"},
            "a2": {"address": "a2.alpha.example"},
            "a3": {"address": "a3.alpha.example"},
            "b1": {"address": "b1.beta.example"},
            "b2": {"address": "b2.beta.example"},
            "c1": {"address": "c1.gamma.example"},
        }
        # 跨上游优先，并按不同上游交错（b1 -> c1 -> b2），随后才是同源节点。
        self.assertEqual(
            policy.rank_candidates(names, "a1", proxies_meta=meta, now_ts=1000.0, fail_ttl_sec=120),
            ["b1", "c1", "b2", "a2", "a3"],
        )
        # b1 处于避让期时跳过 b1；c1 过期后重新回到候选前列。
        failed = {"b1": 950.0, "c1": 800.0}
        self.assertEqual(
            policy.rank_candidates(names, "a1", proxies_meta=meta, failed=failed, now_ts=1000.0, fail_ttl_sec=120),
            ["b2", "c1", "a2", "a3"],
        )
        # 全部节点都在避让期时回退到原始 (index + 1) % len(names) 顺序。
        all_failed = {n: 990.0 for n in names}
        self.assertEqual(
            policy.rank_candidates(names, "a1", proxies_meta=meta, failed=all_failed, now_ts=1000.0, fail_ttl_sec=120),
            ["a2", "a3", "b1", "b2", "c1"],
        )
        # fail_ttl_sec=0 关闭避让。
        self.assertEqual(
            policy.rank_candidates(names, "a1", proxies_meta=meta, failed=all_failed, now_ts=1000.0, fail_ttl_sec=0),
            ["b1", "c1", "b2", "a2", "a3"],
        )
        # 无元数据且无失败记录时保持顺序轮询。
        self.assertEqual(
            policy.rank_candidates(["n1", "n2", "n3"], "n2", now_ts=1000.0),
            ["n3", "n1"],
        )


if __name__ == "__main__":
    unittest.main()
