#!/usr/bin/env python
"""配置化的对话模式注册表。

模式完全来自 config.yaml 的 ``modes`` 配置；不配置时只有内置的 default
模式。default 始终使用默认 Paw 角色；其他模式可以追加到默认角色后，也可以
通过 ``replace_persona: true`` 替换默认角色层。固定运行层和 Skill 清单由
主流程另行附加，不属于模式配置。
"""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Tuple


DEFAULT_MODE = "default"
_MODE_FIELDS = frozenset({"prompt", "replace_persona"})


@dataclass(frozen=True)
class ModeDefinition:
    """单个对话模式的定义。"""

    name: str
    prompt: str = ""
    replace_persona: bool = False


class ModeRegistry:
    """只读的对话模式集合，始终包含 default。"""

    def __init__(self, definitions: Mapping[str, ModeDefinition]):
        self._definitions = MappingProxyType(dict(definitions))

    @property
    def names(self) -> Tuple[str, ...]:
        """按配置顺序返回所有可用模式名。"""
        return tuple(self._definitions)

    @property
    def definitions(self) -> Mapping[str, ModeDefinition]:
        """返回只读的模式定义映射。"""
        return self._definitions

    def normalize_name(self, mode: str) -> str:
        """规范化模式名并校验其存在。

        忽略首尾空白和大小写（如 " Coding " 规范化为 "coding"）。

        Raises:
            TypeError: mode 不是字符串
            ValueError: mode 不是当前配置中的模式
        """
        if not isinstance(mode, str):
            raise TypeError(f"模式名必须是字符串，收到 {type(mode).__name__}")
        normalized = mode.strip().lower()
        if normalized not in self._definitions:
            choices = "、".join(self.names)
            raise ValueError(f"未知对话模式 {mode!r}，可用模式: {choices}")
        return normalized

    def is_valid_mode(self, mode: Any) -> bool:
        """判断 mode 是否为当前可用的模式（忽略大小写和首尾空白）。"""
        try:
            self.normalize_name(mode)
        except (TypeError, ValueError):
            return False
        return True

    def get(self, mode: str) -> ModeDefinition:
        """按名称获取模式定义。"""
        return self._definitions[self.normalize_name(mode)]

    def list_modes(self) -> List[str]:
        """返回可用模式名称列表（新列表，修改它不影响注册表）。"""
        return list(self.names)

    def list_modes_with_meta(self) -> List[Dict[str, Any]]:
        """返回可用模式的展示信息。"""
        result: List[Dict[str, Any]] = []
        for name, definition in self._definitions.items():
            if name == DEFAULT_MODE:
                desc = "默认 Paw 角色"
            elif definition.replace_persona:
                desc = "替换默认角色"
            else:
                desc = "附加到默认角色"
            result.append(
                {
                    "name": name,
                    "label": name,
                    "desc": desc,
                    "replace_persona": definition.replace_persona,
                }
            )
        return result


def _normalize_config_name(raw_name: Any) -> str:
    if not isinstance(raw_name, str):
        raise ValueError(f"modes 的模式名必须是字符串，收到 {type(raw_name).__name__}")
    name = raw_name.strip().lower()
    if not name:
        raise ValueError("modes 的模式名不能为空")
    if any(char.isspace() for char in name):
        raise ValueError(f"modes 的模式名不能包含空白字符: {raw_name!r}")
    return name


def build_mode_registry(modes_config: Any = None) -> ModeRegistry:
    """从 config.yaml 的 ``modes`` 配置构建模式注册表。

    ``modes`` 缺省或为空时只有 default。每个自定义模式必须有非空 ``prompt``，
    可选 ``replace_persona`` 布尔值（默认 false）。配置错误直接抛出 ValueError，
    不静默忽略无效模式。
    """
    definitions = {
        DEFAULT_MODE: ModeDefinition(name=DEFAULT_MODE),
    }
    if modes_config is None:
        return ModeRegistry(definitions)
    if not isinstance(modes_config, Mapping):
        raise ValueError("modes 必须是映射：模式名 → 模式配置")

    for raw_name, raw_value in modes_config.items():
        name = _normalize_config_name(raw_name)
        if name == DEFAULT_MODE:
            raise ValueError("modes.default 是内置基准模式，不能配置")
        if name in definitions:
            raise ValueError(f"modes 中的模式名重复（忽略大小写和首尾空白）: {raw_name!r}")
        if not isinstance(raw_value, Mapping):
            raise ValueError(f"modes.{name} 必须是映射，包含 prompt 等字段")
        unknown = sorted(str(field) for field in set(raw_value.keys()) - _MODE_FIELDS)
        if unknown:
            raise ValueError(
                f"modes.{name} 含未知字段 {', '.join(unknown)}；"
                "可用字段: prompt、replace_persona"
            )
        if "prompt" not in raw_value:
            raise ValueError(f"modes.{name}.prompt 必填")
        prompt = raw_value["prompt"]
        if not isinstance(prompt, str):
            raise ValueError(f"modes.{name}.prompt 必须是字符串")
        prompt = prompt.strip()
        if not prompt:
            raise ValueError(f"modes.{name}.prompt 不能为空")
        replace_persona = raw_value.get("replace_persona", False)
        if not isinstance(replace_persona, bool):
            raise ValueError(f"modes.{name}.replace_persona 必须是 true 或 false")
        definitions[name] = ModeDefinition(
            name=name,
            prompt=prompt,
            replace_persona=replace_persona,
        )

    return ModeRegistry(definitions)
