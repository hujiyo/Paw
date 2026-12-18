#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""思考强度档位配置。

档位完全来自 config.yaml 的 ``api.effort``：档位名用于 /effort 命令，
档位值是发给接口的原始取值。不同模型和厂商的合法取值不同，由用户按当前
接口填写；Paw 只校验本地配置结构，不推断厂商是否支持某个取值。
"""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional, Tuple


AUTO_EFFORT = "auto"
_EFFORT_FIELDS = frozenset({"default", "levels"})


@dataclass(frozen=True)
class EffortSettings:
    """只读的思考强度档位集合。"""

    levels: Mapping[str, str]
    default: Optional[str] = None

    @property
    def enabled(self) -> bool:
        """是否配置了可用档位。"""
        return bool(self.levels)

    @property
    def names(self) -> Tuple[str, ...]:
        """按配置顺序返回所有可用档位名。"""
        return tuple(self.levels)

    def normalize_name(self, name: Any) -> str:
        """规范化档位名并校验其存在（忽略首尾空白和大小写）。"""
        if not isinstance(name, str):
            raise TypeError(f"档位名必须是字符串，收到 {type(name).__name__}")
        normalized = name.strip().lower()
        if normalized not in self.levels:
            choices = "、".join(self.names) if self.names else "未配置"
            raise ValueError(f"未知档位 {name!r}，可用档位: {choices}")
        return normalized

    def is_valid_level(self, name: Any) -> bool:
        """判断 name 是否为当前可用的档位名。"""
        try:
            self.normalize_name(name)
        except (TypeError, ValueError):
            return False
        return True

    def value_for(self, name: str) -> str:
        """返回档位名对应的原始取值。"""
        return self.levels[self.normalize_name(name)]


def _normalize_level_name(raw_name: Any) -> str:
    if not isinstance(raw_name, str):
        raise ValueError(
            f"api.effort.levels 的档位名必须是字符串，收到 {type(raw_name).__name__}"
        )
    name = raw_name.strip().lower()
    if not name:
        raise ValueError("api.effort.levels 的档位名不能为空")
    if any(char.isspace() for char in name):
        raise ValueError(f"api.effort.levels 的档位名不能包含空白字符: {raw_name!r}")
    if name == AUTO_EFFORT:
        raise ValueError("api.effort.levels 不能使用保留名 auto")
    return name


def build_effort_settings(effort_config: Any = None) -> EffortSettings:
    """从 config.yaml 的 ``api.effort`` 配置构建档位集合。

    不配置或为 null 时返回禁用状态，不发送任何强度参数。配置了 effort 时，
    ``levels`` 必须是非空映射（档位名 → 发给接口的取值），``default`` 可选且
    必须是 levels 中的档位名。配置错误直接抛出 ValueError。
    """
    if effort_config is None:
        return EffortSettings(levels=MappingProxyType({}), default=None)
    if not isinstance(effort_config, Mapping):
        raise ValueError("api.effort 必须是映射，包含 levels 和可选的 default")

    unknown = sorted(
        str(field) for field in set(effort_config.keys()) - _EFFORT_FIELDS
    )
    if unknown:
        raise ValueError(
            f"api.effort 含未知字段 {', '.join(unknown)}；"
            "可用字段: default、levels"
        )

    raw_levels = effort_config.get("levels")
    if raw_levels is None:
        raise ValueError("api.effort.levels 必填且不能为空")
    if not isinstance(raw_levels, Mapping):
        raise ValueError(
            "api.effort.levels 必须是映射：档位名 → 发给接口的取值"
        )

    levels: Dict[str, str] = {}
    for raw_name, raw_value in raw_levels.items():
        name = _normalize_level_name(raw_name)
        if name in levels:
            raise ValueError(
                "api.effort.levels 中的档位名重复"
                f"（忽略大小写和首尾空白）: {raw_name!r}"
            )
        if not isinstance(raw_value, str) or not raw_value.strip():
            raise ValueError(f"api.effort.levels.{name} 的值必须是非空字符串")
        levels[name] = raw_value.strip()
    if not levels:
        raise ValueError(
            "api.effort.levels 不能为空；不需要思考强度档位时请移除 api.effort"
        )

    raw_default = effort_config.get("default")
    default_name: Optional[str] = None
    if raw_default is not None:
        if not isinstance(raw_default, str):
            raise ValueError("api.effort.default 必须是档位名")
        normalized_default = raw_default.strip().lower()
        if normalized_default not in levels:
            choices = "、".join(levels)
            raise ValueError(
                f"api.effort.default={raw_default!r} 不是已配置的档位；"
                f"可用档位: {choices}"
            )
        default_name = normalized_default

    return EffortSettings(levels=MappingProxyType(levels), default=default_name)
