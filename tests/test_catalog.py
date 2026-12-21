#!/usr/bin/env python3
"""Service Catalog、通用 Git 路由、Retry-After 解析与扩展模式单元测试。不联网。"""
from __future__ import annotations

import datetime
import email.utils
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import policy
from catalog import (
    DEFAULT_BACKOFF_PROFILE,
    GIT_GENERIC_PROFILE,
    GITHUB_PROFILE,
    ServiceProfile,
    default_registry,
)


class FakeProbe(policy.RemoteProbe):
    def __init__(self, urls=None, default="origin", push=None):
        self.urls = urls or {}
        self.default_name = default
        self.push = push or {}

    def remotes(self):
        return list(self.urls)

    def fetch_url(self, name):
        return self.urls.get(name)

    def push_url(self, name):
        return self.push.get(name) or self.urls.get(name)

    def default_remote(self):
        return self.default_name if self.default_name in self.urls else None

    def instead_of(self, kind):
        del kind
        return []

    def submodule_urls(self):
        return None


class CatalogTests(unittest.TestCase):
    def test_profile_validation_and_host_matching(self):
        with self.assertRaises(ValueError):
            ServiceProfile(name="bad", proxy_strategy="unknown")
        with self.assertRaises(ValueError):
            ServiceProfile(name="")

        self.assertTrue(GITHUB_PROFILE.matches_host("github.com"))
        self.assertTrue(GITHUB_PROFILE.matches_host("api.github.com"))
        self.assertTrue(GITHUB_PROFILE.matches_host("ghcr.io"))
        self.assertFalse(GITHUB_PROFILE.matches_host("gitlab.com"))
        self.assertFalse(GITHUB_PROFILE.matches_host("notgithub.com"))

        self.assertEqual(GITHUB_PROFILE.resolve_proxy_group({}), "GitHub")
        self.assertEqual(GITHUB_PROFILE.resolve_proxy_group({"STASH_PROXY_GROUP": "CustomGH"}), "CustomGH")
        self.assertEqual(GIT_GENERIC_PROFILE.proxy_strategy, "backoff_only")

    def test_git_routing_github_vs_generic_vs_local(self):
        reg = default_registry()

        gh_probe = FakeProbe({"origin": "https://github.com/org/repo.git"})
        profile, decision = reg.classify_command("git", ["fetch", "origin"], probe=gh_probe)
        self.assertIsNotNone(profile)
        self.assertEqual(profile.name, "github")
        self.assertEqual(profile.proxy_strategy, "selector_switch")
        self.assertEqual((decision.action, decision.mode, decision.service), ("retry", "idempotent", "github"))

        gl_probe = FakeProbe({"origin": "https://gitlab.com/org/repo.git"})
        profile2, decision2 = reg.classify_command("git", ["fetch", "origin"], probe=gl_probe)
        self.assertIsNotNone(profile2)
        self.assertEqual(profile2.name, "git-generic")
        self.assertEqual(profile2.proxy_strategy, "backoff_only")
        self.assertEqual((decision2.action, decision2.mode, decision2.service), ("retry", "idempotent", "git-generic"))

        gl_push_profile, gl_push = reg.classify_command("git", ["push", "origin", "main"], probe=gl_probe)
        self.assertEqual(gl_push_profile.name, "git-generic")
        self.assertEqual((gl_push.action, gl_push.mode), ("retry", "preconnect"))

        local_profile, local_dec = reg.classify_command("git", ["status"], probe=gl_probe)
        self.assertIsNone(local_profile)
        self.assertEqual(local_dec.action, "passthrough")
        self.assertEqual(local_dec.reason, "local")

    def test_brew_and_gh_routing(self):
        reg = default_registry()

        p1, d1 = reg.classify_command("brew", ["update"])
        self.assertEqual(p1.name, "github")
        self.assertEqual((d1.action, d1.mode), ("retry", "idempotent"))

        p2, d2 = reg.classify_command("brew", ["install", "jq"])
        self.assertEqual(p2.name, "github")
        self.assertEqual((d2.action, d2.mode), ("retry", "preconnect"))

        p3, d3 = reg.classify_command("brew", ["--version"])
        self.assertIsNone(p3)
        self.assertEqual(d3.action, "passthrough")

        p4, d4 = reg.classify_command("gh", ["pr", "view", "1"], env={})
        self.assertEqual(p4.name, "github")
        self.assertEqual((d4.action, d4.mode), ("retry", "idempotent"))

    def test_explicit_service_and_url_matching(self):
        reg = default_registry()

        profile, decision = reg.classify_command("curl", ["https://api.github.com/zen"])
        self.assertEqual(profile.name, "github")
        self.assertEqual(decision.action, "retry")

        generic_profile, generic_dec = reg.classify_command("curl", ["https://example.com/data"])
        self.assertEqual(generic_profile, DEFAULT_BACKOFF_PROFILE)
        self.assertEqual(generic_profile.proxy_strategy, "backoff_only")
        self.assertEqual(generic_dec.action, "retry")

        explicit_profile, explicit_dec = reg.classify_command("my-tool", ["--flag"], service="github")
        self.assertEqual(explicit_profile.name, "github")
        self.assertEqual(explicit_dec.action, "retry")

        # 显式 --service github 跑非 GitHub 远端的 git push 时，应保留 preconnect 而非退化为 idempotent。
        gl_probe = FakeProbe({"origin": "https://gitlab.com/org/repo.git"})
        exp_git_prof, exp_git_dec = reg.classify_command(
            "git", ["push", "origin", "main"], service="github", probe=gl_probe
        )
        self.assertEqual(exp_git_prof.name, "github")
        self.assertEqual((exp_git_dec.action, exp_git_dec.mode, exp_git_dec.service), ("retry", "preconnect", "github"))

        with self.assertRaises(KeyError):
            reg.classify_command("my-tool", [], service="does-not-exist")

    def test_extra_patterns_and_retry_after_parsing(self):
        self.assertEqual(
            policy.classify_failure("upstream custom timeout", extra_transient_patterns=(r"custom timeout",)),
            "network_transfer",
        )
        self.assertEqual(
            policy.classify_failure("fatal schema mismatch", extra_deterministic_patterns=(r"schema mismatch",)),
            "client_error",
        )

        self.assertAlmostEqual(policy.parse_retry_after("HTTP 429\nRetry-After: 3\n", now=1000.0), 3.0)
        self.assertAlmostEqual(policy.parse_retry_after("X-RateLimit-Reset: 1012", now=1000.0), 12.0)
        self.assertAlmostEqual(policy.parse_retry_after("X-RateLimit-Reset: 900", now=1000.0), 0.0)

        future_dt = datetime.datetime.fromtimestamp(1025.0, tz=datetime.timezone.utc)
        http_date = email.utils.format_datetime(future_dt, usegmt=True)
        self.assertAlmostEqual(policy.parse_retry_after(f"Retry-After: {http_date}", now=1000.0), 25.0)
        self.assertIsNone(policy.parse_retry_after("no retry header here", now=1000.0))


if __name__ == "__main__":
    unittest.main()
