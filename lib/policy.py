"""通用网络失败分类与重试策略纯逻辑。不联网，不读取本机代理配置。"""
from __future__ import annotations

import datetime
import email.utils
import ipaddress
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, Mapping
from urllib.parse import urlparse

# 只认这些主机。子串匹配会把 notgithub.com 误判成 GitHub。
_GITHUB_SUFFIXES = (
    "github.com",
    "githubusercontent.com",
    "githubassets.com",
    "ghcr.io",
)


def _normalize_host(host: str | None) -> str | None:
    if not host:
        return None
    name = host.strip().lower().rstrip(".")
    if not name or name.startswith("["):
        return None
    if "://" in name:
        name = name.split("://", 1)[1]
    if "@" in name:
        name = name.rsplit("@", 1)[1]
    name = name.split("/")[0]
    # 去掉单个端口。IPv6 字面量含多个冒号，不按普通域名后缀匹配。
    if name.count(":") == 1:
        name = name.split(":", 1)[0]
    if not name or any(ch.isspace() for ch in name):
        return None
    return name


def host_matches_suffixes(host: str | None, suffixes: tuple[str, ...] | list[str]) -> bool:
    name = _normalize_host(host)
    if not name:
        return False
    for raw_suffix in suffixes:
        suffix = raw_suffix.strip().lower().lstrip(".").rstrip(".")
        if not suffix:
            continue
        if name == suffix or name.endswith("." + suffix):
            return True
    return False


def host_is_github(host: str | None) -> bool:
    return host_matches_suffixes(host, _GITHUB_SUFFIXES)


_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SCP_RE = re.compile(r"^[^/\s:@]+@[^/\s:]+:\S+$")


def looks_like_git_url(value: str) -> bool:
    text = value.strip()
    if not text or text.startswith("-"):
        return False
    if _URL_RE.match(text):
        return True
    return _SCP_RE.match(text) is not None


def extract_host(value: str) -> str | None:
    text = value.strip()
    if not text:
        return None
    if _URL_RE.match(text):
        rest = text.split("://", 1)[1]
        if "@" in rest:
            rest = rest.rsplit("@", 1)[1]
        hostport = rest.split("/", 1)[0]
        if hostport.startswith("["):
            end = hostport.find("]")
            if end != -1:
                return hostport[1:end]
        return hostport.split(":", 1)[0] or None
    if _SCP_RE.match(text):
        return text.split("@", 1)[1].split(":", 1)[0]
    return None


def match_instead_of(url: str, rules: list[tuple[str, str]]) -> str | None:
    """rules 是 (替换成的前缀, 被替换的前缀)，最长匹配优先。没有命中时返回 None。"""
    best: tuple[str, str] | None = None
    for base, prefix in rules:
        if prefix and url.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, base)
    if best is None:
        return None
    prefix, base = best
    return base + url[len(prefix) :]


def apply_instead_of(url: str, rules: list[tuple[str, str]]) -> str:
    return match_instead_of(url, rules) or url


# 认证 / 权限优先于任何网络字样。"Could not read from remote repository"
# 会跟在公钥失败后面，不能单独当成断线。
_AUTH_RES = (
    re.compile(r"bad credentials", re.I),
    re.compile(r"authentication (failed|required|timed out)", re.I),
    re.compile(r"could not read username", re.I),
    re.compile(r"terminal prompts disabled", re.I),
    re.compile(r"permission denied \(publickey\)", re.I),
    re.compile(r"support for password authentication was removed", re.I),
    re.compile(r"invalid username or (token|password)", re.I),
    re.compile(r"must authenticate", re.I),
    re.compile(r"\bHTTP 401\b", re.I),
    re.compile(r"returned error:\s*401\b", re.I),
    re.compile(r"the key you are authenticating with has been marked as read only", re.I),
    re.compile(r"unauthorized:\s*authentication required", re.I),
)

_RATE_RES = (
    re.compile(r"secondary rate limit", re.I),
    re.compile(r"rate limit", re.I),
    re.compile(r"too many requests", re.I),
    re.compile(r"\btoomanyrequests\b", re.I),
    re.compile(r"\bHTTP(?:\s+error)?\s+429\b", re.I),
    re.compile(r"\bE429\b", re.I),
    re.compile(r"returned error:\s*429\b", re.I),
    re.compile(r"\bstatus(?:\s+code)?\s+429\b", re.I),
    re.compile(r"\bERR_PNPM_FETCH_429\b", re.I),
)

_CLIENT_RES = (
    re.compile(r"\bHTTP 4\d\d\b", re.I),
    re.compile(r"returned error:\s*4\d\d\b", re.I),
    re.compile(r"\bstatus code 4\d\d\b", re.I),
)

