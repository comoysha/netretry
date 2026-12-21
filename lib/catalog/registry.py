"""声明式 Service Catalog 底座：ServiceProfile、CommandClassifier、ServiceRegistry 与用户配置加载。"""
from __future__ import annotations

from abc import ABC, abstractmethod
import ast
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping, TextIO

import policy

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 降级路径
    tomllib = None

VALID_PROXY_STRATEGIES = ("selector_switch", "backoff_only")
USER_SERVICES_CONFIG_ENV = "NETRETRY_SERVICES_CONFIG"
DEFAULT_USER_SERVICES_RELPATH = Path(".config") / "netretry" / "services.toml"
LEGACY_USER_SERVICES_RELPATH = Path(".config") / "net-retry" / "services.toml"


@dataclass(frozen=True)
class ServiceProfile:
    """服务类目的声明式网络容错与代理路由配置。"""

    name: str
    hosts: tuple[str, ...] = ()
    proxy_strategy: str = "selector_switch"
    proxy_group_env: str = ""
    default_proxy_group: str = ""
    probe_strategy: str = "none"
    extra_transient_patterns: tuple[str, ...] = ()
    extra_deterministic_patterns: tuple[str, ...] = ()
    fallback_proxy_group_envs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ServiceProfile.name 不能为空")
        if self.proxy_strategy not in VALID_PROXY_STRATEGIES:
            raise ValueError(
                f"无效的 proxy_strategy: {self.proxy_strategy!r}（仅支持 {', '.join(VALID_PROXY_STRATEGIES)}）"
            )

    def matches_host(self, host: str | None) -> bool:
        if not self.hosts:
            return False
        return policy.host_matches_suffixes(host, self.hosts)

    def resolve_proxy_group(self, env: Mapping[str, str] | None = None) -> str:
        source = env if env is not None else {}
        for env_name in (self.proxy_group_env, *self.fallback_proxy_group_envs):
            if not env_name:
                continue
            configured = (source.get(env_name) or "").strip()
            if configured:
                return configured
        return self.default_proxy_group

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "hosts": list(self.hosts),
            "proxy_strategy": self.proxy_strategy,
            "proxy_group_env": self.proxy_group_env,
            "default_proxy_group": self.default_proxy_group,
            "probe_strategy": self.probe_strategy,
            "extra_transient_patterns": list(self.extra_transient_patterns),
            "extra_deterministic_patterns": list(self.extra_deterministic_patterns),
        }


class CommandClassifier(ABC):
    """把 CLI 命令分类为 passthrough 或 retry（含 idempotent/preconnect/clone/manual）。"""

    service_name: str
    tools: tuple[str, ...] = ()
    priority: int = 100

    def supports_tool(self, tool: str) -> bool:
        return tool in self.tools

    @abstractmethod
    def classify(
        self,
        tool: str,
        argv: list[str],
        *,
        real: str = "",
        env: Mapping[str, str] | None = None,
        probe: policy.RemoteProbe | None = None,
    ) -> policy.Decision | None:
        """命中本类目返回 Decision；明确不属于本类目主机/范围时返回 None 交由后续分类器。"""


