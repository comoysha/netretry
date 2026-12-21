"""包管理器服务类目（npm / pnpm / uv / pip）。

默认 proxy_strategy 均为 backoff_only（适配 ♻️ 自动选择 分流池，遇 429/5xx/瞬时网络错误
执行 Retry-After + 指数退避，不触碰代理控制器）。若用户在 ~/.config/netretry/services.toml
中显式指定手动 Selector 组，引擎会自动按 selector_switch 执行。
"""
from __future__ import annotations

from typing import Mapping

import policy
from catalog.registry import CommandClassifier, ServiceProfile

_JS_TRANSIENT_PATTERNS = (
    r"\bECONNRESET\b",
    r"\bETIMEDOUT\b",
    r"\bEAI_AGAIN\b",
    r"\bENOTFOUND\b",
    r"\bECONNREFUSED\b",
    r"\bESOCKETTIMEDOUT\b",
    r"\bERR_SOCKET_TIMEOUT\b",
    r"\bERR_PNPM_FETCH_5\d\d\b",
    r"\bE5\d\d\b",
    r"\bERR_PNPM_META_FETCH_FAIL\b",
    r"socket hang up",
    r"FetchError",
    r"network timeout",
)

_JS_DETERMINISTIC_PATTERNS = (
    r"\bE404\b",
    r"\bE403\b",
    r"\bE401\b",
    r"\bERR_PNPM_FETCH_404\b",
    r"\bERR_PNPM_FETCH_403\b",
    r"\bERR_PNPM_FETCH_401\b",
    r"\bERESOLVE\b",
    r"\bEINTEGRITY\b",
    r"\bENEEDAUTH\b",
    r"\bEPUBLISHCONFLICT\b",
)

_PY_TRANSIENT_PATTERNS = (
    r"\bReadTimeoutError\b",
    r"\bConnectTimeoutError\b",
    r"\bNewConnectionError\b",
    r"\bMaxRetryError\b",
    r"\bChunkedEncodingError\b",
    r"\bIncompleteRead\b",
    r"\bSSLEOFError\b",
    r"\bProxyError\b",
    r"error sending request for url",
    r"connection closed before message completed",
    r"client error \(connect\)",
    r"reqwest::Error",
    r"\bHTTP error 5\d\d\b",
    r"\b5\d\d server error\b",
    r"too many 5\d\d error responses",
)

_PY_DETERMINISTIC_PATTERNS = (
    r"no matching distribution found",
    r"\bResolutionImpossible\b",
    r"could not find a version that satisfies",
    r"\b404 client error\b",
    r"\b403 client error\b",
    r"\b401 client error\b",
    r"\bHashMismatch\b",
    r"\bInvalidRequirement\b",
)

NPM_PROFILE = ServiceProfile(
    name="npm",
    hosts=(
        "registry.npmjs.org",
        "npmjs.org",
        "npmjs.com",
        "registry.npmmirror.com",
        "registry.yarnpkg.com",
    ),
    proxy_strategy="backoff_only",
    proxy_group_env="NETRETRY_NPM_PROXY_GROUP",
    default_proxy_group="",
    probe_strategy="none",
    extra_transient_patterns=_JS_TRANSIENT_PATTERNS,
    extra_deterministic_patterns=_JS_DETERMINISTIC_PATTERNS,
)

PNPM_PROFILE = ServiceProfile(
    name="pnpm",
    hosts=(
        "registry.npmjs.org",
        "npmjs.org",
        "registry.npmmirror.com",
    ),
    proxy_strategy="backoff_only",
    proxy_group_env="NETRETRY_PNPM_PROXY_GROUP",
    default_proxy_group="",
    probe_strategy="none",
    extra_transient_patterns=_JS_TRANSIENT_PATTERNS,
    extra_deterministic_patterns=_JS_DETERMINISTIC_PATTERNS,
)

UV_PROFILE = ServiceProfile(
    name="uv",
    hosts=(
        "pypi.org",
        "files.pythonhosted.org",
        "pypi.python.org",
    ),
    proxy_strategy="backoff_only",
    proxy_group_env="NETRETRY_UV_PROXY_GROUP",
    default_proxy_group="",
    probe_strategy="none",
    extra_transient_patterns=_PY_TRANSIENT_PATTERNS,
    extra_deterministic_patterns=_PY_DETERMINISTIC_PATTERNS,
)

