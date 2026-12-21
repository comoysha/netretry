#!/usr/bin/env python3
"""执行真实命令：标准输出原样继承，标准错误一边显示一边留一份供分类。"""
from __future__ import annotations

import os
import sys
import time
import datetime

import diagnostics


def main() -> int:
    args = sys.argv[1:]
    if "--stderr-file" not in args or "--" not in args:
        print("run_cmd: 参数不完整", file=sys.stderr)
        return 127
    err_path = args[args.index("--stderr-file") + 1]
    command = args[args.index("--") + 1 :]
    if not command:
        print("run_cmd: 没有命令", file=sys.stderr)
        return 127
    import subprocess

    started = time.monotonic()
    wall_started = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat()
    try:
        proc = subprocess.Popen(command, stderr=subprocess.PIPE)
    except FileNotFoundError:
        print(f"run_cmd: 找不到 {command[0]}", file=sys.stderr)
        return 127
    except OSError as exc:
        print(f"run_cmd: 无法执行 {command[0]}: {exc.strerror or exc}", file=sys.stderr)
        return 127
    assert proc.stderr is not None
    try:
        with open(err_path, "wb") as handle:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                handle.write(chunk)
                handle.flush()
                try:
                    os.write(2, chunk)
                except OSError:
                    pass
    finally:
        code = proc.wait()
    code = 128 + (-code) if code < 0 else code
    diagnostics.record(err_path, code, wall_started, time.monotonic() - started)
    return code


if __name__ == "__main__":
    sys.exit(main())