# 已经开始传数据，或只是笼统的“连不上”。写操作不能因此自动重放。
_TRANSFER_RES = (
    re.compile(r"early EOF", re.I),
    re.compile(r"\bRPC failed\b", re.I),
    re.compile(r"recv failure", re.I),
    re.compile(r"connection reset", re.I),
    re.compile(r"connection was reset", re.I),
    re.compile(r"transfer closed", re.I),
    re.compile(r"bytes received", re.I),
    re.compile(r"\bSSL_read\b", re.I),
    re.compile(r"gnutls recv", re.I),
    re.compile(r"\bbroken pipe\b", re.I),
    re.compile(r"fetch-pack", re.I),
    re.compile(r"index-pack", re.I),
    re.compile(r"remote end hung up", re.I),
    re.compile(r"unexpected disconnect", re.I),
    re.compile(r"\bHTTP(?:\s+error)?\s+5\d\d\b", re.I),
    re.compile(r"returned error:\s*5\d\d\b", re.I),
    re.compile(r"\bcurl (?:18|55|56)\b", re.I),
    re.compile(r"error connecting to api\.github\.com", re.I),
    re.compile(r"http/2 stream", re.I),
    re.compile(r"unexpected EOF", re.I),
    re.compile(r"socket hang up", re.I),
    re.compile(r"\bstatus(?:\s+code)?\s+5\d\d\b", re.I),
    re.compile(r"\b5\d\d\s+Server Error\b", re.I),
    re.compile(r"too many 5\d\d error responses", re.I),
    re.compile(r"\b5\d\d\s+(?:Bad Gateway|Service Unavailable|Gateway Timeout|Internal Server Error)\b", re.I),
)

# 请求还没被 GitHub 接受。写操作最多自动再试一次。
_PRECONNECT_RES = (
    re.compile(r"could not resolve host", re.I),
    re.compile(r"could not resolve hostname", re.I),
    re.compile(r"temporary failure in name resolution", re.I),
    re.compile(r"name or service not known", re.I),
    re.compile(r"nodename nor servname", re.I),
    re.compile(r"connection refused", re.I),
    re.compile(r"failed to connect", re.I),
    re.compile(r"couldn't connect to server", re.I),
    re.compile(r"could not connect to server", re.I),
    re.compile(r"network is unreachable", re.I),
    re.compile(r"no route to host", re.I),
    re.compile(r"connection timed out", re.I),
    re.compile(r"proxyconnect", re.I),
    re.compile(r"connect tunnel", re.I),
    re.compile(r"kex_exchange_identification", re.I),
    re.compile(r"ssh: connect to host", re.I),
    re.compile(r"\bdial tcp\b", re.I),
    re.compile(r"\bi/o timeout\b", re.I),
    re.compile(r"tls handshake", re.I),
    re.compile(r"\bSSL_connect\b", re.I),
    re.compile(r"handshake failure", re.I),
)


def _matches_extra(body: str, patterns: tuple[str, ...] | list[str]) -> bool:
    for raw in patterns:
        if not raw:
            continue
        try:
            if re.search(raw, body, re.I):
                return True
        except re.error:
            continue
    return False


def classify_failure(
    text: str | None,
    *,
    extra_transient_patterns: tuple[str, ...] = (),
    extra_deterministic_patterns: tuple[str, ...] = (),
) -> str:
    """返回 auth、ratelimit、client_error、network_preconnect、network_transfer、other。"""
    body = text or ""
    if any(p.search(body) for p in _RATE_RES):
        return "ratelimit"
    if any(p.search(body) for p in _AUTH_RES):
        return "auth"
    if any(p.search(body) for p in _CLIENT_RES):
        return "client_error"
    if extra_deterministic_patterns and _matches_extra(body, extra_deterministic_patterns):
        return "client_error"
    if any(p.search(body) for p in _TRANSFER_RES):
        return "network_transfer"
    if any(p.search(body) for p in _PRECONNECT_RES):
        return "network_preconnect"
    if extra_transient_patterns and _matches_extra(body, extra_transient_patterns):
        return "network_transfer"
    return "other"


_RETRY_AFTER_RE = re.compile(r"(?:^|\s)retry-after\s*[:=]\s*([^\r\n;]+)", re.I)
_RATELIMIT_RESET_RE = re.compile(r"(?:^|\s)x-ratelimit-reset\s*[:=]\s*(\d+(?:\.\d+)?)\b", re.I)