PIP_PROFILE = ServiceProfile(
    name="pip",
    hosts=(
        "pypi.org",
        "files.pythonhosted.org",
        "pypi.python.org",
    ),
    proxy_strategy="backoff_only",
    proxy_group_env="NETRETRY_PIP_PROXY_GROUP",
    default_proxy_group="",
    probe_strategy="none",
    extra_transient_patterns=_PY_TRANSIENT_PATTERNS,
    extra_deterministic_patterns=_PY_DETERMINISTIC_PATTERNS,
)


_PY_HELP_VERSION_FLAGS = frozenset({"-h", "--help", "-V", "--version"})


def _extract_command_and_rest(
    argv: list[str],
    *,
    global_with_arg: set[str],
    help_version_flags: set[str] = frozenset({"-h", "--help", "-v", "--version", "-V"}),  # type: ignore[assignment]
) -> tuple[str, list[str], bool]:
    """跳过前置全局选项，提取首个子命令与后续参数；命中 help/version 标志返回 (\"\", [], True)。"""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if arg in help_version_flags:
            return "", [], True
        if arg in global_with_arg:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg, argv[i + 1 :], False
    if i < len(argv):
        return argv[i], argv[i + 1 :], False
    return "", [], False


def _first_positional(rest: list[str], *, opts_with_arg: set[str] = frozenset()) -> str:  # type: ignore[assignment]
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--":
            return rest[i + 1] if i + 1 < len(rest) else ""
        if arg in opts_with_arg:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg
    return ""


def _has_flag(argv: list[str], flags: set[str]) -> bool:
    for arg in argv:
        if arg == "--":
            break
        if arg in flags:
            return True
    return False


_NPM_GLOBAL_WITH_ARG = {"-C", "--prefix", "--registry", "--userconfig", "--cache", "-w", "--workspace"}
_NPM_LOCAL = {
    "help",
    "version",
    "config",
    "root",
    "prefix",
    "bin",
    "cache",
    "ls",
    "list",
    "ll",
    "la",
    "explain",
    "why",
    "pack",
    "link",
    "unlink",
    "run",
    "run-script",
    "start",
    "stop",
    "restart",
    "test",
    "t",
    "tst",
    "exec",
    "init",
    "pkg",
    "prune",
    "dedupe",
    "ddp",
    "find-dupes",
    "rebuild",
    "rb",
    "shrinkwrap",
    "completion",
    "doctor",
    "edit",
    "explore",
    "bugs",
    "docs",
    "home",
    "repo",
    "fund",
    "query",
    "sbom",
}
_NPM_IDEMPOTENT = {
    "install",
    "i",
    "in",
    "ins",
    "inst",
    "insta",
    "instal",
    "isnt",
    "isnta",
    "isntal",
    "add",
    "ci",
    "update",
    "up",
    "upgrade",
    "udpate",
    "fetch",
    "view",
    "v",
    "info",
    "show",
    "search",
    "s",
    "se",
    "find",
    "outdated",
    "ping",
    "whoami",
    "diff",
}
_NPM_MANUAL = {
    "publish",
    "unpublish",
    "deprecate",
    "login",
    "adduser",
    "logout",
    "token",
    "star",
    "unstar",
    "hook",
    "org",
}
_NPM_PRECONNECT = {
    "access",
    "owner",
    "team",
    "dist-tag",
    "profile",
}


class NpmClassifier(CommandClassifier):
    service_name = "npm"
    tools = ("npm",)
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
        if tool != "npm":
            return None
        if not argv:
            return policy.passthrough("no-command")
        if _has_flag(argv, {"--offline"}):
            return policy.passthrough("offline")
        cmd, rest, is_help = _extract_command_and_rest(argv, global_with_arg=_NPM_GLOBAL_WITH_ARG)
        if is_help:
            return policy.passthrough("local")
        if not cmd:
            return policy.passthrough("no-command")
        if cmd in _NPM_LOCAL:
            return policy.passthrough("local")
        if cmd == "audit":
            sub = _first_positional(rest)
            if sub == "fix":
                return policy.retry("preconnect", "npm-audit-fix", service="npm")
            return policy.retry("idempotent", "npm-audit", service="npm")
        if cmd in _NPM_IDEMPOTENT:
            return policy.retry("idempotent", f"npm-{cmd}", service="npm")
        if cmd in _NPM_MANUAL:
            return policy.retry("manual", f"npm-{cmd}", service="npm")
        if cmd in _NPM_PRECONNECT:
            sub = _first_positional(rest)
            if sub in ("ls", "list", "get", "ls-packages", "ls-collaborators"):
                return policy.retry("idempotent", f"npm-{cmd}-{sub}", service="npm")
            return policy.retry("preconnect", f"npm-{cmd}", service="npm")
        return policy.passthrough("unsupported-command")


