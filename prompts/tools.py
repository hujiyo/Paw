"""工具相关提示词：执行前缀与错误消息。"""

from typing import Dict


class ToolPrompts:
    """工具相关的提示词"""
    
    @staticmethod
    def get_tool_execution_prefix() -> str:
        """工具执行前缀（emoji）"""
        return "🔨"
    
    @staticmethod
    def get_error_messages() -> Dict[str, str]:
        """错误消息"""
        return {
            "unknown_tool": "错误：未知工具 {tool_name}",
            "command_success": "成功：命令执行完成",
            "unknown_error": "错误：操作失败（未知原因）",
            "api_error": "错误：API调用失败[{status}] - {error}",
            "connection_error": "错误：连接失败 - {error}",
            "parameter_missing": "错误：缺少参数 {param}",
            "parameter_invalid": "错误：参数 {param} 无效 - {reason}"
        }