def parse_retry_after(text: str | None, now: float | None = None) -> float | None:
    """解析 Retry-After（秒数或 HTTP-date）与 X-RateLimit-Reset（Unix 时间戳），返回需等待秒数。"""
    if not text:
        return None
    current = time.time() if now is None else float(now)
    waits: list[float] = []

    for match in _RETRY_AFTER_RE.finditer(text):
        raw = match.group(1).strip().strip("'\"")
        if not raw:
            continue
        num_match = re.match(r"^(\d+(?:\.\d+)?)(?:\s|$)", raw)
        if num_match:
            waits.append(max(0.0, float(num_match.group(1))))
            continue
        try:
            parsed = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            waits.append(max(0.0, parsed.timestamp() - current))

    for match in _RATELIMIT_RESET_RE.finditer(text):
        try:
            reset_epoch = float(match.group(1))
        except ValueError:
            continue
        waits.append(max(0.0, reset_epoch - current))

    return max(waits) if waits else None


def is_http_5xx(text: str | None) -> bool:
    body = text or ""
    return bool(
        re.search(
            r"\bHTTP(?:/\d+(?:\.\d+)?)?(?:\s+error)?\s+5\d\d\b"
            r"|returned error:\s*5\d\d\b"
            r"|\bstatus(?:\s+code)?\s+5\d\d\b"
            r"|\bERR_PNPM_FETCH_5\d\d\b"
            r"|\bE5\d\d\b"
            r"|\b5\d\d\s+Server Error\b"
            r"|too many 5\d\d error responses"
            r"|\b5\d\d\s+(?:Bad Gateway|Service Unavailable|Gateway Timeout|Internal Server Error)\b",
            body,
            re.I,
        )
    )


def is_network_class(kind: str) -> bool:
    return kind in ("network_preconnect", "network_transfer")


@dataclass(frozen=True)
class Decision:
    action: str
    mode: str = "-"
    dest: str = "-"
    reason: str = "-"
    service: str = "-"

    def lines(self) -> str:
        dest = self.dest.replace("\n", "").replace("\r", "")
        if not dest:
            dest = "-"
        service = (self.service or "-").replace("\n", "").replace("\r", "")
        return (
            f"action={self.action}\n"
            f"mode={self.mode}\n"
            f"dest={dest}\n"
            f"reason={self.reason}\n"
            f"service={service}\n"
        )


def passthrough(reason: str, service: str = "-") -> Decision:
    return Decision("passthrough", "-", "-", reason, service)


def retry(mode: str, reason: str, dest: str = "-", service: str = "-") -> Decision:
    return Decision("retry", mode, dest, reason, service)


_LOCAL_GIT = {
    "add",
    "am",
    "apply",
    "bisect",
    "blame",
    "branch",
    "checkout",
    "cherry",
    "cherry-pick",
    "clean",
    "commit",
    "config",
    "describe",
    "diff",
    "difftool",
    "gc",
    "grep",
    "init",
    "log",
    "merge",
    "mergetool",
    "mv",
    "notes",
    "rebase",
    "reflog",
    "reset",
    "restore",
    "rev-parse",
    "rm",
    "shortlog",
    "show",
    "stash",
    "status",
    "switch",
    "tag",
    "version",
    "help",
    "sparse-checkout",
    "worktree",
    "revert",
    "format-patch",
    "rev-list",
    "cat-file",
    "hash-object",
    "fsck",
    "count-objects",
    "update-index",
    "update-ref",
    "commit-tree",
    "check-ignore",
    "check-attr",
    "check-mailmap",
    "check-ref-format",
    "for-each-ref",
    "ls-files",
    "ls-tree",
    "name-rev",
    "pack-refs",
    "prune",
    "repack",
    "show-branch",
    "show-ref",
    "symbolic-ref",
    "verify-commit",
    "verify-tag",
    "whatchanged",
    "range-diff",
    "replace",
    "rerere",
    "stripspace",
    "var",
    "bugreport",
    "diagnose",
    "interpret-trailers",
    "mailinfo",
    "mailsplit",
    "merge-file",
    "merge-tree",
    "column",
    "diff-files",
    "diff-index",
    "diff-tree",
}

_GLOBAL_WITH_ARG = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
    "--exec-path",
}

_REMOTE_WITH_ARG = {
    "--depth",
    "--deepen",
    "--shallow-since",
    "--shallow-exclude",
    "-j",
    "--jobs",
    "--filter",
    "--negotiation-tip",
    "--server-option",
    "-o",
    "--upload-pack",
    "--receive-pack",
    "--exec",
    "--push-option",
    "--refmap",
    "--submodule-prefix",
    "-s",
    "--strategy",
    "-X",
    "--strategy-option",
    "--bundle-uri",
}

