#!/usr/bin/env python3
"""判断这条 git/gh 要不要进入 GitHub 换节点。只打印决定，不执行命令。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import policy
from git_probe import RealGitProbe


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    tool = ""
    real = ""
    if "--tool" in args:
        index = args.index("--tool")
        tool = args[index + 1] if index + 1 < len(args) else ""
        del args[index : index + 2]
    if "--real" in args:
        index = args.index("--real")
        real = args[index + 1] if index + 1 < len(args) else ""
        del args[index : index + 2]
    if args and args[0] == "--":
        args = args[1:]
    try:
        if tool == "git":
            decision = policy.decide_git(args, RealGitProbe(real, args))
        elif tool == "gh":
            decision = policy.decide_gh(args, dict(os.environ))
        else:
            decision = policy.passthrough("unknown-tool")
    except Exception:
        decision = policy.passthrough("decide-error")
    sys.stdout.write(decision.lines())
    return 0


if __name__ == "__main__":
    sys.exit(main())
