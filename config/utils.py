#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""配置读取辅助函数。"""

import os
from typing import Any, Dict, Optional


def resolve_api_key(api_config: Dict[str, Any], explicit_key: Optional[str] = None) -> str:
    """取出模型接口密钥。

    显式传入的密钥优先；否则 ``api.key_env`` 非空时只读取对应环境变量，
    缺失或为空就明确报错，不回退到 ``api.key``。未设置 ``api.key_env``
    时保持原有来源顺序：``api.key``、再是 ``OPENAI_API_KEY``。
    """
    if explicit_key:
        return explicit_key

    env_name = str(api_config.get("key_env") or "").strip()
    if env_name:
        value = (os.environ.get(env_name) or "").strip()
        if not value:
            raise ValueError(
                f"api.key_env 指向的环境变量 {env_name} 未设置或为空；"
                "请在启动 Paw 的环境中配置它，或改用 api.key"
            )
        return value

    key = str(api_config.get("key") or "").strip()
    if key:
        return key
    return (os.environ.get("OPENAI_API_KEY") or "").strip()