_CLONE_WITH_ARG = {
    "-b",
    "--branch",
    "-o",
    "--origin",
    "--reference",
    "--reference-if-able",
    "--template",
    "-c",
    "--config",
    "--depth",
    "--shallow-since",
    "--shallow-exclude",
    "-j",
    "--jobs",
    "--filter",
    "--server-option",
    "--recurse-submodules",
    "-u",
    "--upload-pack",
    "--bundle-uri",
    "--separate-git-dir",
    "--origin",
}


def split_git_invocation(argv: list[str]) -> tuple[str, list[str], list[str]]:
    """返回子命令、参数和按原顺序保留的全局上下文，供元数据查询复用。"""
    prefix: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if arg in _GLOBAL_WITH_ARG:
            if i + 1 >= len(argv):
                break
            value = argv[i + 1]
            prefix.extend([arg, value])
            i += 2
            continue
        if arg.startswith(("--git-dir=", "--work-tree=", "--config-env=", "--namespace=", "--super-prefix=", "--exec-path=")):
            prefix.append(arg)
            i += 1
            continue
        if arg.startswith("-C") and arg != "-C":
            prefix.extend(["-C", arg[2:]])
            i += 1
            continue
        if arg.startswith("-c") and arg != "-c":
            prefix.append(arg)
            i += 1
            continue
        if arg.startswith("-"):
            prefix.append(arg)
            i += 1
            continue
        break
    if i >= len(argv):
        return "", [], prefix
    return argv[i], argv[i + 1 :], prefix


def _skip_remote_options(rest: list[str]) -> tuple[list[str], bool, list[str]]:
    tokens: list[str] = []
    multiple: list[str] = []
    all_flag = False
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--":
            tokens.extend(rest[i + 1 :])
            break
        if arg == "--all":
            all_flag = True
            i += 1
            continue
        if arg == "--multiple":
            i += 1
            while i < len(rest) and not rest[i].startswith("-"):
                multiple.append(rest[i])
                i += 1
            continue
        if arg in _REMOTE_WITH_ARG:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        tokens.append(arg)
        i += 1
    return tokens, all_flag, multiple


class RemoteProbe:
    """由调用方提供仓库里的远端信息。查不到时返回 None，而不是空列表。"""

    def remotes(self) -> list[str] | None:
        raise NotImplementedError

    def fetch_url(self, name: str) -> str | None:
        raise NotImplementedError

    def push_url(self, name: str) -> str | None:
        raise NotImplementedError

    def default_remote(self) -> str | None:
        raise NotImplementedError

    def default_push_remote(self) -> str | None:
        return self.default_remote()

    def effective_urls(self, name: str, kind: str) -> list[str] | None:
        raw = self.push_url(name) if kind == "push" else self.fetch_url(name)
        return [_rewrite(raw, self, kind)] if raw else None

    def instead_of(self, kind: str) -> list[tuple[str, str]]:
        raise NotImplementedError

    def submodule_urls(self) -> list[str] | None:
        raise NotImplementedError


def _rewrite(url: str, probe: RemoteProbe, kind: str) -> str:
    """push 先看 pushInsteadOf，没有命中再看 insteadOf。这和 git 本身一致。"""
    try:
        if kind == "push":
            pushed = match_instead_of(url, probe.instead_of("push") or [])
            if pushed is not None:
                return pushed
        return apply_instead_of(url, probe.instead_of("fetch") or [])
    except Exception:
        return url


def _urls_for_names(names: list[str], probe: RemoteProbe, kind: str) -> list[str] | None:
    urls: list[str] = []
    for name in names:
        effective = probe.effective_urls(name, kind)
        if not effective:
            return None
        urls.extend(effective)
    return urls


def _target_urls(rest: list[str], probe: RemoteProbe, kind: str) -> list[str] | None:
    try:
        remotes = probe.remotes()
    except Exception:
        remotes = None
    tokens, all_flag, multiple = _skip_remote_options(rest)
    url_tokens = [item for item in tokens if looks_like_git_url(item)]
    if url_tokens:
        style = "push" if kind == "push" else "fetch"
        return [_rewrite(item, probe, style) for item in url_tokens]
    # 没有写在命令里的地址时，必须能读到远端列表。读不到就不要猜。
    if remotes is None:
        return None
    if all_flag:
        return _urls_for_names(remotes, probe, kind)
    if multiple:
        if any(name not in remotes for name in multiple):
            return None
        return _urls_for_names(multiple, probe, kind)
    if tokens and tokens[0] in remotes:
        return _urls_for_names([tokens[0]], probe, kind)
    try:
        default = probe.default_push_remote() if kind == "push" else probe.default_remote()
    except Exception:
        default = None
    if not default or default not in remotes:
        return [] if not tokens else None
    return _urls_for_names([default], probe, kind)


