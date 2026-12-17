#!/usr/bin/env python
"""
[已废弃] 工具定义兼容入口。

所有工具的 OpenAI Function Calling schema 统一在 tool_definitions.py 中定义，
本模块仅重新导出 TOOLS_SCHEMA，供旧代码继续导入。
"""

from tool_definitions import TOOLS_SCHEMA

__all__ = ["TOOLS_SCHEMA"]
