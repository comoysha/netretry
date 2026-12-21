"""容器 Docker 服务类目。

默认 proxy_strategy 为 backoff_only（适配 ♻️ 自动选择 分流池，遇 registry 429/5xx/TLS/EOF
执行 Retry-After + 指数退避，不触碰代理控制器）。支持在 ~/.config/netretry/services.toml
中显式覆盖为手动 Selector 组。
"""
from __future__ import annotations

from typing import Mapping

import policy
from catalog.registry import CommandClassifier, ServiceProfile

_DOCKER_TRANSIENT_PATTERNS = (
    r"unexpected EOF",
    r"TLS handshake timeout",
    r"error pulling image configuration",
    r"received unexpected HTTP status:\s*5\d\d",
    r"connection reset by peer",
    r"server misbehaving",
    r"error getting credentials",
)

_DOCKER_DETERMINISTIC_PATTERNS = (
    r"manifest unknown",
    r"pull access denied",
    r"repository does not exist",
    r"denied:\s*requested access to the resource is denied",
    r"invalid reference format",
    r"no matching manifest",
)

DOCKER_PROFILE = ServiceProfile(
    name="docker",
    hosts=(
        "registry-1.docker.io",
        "docker.io",
        "index.docker.io",
        "auth.docker.io",
        "registry.hub.docker.com",
        "gcr.io",
        "quay.io",
        "mcr.microsoft.com",
        "public.ecr.aws",
    ),
    proxy_strategy="backoff_only",
    proxy_group_env="NETRETRY_DOCKER_PROXY_GROUP",
    default_proxy_group="",
    probe_strategy="none",
    extra_transient_patterns=_DOCKER_TRANSIENT_PATTERNS,
    extra_deterministic_patterns=_DOCKER_DETERMINISTIC_PATTERNS,
)

_DOCKER_GLOBAL_WITH_ARG = {
    "-H",
    "--host",
    "-c",
    "--context",
    "--config",
    "-l",
    "--log-level",
    "--tlscacert",
    "--tlscert",
    "--tlskey",
}

_COMPOSE_OPTS_WITH_ARG = {
    "-f",
    "--file",
    "-p",
    "--project-name",
    "--env-file",
    "--profile",
    "--project-directory",
    "--ansi",
    "--progress",
    "--parallel",
}

_DOCKER_LOCAL = {
    "ps",
    "images",
    "container",
    "volume",
    "network",
    "inspect",
    "logs",
    "exec",
    "attach",
    "cp",
    "diff",
    "events",
    "export",
    "import",
    "info",
    "kill",
    "pause",
    "unpause",
    "port",
    "rename",
    "restart",
    "rm",
    "rmi",
    "start",
    "stats",
    "stop",
    "tag",
    "top",
    "update",
    "version",
    "wait",
    "system",
    "context",
    "config",
    "secret",
    "help",
    "logout",
    "run",
}


def _extract_subcommand(argv: list[str], opts_with_arg: set[str]) -> tuple[str, list[str], bool]:
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if arg in ("-h", "--help", "-v", "--version"):
            return "", [], True
        if arg in opts_with_arg:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg, argv[i + 1 :], False
    if i < len(argv):
        return argv[i], argv[i + 1 :], False
    return "", [], False


def _has_push_flag(rest: list[str]) -> bool:
    for idx, arg in enumerate(rest):
        if arg == "--":
            break
        if arg == "--push" or arg.startswith("--push=true"):
            return True
        if arg.startswith("--output=") and "push=true" in arg:
            return True
        if arg in ("-o", "--output") and idx + 1 < len(rest) and "push=true" in rest[idx + 1]:
            return True
    return False


class DockerClassifier(CommandClassifier):
    service_name = "docker"
    tools = ("docker",)
    priority = 30

    def classify(
        self,
        tool: str,
        argv: list[str],
        *,
        real: str = "",
        env: Mapping[str, str] | None = None,
        probe: policy.RemoteProbe | None = None,
    ) -> policy.Decision | None:
        del real, env, probe
        if tool != "docker":
            return None
        if not argv:
            return policy.passthrough("no-command")

        cmd, rest, is_help = _extract_subcommand(argv, _DOCKER_GLOBAL_WITH_ARG)
        if is_help:
            return policy.passthrough("local")
        if not cmd:
            return policy.passthrough("no-command")

        if cmd in _DOCKER_LOCAL:
            return policy.passthrough("local")

        if cmd in ("pull", "search"):
            return policy.retry("idempotent", f"docker-{cmd}", service="docker")

        if cmd == "push":
            return policy.retry("manual", "docker-push", service="docker")

        if cmd == "login":
            if "--password-stdin" in rest:
                return policy.retry("manual", "docker-login-stdin", service="docker")
            return policy.retry("preconnect", "docker-login", service="docker")

        if cmd == "build":
            if _has_push_flag(rest):
                return policy.retry("manual", "docker-build-push", service="docker")
            return policy.retry("preconnect", "docker-build", service="docker")

        if cmd == "buildx":
            sub, sub_rest, sub_help = _extract_subcommand(rest, {"--builder"})
            if sub_help or not sub:
                return policy.passthrough("local")
            if sub == "build":
                if _has_push_flag(sub_rest):
                    return policy.retry("manual", "docker-buildx-push", service="docker")
                return policy.retry("preconnect", "docker-buildx-build", service="docker")
            return policy.passthrough("local")

        if cmd == "image":
            sub, _sub_rest, sub_help = _extract_subcommand(rest, set())
            if sub_help or not sub:
                return policy.passthrough("local")
            if sub == "pull":
                return policy.retry("idempotent", "docker-image-pull", service="docker")
            if sub == "push":
                return policy.retry("manual", "docker-image-push", service="docker")
            if sub == "build":
                if _has_push_flag(_sub_rest):
                    return policy.retry("manual", "docker-image-build-push", service="docker")
                return policy.retry("preconnect", "docker-image-build", service="docker")
            return policy.passthrough("local")

        if cmd == "manifest":
            sub, _sub_rest, sub_help = _extract_subcommand(rest, set())
            if sub_help or not sub:
                return policy.passthrough("local")
            if sub == "inspect":
                return policy.retry("idempotent", "docker-manifest-inspect", service="docker")
            if sub == "push":
                return policy.retry("manual", "docker-manifest-push", service="docker")
            return policy.passthrough("local")

        if cmd == "compose":
            sub, sub_rest, sub_help = _extract_subcommand(rest, _COMPOSE_OPTS_WITH_ARG)
            if sub_help or not sub:
                return policy.passthrough("local")
            if sub == "pull":
                return policy.retry("idempotent", "docker-compose-pull", service="docker")
            if sub == "build":
                if _has_push_flag(sub_rest):
                    return policy.retry("manual", "docker-compose-build-push", service="docker")
                return policy.retry("preconnect", "docker-compose-build", service="docker")
            if sub == "push":
                return policy.retry("manual", "docker-compose-push", service="docker")
            return policy.passthrough("local")

        return policy.passthrough("unsupported-command")
