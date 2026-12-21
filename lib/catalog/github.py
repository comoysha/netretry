"""GitHub 服务类目（git / gh / brew）。"""
from __future__ import annotations

import os
from typing import Mapping

import policy
from catalog.registry import CommandClassifier, ServiceProfile
from git_probe import RealGitProbe

GITHUB_PROFILE = ServiceProfile(
    name="github",
    hosts=(
        "github.com",
        "githubusercontent.com",
        "githubassets.com",
        "ghcr.io",
    ),
    proxy_strategy="selector_switch",
    proxy_group_env="NETRETRY_PROXY_GROUP",
    fallback_proxy_group_envs=("STASH_PROXY_GROUP",),
    default_proxy_group="GitHub",
    probe_strategy="stash_selector",
)


class GitHubClassifier(CommandClassifier):
    service_name = "github"
    tools = ("git", "gh", "brew")
    priority = 10

    def classify(
        self,
        tool: str,
        argv: list[str],
        *,
        real: str = "",
        env: Mapping[str, str] | None = None,
        probe: policy.RemoteProbe | None = None,
    ) -> policy.Decision | None:
        env_dict = dict(os.environ if env is None else env)
        if tool == "git":
            git_probe = probe if probe is not None else RealGitProbe(real or "git", argv, env=env_dict)
            decision = policy.decide_git(
                argv,
                git_probe,
                host_matcher=GITHUB_PROFILE.matches_host,
                service_prefix="github",
            )
            if decision.action == "retry":
                return decision
            if decision.reason in ("not-github", "submodule-not-only-github"):
                # 非 GitHub 远端交给后续分类器（如 git-generic）处理。
                return None
            return decision
        if tool == "gh":
            return policy.decide_gh(argv, env_dict)
        if tool == "brew":
            return policy.decide_brew(argv, env_dict)
        return None
