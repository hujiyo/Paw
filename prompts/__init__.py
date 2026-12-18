"""提示词包：固定运行层、默认角色层、终端文案与工具文案。"""

from .system import SystemPrompts
from .tools import ToolPrompts
from .ui import UIPrompts

__all__ = [
    "SystemPrompts",
    "UIPrompts",
    "ToolPrompts",
]