_PNPM_GLOBAL_WITH_ARG = {"-C", "--dir", "-F", "--filter", "--store-dir", "--registry", "--config"}
_PNPM_LOCAL = {
    "help",
    "list",
    "ls",
    "why",
    "root",
    "bin",
    "config",
    "run",
    "start",
    "test",
    "exec",
    "init",
    "pack",
    "link",
    "unlink",
    "prune",
    "dedupe",
    "rebuild",
    "rb",
    "setup",
    "server",
    "licenses",
    "patch",
    "patch-commit",
    "patch-remove",
    "cat-file",
    "cat-index",
    "find-hash",
    "doctor",
}
_PNPM_IDEMPOTENT = {
    "install",
    "i",
    "add",
    "update",
    "up",
    "upgrade",
    "fetch",
    "view",
    "info",
    "show",
    "search",
    "outdated",
    "dlx",
    "create",
    "self-update",
    "import",
    "deploy",
}
_PNPM_MANUAL = {
    "publish",
    "unpublish",
    "deprecate",
    "login",
    "adduser",
    "logout",
    "token",
}


class PnpmClassifier(CommandClassifier):
    service_name = "pnpm"
    tools = ("pnpm",)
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
        if tool != "pnpm":
            return None
        if not argv:
            return policy.passthrough("no-command")
        if _has_flag(argv, {"--offline"}):
            return policy.passthrough("offline")
        cmd, rest, is_help = _extract_command_and_rest(argv, global_with_arg=_PNPM_GLOBAL_WITH_ARG)
        if is_help:
            return policy.passthrough("local")
        if not cmd:
            return policy.passthrough("no-command")
        if cmd == "store":
            sub = _first_positional(rest)
            if sub == "add":
                return policy.retry("idempotent", "pnpm-store-add", service="pnpm")
            return policy.passthrough("local")
        if cmd == "env":
            sub = _first_positional(rest)
            if sub in ("use", "add"):
                return policy.retry("idempotent", f"pnpm-env-{sub}", service="pnpm")
            return policy.passthrough("local")
        if cmd == "audit":
            if _has_flag(rest, {"--fix"}):
                return policy.retry("preconnect", "pnpm-audit-fix", service="pnpm")
            return policy.retry("idempotent", "pnpm-audit", service="pnpm")
        if cmd in _PNPM_LOCAL:
            return policy.passthrough("local")
        if cmd in _PNPM_IDEMPOTENT:
            return policy.retry("idempotent", f"pnpm-{cmd}", service="pnpm")
        if cmd in _PNPM_MANUAL:
            return policy.retry("manual", f"pnpm-{cmd}", service="pnpm")
        return policy.passthrough("unsupported-command")


_UV_GLOBAL_WITH_ARG = {
    "-C",
    "--directory",
    "--project",
    "--config-file",
    "--cache-dir",
    "-p",
    "--python",
    "--index-url",
    "--default-index",
    "--extra-index-url",
    "--index",
}
_UV_LOCAL = {
    "help",
    "version",
    "cache",
    "init",
    "venv",
    "tree",
    "format",
    "build",
    "run",
    "generate-shell-completion",
    "workspace",
}
_UV_IDEMPOTENT = {"sync", "add", "lock", "export", "upgrade"}
_UV_PIP_LOCAL = {"list", "show", "freeze", "check", "tree", "uninstall"}
_UV_PIP_IDEMPOTENT = {"install", "sync", "compile", "download"}
_UV_PYTHON_IDEMPOTENT = {"install", "upgrade"}
_UV_TOOL_IDEMPOTENT = {"install", "upgrade", "run"}