def _all_matching_hosts(urls: list[str], matcher: Callable[[str | None], bool]) -> bool:
    if not urls:
        return False
    for url in urls:
        if not matcher(extract_host(url)):
            return False
    return True


def _all_github(urls: list[str]) -> bool:
    return _all_matching_hosts(urls, host_is_github)


def parse_clone(rest: list[str]) -> tuple[str | None, str | None]:
    positional: list[str] = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--":
            positional.extend(rest[i + 1 :])
            break
        if arg in _CLONE_WITH_ARG:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        positional.append(arg)
        i += 1
    if not positional:
        return None, None
    url = positional[0]
    if len(positional) >= 2:
        return url, positional[1]
    name = url.rstrip("/").split("/")[-1]
    if ":" in name and "://" not in url:
        name = name.split(":")[-1]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    return url, name or None


def clone_destination(prefix: list[str], dest: str | None) -> str | None:
    """-C 可重复且相对于前一个目录；保留目的路径本身的 ..／符号链接语义。"""
    if not dest or any(character in dest for character in ("\n", "\r", "\0")):
        return None
    try:
        cwd = os.getcwd()
        index = 0
        while index < len(prefix):
            arg = prefix[index]
            if arg in _GLOBAL_WITH_ARG:
                value = prefix[index + 1]
                if arg == "-C" and value:
                    cwd = os.path.realpath(os.path.join(cwd, value))
                    if not os.path.isdir(cwd):
                        return None
                index += 2
            else:
                index += 1
        return dest if os.path.isabs(dest) else os.path.join(cwd, dest)
    except (OSError, IndexError, ValueError):
        return None


def decide_git(
    argv: list[str],
    probe: RemoteProbe,
    *,
    host_matcher: Callable[[str | None], bool] | None = None,
    service_prefix: str = "github",
) -> Decision:
    matcher = host_matcher or host_is_github
    mismatch_reason = "not-github" if service_prefix == "github" else f"not-{service_prefix}"
    command, rest, _prefix = split_git_invocation(argv)
    if not command:
        return passthrough("no-command")
    if command in _LOCAL_GIT:
        return passthrough("local")
    if command == "archive":
        if "--remote" not in rest and not any(item.startswith("--remote=") for item in rest):
            return passthrough("local-archive")
        remote = None
        for idx, item in enumerate(rest):
            if item == "--remote" and idx + 1 < len(rest):
                remote = rest[idx + 1]
            elif item.startswith("--remote="):
                remote = item.split("=", 1)[1]
        if not remote:
            return passthrough("archive-no-remote")
        url = remote if looks_like_git_url(remote) else None
        if url is None:
            fetched = probe.fetch_url(remote)
            if not fetched:
                return passthrough("unknown-target")
            url = fetched
        url = _rewrite(url, probe, "fetch")
        if not matcher(extract_host(url)):
            return passthrough(mismatch_reason)
        return retry("idempotent", f"{service_prefix}-archive", service=service_prefix)
    if command == "clone":
        url, dest = parse_clone(rest)
        if not url:
            return passthrough("clone-no-url")
        url = _rewrite(url, probe, "fetch")
        if not matcher(extract_host(url)):
            return passthrough(mismatch_reason)
        absolute_dest = clone_destination(_prefix, dest)
        if absolute_dest is None:
            return passthrough("unknown-clone-destination")
        return retry("clone", f"{service_prefix}-clone", absolute_dest, service=service_prefix)
    if command in ("fetch", "ls-remote"):
        urls = _target_urls(rest, probe, "fetch")
        if urls is None:
            return passthrough("unknown-target")
        if not _all_matching_hosts(urls, matcher):
            return passthrough(mismatch_reason)
        return retry("idempotent", f"{service_prefix}-{command}", service=service_prefix)
    if command in ("pull", "push"):
        kind = "push" if command == "push" else "fetch"
        urls = _target_urls(rest, probe, kind)
        if urls is None:
            return passthrough("unknown-target")
        if not _all_matching_hosts(urls, matcher):
            return passthrough(mismatch_reason)
        return retry("preconnect", f"{service_prefix}-{command}", service=service_prefix)
    if command == "remote":
        action = rest[0] if rest else ""
        if action not in ("update", "prune"):
            return passthrough("local-remote")
        if action == "update":
            urls = _target_urls(["--all"], probe, "fetch")
        else:
            urls = _target_urls(rest[1:] or ["--all"], probe, "fetch")
        if urls is None or not _all_matching_hosts(urls, matcher):
            return passthrough(mismatch_reason)
        return retry(
            "idempotent" if action == "update" else "preconnect",
            f"{service_prefix}-remote-{action}",
            service=service_prefix,
        )
    if command == "submodule" and rest[:1] == ["update"]:
        try:
            urls = probe.submodule_urls()
        except Exception:
            urls = None
        if not urls or not _all_matching_hosts([_rewrite(url, probe, "fetch") for url in urls], matcher):
            sub_reason = "submodule-not-only-github" if service_prefix == "github" else f"submodule-not-only-{service_prefix}"
            return passthrough(sub_reason)
        return retry("preconnect", f"{service_prefix}-submodule-update", service=service_prefix)
    return passthrough("unsupported-command")


