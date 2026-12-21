"""通用 Git 托管类目（非 GitHub 远端默认走 backoff_only，不触碰 Stash）。"""
from __future__ import annotations

import os
from typing import Mapping

import policy
from catalog.registry import CommandClassifier, ServiceProfile
from git_probe import RealGitProbe

GIT_GENERIC_PROFILE = ServiceProfile(
    name="git-generic",
    hosts=(),
    proxy_strategy="backoff_only",
    proxy_group_env="NETRETRY_GIT_PROXY_GROUP",
    default_proxy_group="",
    probe_strategy="none",
)


def _is_any_remote_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.strip()
    return bool(cleaned and not any(ch.isspace() for ch in cleaned))


class GitGenericClassifier(CommandClassifier):
    service_name = "git-generic"
    tools = ("git",)
    priority = 50

    def classify(
        self,
        tool: str,
        argv: list[str],
        *,
        real: str = "",
        env: Mapping[str, str] | None = None,
        probe: policy.RemoteProbe | None = None,
    ) -> policy.Decision | None:
        if tool != "git":
            return None
        env_dict = dict(os.environ if env is None else env)
        git_probe = probe if probe is not None else RealGitProbe(real or "git", argv, env=env_dict)
        return policy.decide_git(
            argv,
            git_probe,
            host_matcher=_is_any_remote_host,
            service_prefix="git-generic",
        )