class UvClassifier(CommandClassifier):
    service_name = "uv"
    tools = ("uv",)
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
        if tool != "uv":
            return None
        if not argv:
            return policy.passthrough("no-command")
        if _has_flag(argv, {"--offline", "--no-network"}):
            return policy.passthrough("offline")
        cmd, rest, is_help = _extract_command_and_rest(
            argv,
            global_with_arg=_UV_GLOBAL_WITH_ARG,
            help_version_flags=_PY_HELP_VERSION_FLAGS,
        )
        if is_help:
            return policy.passthrough("local")
        if not cmd:
            return policy.passthrough("no-command")
        if cmd in _UV_LOCAL:
            return policy.passthrough("local")
        if cmd in ("publish", "auth"):
            return policy.retry("manual", f"uv-{cmd}", service="uv")
        if cmd in _UV_IDEMPOTENT:
            return policy.retry("idempotent", f"uv-{cmd}", service="uv")
        if cmd == "pip":
            sub = _first_positional(rest)
            if sub in _UV_PIP_LOCAL:
                return policy.passthrough("local")
            if sub in _UV_PIP_IDEMPOTENT:
                return policy.retry("idempotent", f"uv-pip-{sub}", service="uv")
            return policy.passthrough("unsupported-command")
        if cmd == "python":
            sub = _first_positional(rest)
            if sub in _UV_PYTHON_IDEMPOTENT:
                return policy.retry("idempotent", f"uv-python-{sub}", service="uv")
            return policy.passthrough("local")
        if cmd == "tool":
            sub = _first_positional(rest)
            if sub in _UV_TOOL_IDEMPOTENT:
                return policy.retry("idempotent", f"uv-tool-{sub}", service="uv")
            return policy.passthrough("local")
        if cmd == "self":
            sub = _first_positional(rest)
            if sub == "update":
                return policy.retry("idempotent", "uv-self-update", service="uv")
            return policy.passthrough("local")
        return policy.passthrough("unsupported-command")


_PIP_GLOBAL_WITH_ARG = {
    "--proxy",
    "--retries",
    "--timeout",
    "--exists-action",
    "--trusted-host",
    "--cert",
    "--client-cert",
    "--cache-dir",
    "--log",
    "--python",
    "-C",
    "-i",
    "--index-url",
    "--extra-index-url",
    "-f",
    "--find-links",
}
_PIP_LOCAL = {
    "help",
    "show",
    "freeze",
    "check",
    "config",
    "debug",
    "cache",
    "completion",
    "hash",
    "inspect",
    "uninstall",
}
_PIP_IDEMPOTENT = {"install", "download", "wheel", "index", "search", "lock"}
_PIP_MANUAL = {"upload", "publish"}


class PipClassifier(CommandClassifier):
    service_name = "pip"
    tools = ("pip", "pip3")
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
        if tool not in self.tools:
            return None
        if not argv:
            return policy.passthrough("no-command")
        if _has_flag(argv, {"--offline"}):
            return policy.passthrough("offline")
        cmd, rest, is_help = _extract_command_and_rest(
            argv,
            global_with_arg=_PIP_GLOBAL_WITH_ARG,
            help_version_flags=_PY_HELP_VERSION_FLAGS,
        )
        if is_help:
            return policy.passthrough("local")
        if not cmd:
            return policy.passthrough("no-command")
        if cmd == "list":
            if _has_flag(rest, {"-o", "--outdated", "-u", "--uptodate"}):
                return policy.retry("idempotent", "pip-list-remote", service="pip")
            return policy.passthrough("local")
        if cmd in _PIP_LOCAL:
            return policy.passthrough("local")
        if cmd in _PIP_IDEMPOTENT:
            return policy.retry("idempotent", f"pip-{cmd}", service="pip")
        if cmd in _PIP_MANUAL:
            return policy.retry("manual", f"pip-{cmd}", service="pip")
        return policy.passthrough("unsupported-command")


PKG_MANAGER_PROFILES = (NPM_PROFILE, PNPM_PROFILE, UV_PROFILE, PIP_PROFILE)
PKG_MANAGER_CLASSIFIERS = (NpmClassifier, PnpmClassifier, UvClassifier, PipClassifier)
