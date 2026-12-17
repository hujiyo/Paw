#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Paw 终端入口。

启动顺序：解析参数 → 读取配置 → 建立应用与终端 → 进入交互循环 → 退出时落盘。
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

# embeddable Python 通过 ._pth 启动时不会把脚本目录加入 sys.path
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Windows 控制台 UTF-8 兼容
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Paw - 终端 AI Agent")
    parser.add_argument("workspace", nargs="?", default=None, help="工作目录（默认取配置 workspace.home_dir，否则用户主目录）")
    return parser.parse_args()


async def main() -> None:
    args = _parse_args()

    from core.config import config_path, load_config, resolve_api_key

    path = config_path()
    if not path.exists():
        example = Path(__file__).resolve().parent / "config.example.yaml"
        print(f"[配置] 未找到 {path}")
        print(f"       请先将 {example} 复制为该文件并填写 API 密钥；也可用 PAW_CONFIG_DIR 指定其他目录。")
    try:
        config = load_config()
        resolve_api_key(config.api)
    except ValueError as e:
        print(f"[配置] {e}", file=sys.stderr)
        raise SystemExit(1)

    if args.workspace:
        workspace_dir = Path(args.workspace).expanduser()
    else:
        configured_home = config.workspace.home_dir
        workspace_dir = Path(configured_home).expanduser() if configured_home else Path.home()

    from cli import PawCLI, TerminalRenderer
    from core.app import PawApp

    renderer = TerminalRenderer()
    app = PawApp(workspace_dir=str(workspace_dir), sink=renderer)
    try:
        await app.start()
        cli = PawCLI(app, renderer)
        await cli.run()
    finally:
        await app.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已退出")