_GH_READ = {
    ("pr", "view"),
    ("pr", "list"),
    ("pr", "status"),
    ("pr", "diff"),
    ("pr", "checks"),
    ("issue", "view"),
    ("issue", "list"),
    ("issue", "status"),
    ("repo", "view"),
    ("repo", "list"),
    ("repo", "clone"),
    ("release", "view"),
    ("release", "list"),
    ("release", "download"),
    ("run", "list"),
    ("run", "view"),
    ("run", "watch"),
    ("workflow", "list"),
    ("workflow", "view"),
    ("gist", "list"),
    ("gist", "view"),
    ("auth", "status"),
    ("auth", "token"),
    ("ssh-key", "list"),
    ("gpg-key", "list"),
    ("label", "list"),
    ("variable", "list"),
    ("secret", "list"),
    ("cache", "list"),
    ("extension", "list"),
    ("org", "list"),
    ("project", "list"),
    ("project", "view"),
    ("codespace", "list"),
    ("codespace", "view"),
    ("codespace", "logs"),
    ("search", "code"),
    ("search", "repos"),
    ("search", "issues"),
    ("search", "prs"),
    ("ruleset", "list"),
    ("ruleset", "view"),
    ("attestation", "verify"),
    ("attestation", "download"),
    ("browse", ""),
}

_GH_MANUAL = {
    ("auth", "login"),
    ("auth", "refresh"),
    ("auth", "setup-git"),
    ("auth", "logout"),
    ("codespace", "ssh"),
    ("codespace", "code"),
}

_GH_LOCAL = {"help", "version", "completion", "config", "alias"}


def _gh_words(argv: list[str]) -> list[str]:
    words: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            words.extend(argv[i + 1 :])
            break
        if arg in ("-R", "--repo", "--hostname", "-H", "--jq", "--template", "--cache"):
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        words.append(arg)
        i += 1
    return words


def _explicit_url_hosts(argv: list[str]) -> list[str]:
    hosts: list[str] = []
    for arg in argv:
        if arg.startswith("https://") or arg.startswith("http://"):
            host = extract_host(arg)
            if host:
                hosts.append(host)
    return hosts


def _gh_api_mode(argv: list[str]) -> str:
    method = None
    implies_post = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-X", "--method") and i + 1 < len(argv):
            method = argv[i + 1].upper()
            i += 2
            continue
        if arg.startswith("--method="):
            method = arg.split("=", 1)[1].upper()
            i += 1
            continue
        if arg.startswith("-X") and arg not in ("-X",) and not arg.startswith("--"):
            method = arg[2:].upper()
            i += 1
            continue
        if arg in ("-f", "-F", "--field", "--raw-field", "--input") or arg.startswith(
            ("--field=", "--raw-field=", "--input=", "-f", "-F")
        ):
            implies_post = True
            if arg in ("-f", "-F", "--field", "--raw-field", "--input") and i + 1 < len(argv):
                i += 2
                continue
        i += 1
    if method is None:
        method = "POST" if implies_post else "GET"
    if method in ("GET", "HEAD"):
        return "idempotent"
    return "preconnect"


def _gh_hostname_override(argv: list[str]) -> str | None:
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--hostname" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--hostname="):
            return arg.split("=", 1)[1]
        index += 1
    return None