class DeclarativeCommandClassifier(CommandClassifier):
    """由用户 services.toml 声明生成的轻量命令分类器。"""

    def __init__(
        self,
        service_name: str,
        tools: tuple[str, ...],
        *,
        local_commands: tuple[str, ...] = (),
        idempotent_commands: tuple[str, ...] = (),
        preconnect_commands: tuple[str, ...] = (),
        manual_commands: tuple[str, ...] = (),
        priority: int = 40,
    ) -> None:
        self.service_name = service_name
        self.tools = tools
        self.priority = priority
        self._local = set(local_commands)
        self._idempotent = set(idempotent_commands)
        self._preconnect = set(preconnect_commands)
        self._manual = set(manual_commands)
        self._has_explicit_lists = bool(
            self._local or self._idempotent or self._preconnect or self._manual
        )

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
        cmd = ""
        for arg in argv:
            if arg in ("-h", "--help", "-v", "--version", "-V"):
                return policy.passthrough("local")
            if arg == "--":
                break
            if arg.startswith("-"):
                continue
            cmd = arg
            break
        if not cmd:
            return policy.passthrough("no-command")
        if cmd in self._local:
            return policy.passthrough("local")
        if cmd in self._manual:
            return policy.retry("manual", f"{self.service_name}-{cmd}", service=self.service_name)
        if cmd in self._preconnect:
            return policy.retry("preconnect", f"{self.service_name}-{cmd}", service=self.service_name)
        if cmd in self._idempotent:
            return policy.retry("idempotent", f"{self.service_name}-{cmd}", service=self.service_name)
        if not self._has_explicit_lists:
            return policy.retry("idempotent", f"{self.service_name}-{cmd}", service=self.service_name)
        return policy.passthrough("unsupported-command")


DEFAULT_BACKOFF_PROFILE = ServiceProfile(
    name="generic",
    hosts=(),
    proxy_strategy="backoff_only",
    proxy_group_env="",
    default_proxy_group="",
    probe_strategy="none",
)


def _extract_hosts_from_argv(argv: list[str]) -> list[str]:
    hosts: list[str] = []
    for arg in argv:
        if policy.looks_like_git_url(arg) or arg.startswith(("http://", "https://")):
            host = policy.extract_host(arg)
            if host:
                hosts.append(host)
    return hosts


class ServiceRegistry:
    """服务类目与命令分类器注册表。"""

    def __init__(self) -> None:
        self._profiles: dict[str, ServiceProfile] = {}
        self._classifiers: list[CommandClassifier] = []

    def register_profile(self, profile: ServiceProfile) -> None:
        self._profiles[profile.name] = profile

    def register_classifier(self, classifier: CommandClassifier) -> None:
        self._classifiers.append(classifier)
        self._classifiers.sort(key=lambda item: item.priority)

    def get_profile(self, name: str) -> ServiceProfile | None:
        return self._profiles.get(name)

    def list_profiles(self) -> list[ServiceProfile]:
        return list(self._profiles.values())

    def match_host(self, host: str | None) -> ServiceProfile | None:
        if not host:
            return None
        for profile in self._profiles.values():
            if profile.matches_host(host):
                return profile
        return None

    def classify_command(
        self,
        tool: str,
        argv: list[str],
        *,
        service: str | None = None,
        real: str = "",
        env: Mapping[str, str] | None = None,
        probe: policy.RemoteProbe | None = None,
    ) -> tuple[ServiceProfile | None, policy.Decision]:
        if service:
            profile = self.get_profile(service)
            if profile is None:
                raise KeyError(f"未注册的服务类目: {service}")
            for classifier in self._classifiers:
                if classifier.service_name == service and classifier.supports_tool(tool):
                    decision = classifier.classify(tool, argv, real=real, env=env, probe=probe)
                    if decision is not None:
                        if decision.action == "retry" and decision.service in ("", "-"):
                            decision = policy.retry(decision.mode, decision.reason, decision.dest, service=profile.name)
                        return profile, decision
            # 若目标服务分类器未命中（例如 --service github 跑非 GitHub 远端的 git push），
            # 回退给支持该工具的通用分类器以保留写操作安全模式（preconnect/clone/manual），避免退化为 idempotent。
            for classifier in self._classifiers:
                if classifier.service_name != service and classifier.supports_tool(tool):
                    decision = classifier.classify(tool, argv, real=real, env=env, probe=probe)
                    if decision is not None:
                        if decision.action == "retry":
                            decision = policy.retry(decision.mode, decision.reason, decision.dest, service=profile.name)
                        return profile, decision
            return profile, policy.retry("idempotent", f"explicit-{profile.name}", service=profile.name)

        for classifier in self._classifiers:
            if not classifier.supports_tool(tool):
                continue
            decision = classifier.classify(tool, argv, real=real, env=env, probe=probe)
            if decision is None:
                continue
            if decision.action == "retry":
                profile = self.get_profile(classifier.service_name)
                if decision.service in ("", "-") and profile is not None:
                    decision = policy.retry(decision.mode, decision.reason, decision.dest, service=profile.name)
                return profile, decision
            return None, decision

        # 非专用工具（如 curl/python 脚本）按参数里的 URL 尝试匹配已知类目，否则落到 generic backoff_only。
        hosts = _extract_hosts_from_argv(argv)
        if hosts:
            matched: list[ServiceProfile | None] = [self.match_host(host) for host in hosts]
            first = matched[0]
            if first is not None and all(item is not None and item.name == first.name for item in matched):
                return first, policy.retry("idempotent", f"{first.name}-url-match", service=first.name)
        return DEFAULT_BACKOFF_PROFILE, policy.retry("idempotent", "generic-command", service=DEFAULT_BACKOFF_PROFILE.name)


