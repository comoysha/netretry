#!/usr/bin/env python3
"""根据已经发生的失败，决定是否换节点、是否再执行。不打印原始错误。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import policy


def _arg(args: list[str], name: str, default: str = "") -> str:
    if name in args:
        index = args.index(name)
        if index + 1 < len(args):
            return args[index + 1]
    return default


def read_tail(path: str, limit: int = 65536) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            data = handle.read(limit)
    except OSError:
        return ""
    return data.decode("utf-8", "replace")


def main() -> int:
    args = sys.argv[1:]
    kind = policy.classify_failure(read_tail(_arg(args, "--stderr-file")))
    plan = policy.failure_plan(
        mode=_arg(args, "--mode", "-"),
        kind=kind,
        attempt=policy.clamp_int(_arg(args, "--attempt"), 1, 1, 1000),
        max_tries=policy.clamp_int(_arg(args, "--max-tries"), 5, 1, 8),
        extra_left=policy.clamp_int(_arg(args, "--extra-left"), 0, 0, 1),
        clone_blocked=_arg(args, "--clone-blocked") == "1",
    )
    sys.stdout.write(
        f"class={kind}\nreplay={1 if plan['replay'] else 0}\n"
        f"switch={1 if plan['switch'] else 0}\noutcome={plan['outcome']}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