def decide_gh(argv: list[str], env: dict[str, str] | None = None) -> Decision:
    env = env or {}
    configured = (env.get("GH_HOST") or "").strip()
    override = (_gh_hostname_override(argv) or "").strip()
    chosen = override or configured
    if chosen and not host_is_github(chosen):
        return passthrough("enterprise-host")
    hosts = _explicit_url_hosts(argv)
    if any(not host_is_github(host) for host in hosts):
        return passthrough("not-github")
    words = _gh_words(argv)
    if not words:
        return passthrough("no-command")
    top = words[0]
    if top in _GH_LOCAL:
        return passthrough("local")
    second = words[1] if len(words) > 1 else ""
    pair = (top, second if top != "browse" else "")
    if top == "browse":
        return retry("idempotent", "github-browse", service="github")
    if (top, second) in _GH_MANUAL or (top, "") in _GH_MANUAL:
        return retry("manual", "github-interactive", service="github")
    if top == "api":
        return retry(_gh_api_mode(argv), "github-api", service="github")
    if pair in _GH_READ or (top, second) in _GH_READ:
        mode = "clone" if (top, second) == ("repo", "clone") else "idempotent"
        dest = "-"
        if mode == "clone":
            positional = [item for item in words[2:] if not looks_like_git_url(item)]
            # gh repo clone <repo> [<dir>]
            repo_and_dir = words[2:]
            if len(repo_and_dir) >= 2 and not repo_and_dir[1].startswith("-"):
                dest = repo_and_dir[1]
            elif repo_and_dir:
                dest = repo_and_dir[0].rstrip("/").split("/")[-1]
                if dest.endswith(".git"):
                    dest = dest[: -len(".git")]
            else:
                dest = "-"
            del positional
        return retry(mode, "github-read", dest, service="github")
    # 不认识的子命令按写入处理：只有显然没连上时才自动再试一次。
    return retry("preconnect", "github-write-unknown", service="github")


_BREW_LOCAL = {
    "help",
    "config",
    "list",
    "ls",
    "leaves",
    "shellenv",
    "commands",
    "analytics",
    "doctor",
    "deps",
    "uses",
    "unlink",
    "link",
    "pin",
    "unpin",
    "cleanup",
}
_BREW_READ = {"update", "fetch", "search", "outdated", "info", "audit", "livecheck"}
_BREW_WRITE = {"install", "upgrade", "reinstall", "tap", "bundle", "cask"}


def decide_brew(argv: list[str], env: dict[str, str] | None = None) -> Decision:
    del env
    if not argv:
        return passthrough("no-command")
    command = ""
    for arg in argv:
        if arg in ("-v", "--version", "-h", "--help", "--prefix", "--cellar", "--repository", "--repo", "--cache"):
            return passthrough("local")
        if arg.startswith("-"):
            continue
        command = arg
        break
    if not command:
        return passthrough("no-command")
    if command in _BREW_LOCAL:
        return passthrough("local")
    if command in _BREW_READ:
        return retry("idempotent", f"github-brew-{command}", service="github")
    if command in _BREW_WRITE:
        return retry("preconnect", f"github-brew-{command}", service="github")
    return passthrough("unsupported-command")


def failure_plan(
    *,
    mode: str,
    kind: str,
    attempt: int,
    max_tries: int,
    extra_left: int,
    clone_blocked: bool,
) -> dict[str, object]:
    """决定这一次失败之后要不要换节点、要不要再执行。

    attempt 是已经跑完的次数，从 1 开始。max_tries 含第一次。
    """
    if not is_network_class(kind):
        return {"replay": False, "switch": False, "outcome": "non_network"}

    hard_cap = 8
    can_try_again = attempt < max_tries and attempt < hard_cap
    replay = False
    if can_try_again:
        if mode == "idempotent":
            replay = True
        elif mode == "clone":
            replay = not clone_blocked
        elif mode == "preconnect":
            replay = kind == "network_preconnect" and extra_left > 0
        elif mode == "manual":
            replay = False
    if replay:
        return {"replay": True, "switch": True, "outcome": "retry"}
    # 已经重试过的命令，节点在上一次失败后切过，结束时不再多切一次。
    if attempt > 1:
        return {"replay": False, "switch": False, "outcome": "exhausted"}
    # 写入、克隆中断、交互命令：不自动重跑，但切一次节点，方便你手动再执行。
    if mode in ("preconnect", "clone", "manual"):
        return {"replay": False, "switch": True, "outcome": "no_replay"}
    return {"replay": False, "switch": False, "outcome": "exhausted"}


def clamp_int(value: str | None, default: int, low: int, high: int) -> int:
    if value is None or not re.fullmatch(r"[0-9]+", value):
        return default
    number = int(value)
    if number < low:
        return low
    if number > high:
        return high
    return number


_SKIP_NODE_NAMES = {"DIRECT", "REJECT", "PASS", "GLOBAL", "PROXY"}
_JUNK_NODE_SNIPPETS = ("剩余流量", "距离下次", "套餐到期", "导航页", "过期", "到期")
_DISALLOWED_GROUPS = {"GLOBAL", "DIRECT", "REJECT", "PROXY", "PASS", "COMPATIBLE"}