def _strip_toml_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote == '"' and ch == "\\":
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
            continue
        if ch == "#" and in_quote is None:
            return line[:idx]
    return line


def _split_table_path(header: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_quote: str | None = None
    for ch in header:
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
            else:
                cur.append(ch)
            continue
        if ch == "." and in_quote is None:
            segment = "".join(cur).strip()
            if not segment:
                raise ValueError(f"无效的表头路径: [{header}]")
            parts.append(segment)
            cur = []
            continue
        cur.append(ch)
    if in_quote is not None:
        raise ValueError(f"未闭合的表头引号: [{header}]")
    segment = "".join(cur).strip()
    if not segment:
        raise ValueError(f"无效的表头路径: [{header}]")
    parts.append(segment)
    return parts


def _parse_simple_toml_value(raw: str) -> Any:
    val = raw.strip()
    if not val:
        raise ValueError("配置值不能为空")
    if val == "true":
        return True
    if val == "false":
        return False
    if val.startswith('"') or val.startswith("'") or val.startswith("["):
        try:
            return ast.literal_eval(val)
        except (SyntaxError, ValueError) as exc:
            raise ValueError(f"无法解析的配置值: {val}") from exc
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    raise ValueError(f"不支持的 TOML 值语法: {val}")


def _parse_simple_toml(text: str) -> dict[str, Any]:
    """Python 3.10 无 tomllib 时的纯标准库安全子集解析器。"""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw_line = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not raw_line:
            continue
        if raw_line.startswith("[") and raw_line.endswith("]") and not raw_line.startswith("[["):
            path = _split_table_path(raw_line[1:-1].strip())
            target = root
            for segment in path:
                nxt = target.get(segment)
                if nxt is None:
                    nxt = {}
                    target[segment] = nxt
                elif not isinstance(nxt, dict):
                    raise ValueError(f"配置节冲突: {'.'.join(path)}")
                target = nxt
            current = target
            continue
        if "=" not in raw_line:
            raise ValueError(f"语法错误（缺少 '='）: {raw_line}")
        key, val_part = raw_line.split("=", 1)
        key = key.strip().strip('"').strip("'")
        if not key or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise ValueError(f"无效的配置键名: {key!r}")
        val_buf = val_part.strip()
        # 支持多行数组
        if val_buf.startswith("[") and not val_buf.endswith("]"):
            while idx < len(lines):
                nxt_line = _strip_toml_comment(lines[idx]).strip()
                idx += 1
                if not nxt_line:
                    continue
                val_buf = f"{val_buf} {nxt_line}"
                if val_buf.rstrip().endswith("]"):
                    break
            if not val_buf.rstrip().endswith("]"):
                raise ValueError(f"数组未闭合: {key}")
        current[key] = _parse_simple_toml_value(val_buf)
    return root


def _parse_toml(text: str) -> dict[str, Any]:
    if tomllib is not None:
        return tomllib.loads(text)
    return _parse_simple_toml(text)


def _as_str_tuple(raw: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"{field_name} 必须是字符串数组")
    return tuple(item.strip() for item in raw if item.strip())


def _as_str(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} 必须是字符串")
    return raw.strip()


def resolve_user_config_path(
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, bool]:
    """返回 (配置文件路径, 是否为显式指定)。

    默认优先读取 ~/.config/netretry/services.toml（遵循 XDG_CONFIG_HOME / NETRETRY_CONFIG_DIR），
    缺失时向下兼容读取 ~/.config/net-retry/services.toml。
    """
    if config_path is not None:
        return Path(config_path).expanduser(), True
    source_env = os.environ if env is None else env
    env_override = (source_env.get(USER_SERVICES_CONFIG_ENV) or "").strip()
    if env_override:
        return Path(env_override).expanduser(), True
    home_dir = Path(source_env.get("HOME") or str(Path.home()))
    cfg_dir_override = (source_env.get("NETRETRY_CONFIG_DIR") or "").strip()
    if cfg_dir_override:
        primary = Path(cfg_dir_override).expanduser() / "services.toml"
    else:
        xdg_cfg = (source_env.get("XDG_CONFIG_HOME") or "").strip()
        if xdg_cfg:
            primary = Path(xdg_cfg).expanduser() / "netretry" / "services.toml"
        else:
            primary = home_dir / DEFAULT_USER_SERVICES_RELPATH
    if primary.exists():
        return primary, False
    legacy = home_dir / LEGACY_USER_SERVICES_RELPATH
    if legacy.exists():
        return legacy, False
    return primary, False


def load_user_config(
    registry: ServiceRegistry,
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    warn_stream: TextIO | None = None,
) -> list[str]:
    """可选加载 ~/.config/netretry/services.toml（兼容旧路径）；缺失或格式错误时安全降级并输出提示。"""
    warnings: list[str] = []
    stream = sys.stderr if warn_stream is None else warn_stream

    def _warn(msg: str) -> None:
        warnings.append(msg)
        if stream is not None:
            print(msg, file=stream)

    target, explicit = resolve_user_config_path(config_path=config_path, env=env)
    if not target.exists():
        if explicit:
            _warn(f"netretry: 自定义服务配置不存在，已降级为仅内置类目: {target}")
        return warnings

    try:
        raw_text = target.read_text(encoding="utf-8")
        data = _parse_toml(raw_text)
    except (OSError, ValueError) as exc:
        _warn(f"netretry: 读取自定义服务配置失败，已降级为仅内置类目 ({target}): {exc}")
        return warnings

    services_table = data.get("services")
    if services_table is None:
        return warnings
    if not isinstance(services_table, dict):
        _warn(f"netretry: 自定义服务配置 [services] 格式无效，已降级为仅内置类目 ({target})")
        return warnings

    for svc_name, raw_cfg in services_table.items():
        if not isinstance(svc_name, str) or not svc_name.strip() or not isinstance(raw_cfg, dict):
            _warn(f"netretry: 忽略无效服务配置项 {svc_name!r} ({target})")
            continue
        name = svc_name.strip()
        existing = registry.get_profile(name)
        try:
            hosts = _as_str_tuple(raw_cfg["hosts"], "hosts") if "hosts" in raw_cfg else (existing.hosts if existing else ())
            proxy_strategy = (
                _as_str(raw_cfg["proxy_strategy"], "proxy_strategy")
                if "proxy_strategy" in raw_cfg
                else (existing.proxy_strategy if existing else "backoff_only")
            )
            proxy_group_env = (
                _as_str(raw_cfg["proxy_group_env"], "proxy_group_env")
                if "proxy_group_env" in raw_cfg
                else (existing.proxy_group_env if existing else "")
            )
            default_proxy_group = (
                _as_str(raw_cfg["default_proxy_group"], "default_proxy_group")
                if "default_proxy_group" in raw_cfg
                else (existing.default_proxy_group if existing else "")
            )
            if "probe_strategy" in raw_cfg:
                probe_strategy = _as_str(raw_cfg["probe_strategy"], "probe_strategy")
            elif existing is not None and proxy_strategy == existing.proxy_strategy:
                probe_strategy = existing.probe_strategy
            else:
                probe_strategy = "stash_selector" if proxy_strategy == "selector_switch" else "none"
            extra_transient = (
                _as_str_tuple(raw_cfg["extra_transient_patterns"], "extra_transient_patterns")
                if "extra_transient_patterns" in raw_cfg
                else (existing.extra_transient_patterns if existing else ())
            )
            extra_deterministic = (
                _as_str_tuple(raw_cfg["extra_deterministic_patterns"], "extra_deterministic_patterns")
                if "extra_deterministic_patterns" in raw_cfg
                else (existing.extra_deterministic_patterns if existing else ())
            )

            profile = ServiceProfile(
                name=name,
                hosts=hosts,
                proxy_strategy=proxy_strategy,
                proxy_group_env=proxy_group_env,
                default_proxy_group=default_proxy_group,
                probe_strategy=probe_strategy,
                extra_transient_patterns=extra_transient,
                extra_deterministic_patterns=extra_deterministic,
            )

            tools = _as_str_tuple(raw_cfg["tools"], "tools") if "tools" in raw_cfg else ()
            local_cmds = _as_str_tuple(raw_cfg["local_commands"], "local_commands") if "local_commands" in raw_cfg else ()
            idem_cmds = (
                _as_str_tuple(raw_cfg["idempotent_commands"], "idempotent_commands")
                if "idempotent_commands" in raw_cfg
                else ()
            )
            pre_cmds = (
                _as_str_tuple(raw_cfg["preconnect_commands"], "preconnect_commands")
                if "preconnect_commands" in raw_cfg
                else ()
            )
            man_cmds = _as_str_tuple(raw_cfg["manual_commands"], "manual_commands") if "manual_commands" in raw_cfg else ()
        except ValueError as exc:
            _warn(f"netretry: 忽略无效服务配置 [services.{name}]: {exc}")
            continue

        registry.register_profile(profile)
        if tools:
            registry.register_classifier(
                DeclarativeCommandClassifier(
                    service_name=name,
                    tools=tools,
                    local_commands=local_cmds,
                    idempotent_commands=idem_cmds,
                    preconnect_commands=pre_cmds,
                    manual_commands=man_cmds,
                    priority=40,
                )
            )

    return warnings


def default_registry(
    *,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    load_user_services: bool = True,
    warn_stream: TextIO | None = None,
) -> ServiceRegistry:
    from catalog.docker import DOCKER_PROFILE, DockerClassifier
    from catalog.git_generic import GIT_GENERIC_PROFILE, GitGenericClassifier
    from catalog.github import GITHUB_PROFILE, GitHubClassifier
    from catalog.pkg_managers import PKG_MANAGER_CLASSIFIERS, PKG_MANAGER_PROFILES

    registry = ServiceRegistry()
    registry.register_profile(GITHUB_PROFILE)
    for profile in PKG_MANAGER_PROFILES:
        registry.register_profile(profile)
    registry.register_profile(DOCKER_PROFILE)
    registry.register_profile(GIT_GENERIC_PROFILE)

    registry.register_classifier(GitHubClassifier())
    for classifier_cls in PKG_MANAGER_CLASSIFIERS:
        registry.register_classifier(classifier_cls())
    registry.register_classifier(DockerClassifier())
    registry.register_classifier(GitGenericClassifier())

    if load_user_services:
        load_user_config(registry, config_path=config_path, env=env, warn_stream=warn_stream)
    return registry