def usable_nodes(names: list[str], group: str) -> list[str]:
    usable: list[str] = []
    own = group.strip()
    for name in names:
        if not name or not name.strip():
            continue
        if name.strip().upper() in _SKIP_NODE_NAMES:
            continue
        if name == own:
            continue
        if any(snippet in name for snippet in _JUNK_NODE_SNIPPETS):
            continue
        usable.append(name)
    return usable


def group_is_switchable(name: str, group_type: str | None) -> str | None:
    """可以切换时返回 None，否则返回给人看的原因。

    只有 Stash/Clash 的 Selector 才能手动指定节点。类型缺失、URLTest、
    Fallback、LoadBalance、Relay 都拒绝。调用方必须在 PUT 之前使用接口返回的类型。
    """
    if name.strip().upper() in _DISALLOWED_GROUPS:
        return "这个组名是全局出口或内置策略，不能由 GitHub 包装去改"
    if (group_type or "").strip().lower() != "selector":
        return "这个组不是手动选择，自动改它会和原来的选择方式打架"
    return None


def next_node(names: list[str], current: str) -> str | None:
    if not names:
        return None
    if current in names:
        return names[(names.index(current) + 1) % len(names)]
    return names[0]


_GENERIC_SECOND_LEVEL_LABELS = {"co", "com", "net", "org", "gov", "edu", "ac"}


def provider_key(name: str, proxy_meta: Mapping[str, object] | None = None) -> str:
    """从节点元数据动态提取同源分组键（域名后缀）；缺失或为 IP 时返回空串。

    不写死任何具体节点名或机场域名。
    """
    del name
    if not isinstance(proxy_meta, Mapping):
        return ""
    raw_addr = proxy_meta.get("address") or proxy_meta.get("server")
    if not isinstance(raw_addr, str):
        return ""
    candidate = raw_addr.strip().lower()
    if not candidate:
        return ""
    try:
        parsed = urlparse(candidate if "://" in candidate else f"proxy://{candidate}")
        host = (parsed.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        pass
    parts = [part for part in host.split(".") if part]
    if len(parts) < 2:
        return ""
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in _GENERIC_SECOND_LEVEL_LABELS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _interleave_by_provider(nodes: list[str], keys: Mapping[str, str]) -> list[str]:
    buckets: dict[str, list[str]] = {}
    order: list[str] = []
    for node in nodes:
        key = keys.get(node, "")
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(node)
    result: list[str] = []
    idx = 0
    while True:
        added = False
        for key in order:
            bucket = buckets[key]
            if idx < len(bucket):
                result.append(bucket[idx])
                added = True
        if not added:
            break
        idx += 1
    return result


def rank_candidates(
    names: list[str],
    current: str,
    *,
    proxies_meta: Mapping[str, Mapping[str, object]] | None = None,
    failed: Mapping[str, float] | None = None,
    now_ts: float | None = None,
    fail_ttl_sec: int = 120,
) -> list[str]:
    """按「非当前+未避让+跨上游优先 -> 非当前+未避让 -> 顺序轮询兜底」生成候选列表。"""
    if not names:
        return []
    if current in names:
        start = names.index(current)
        ordered = [names[(start + offset) % len(names)] for offset in range(1, len(names))]
    else:
        ordered = list(names)
    rotated: list[str] = []
    seen: set[str] = set()
    for node in ordered:
        if node != current and node not in seen:
            seen.add(node)
            rotated.append(node)
    if not rotated:
        return []

    ref_now = time.time() if now_ts is None else float(now_ts)
    avoided: set[str] = set()
    if failed and fail_ttl_sec > 0:
        for node_name, ts in failed.items():
            try:
                if ref_now - float(ts) < fail_ttl_sec:
                    avoided.add(str(node_name))
            except (TypeError, ValueError):
                continue

    meta = proxies_meta or {}
    current_key = provider_key(current, meta.get(current)) if current else ""
    cross_provider: list[str] = []
    other_healthy: list[str] = []
    node_keys: dict[str, str] = {}

    for node in rotated:
        if node in avoided:
            continue
        key = provider_key(node, meta.get(node))
        node_keys[node] = key
        if current_key and key and key != current_key:
            cross_provider.append(node)
        else:
            other_healthy.append(node)

    if not cross_provider and not other_healthy:
        return rotated
    if len(cross_provider) > 1:
        cross_provider = _interleave_by_provider(cross_provider, node_keys)
    return cross_provider + other_healthy
