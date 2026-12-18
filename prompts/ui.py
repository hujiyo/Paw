"""终端文案：启动信息、命令帮助与状态消息。"""

from typing import Dict


class UIPrompts:
    """用户界面相关的提示词"""
    
    @staticmethod
    def get_startup_messages() -> Dict[str, str]:
        """启动信息"""
        return {
            "banner": "Paw",
            "version": "v1.0",
            "goodbye": "\nBye!",
            "interrupted": "\n\nInterrupted"
        }
    
    @staticmethod
    def get_command_help() -> str:
        """命令帮助"""
        return (
            "Commands: /help /status /clear /new /fork /resume /delete-session /rename "
            "/mode /model /effort /chunks /messages /retry /edit "
            "/compact /context /context auto-edit /context stats /exit"
        )
    
    @staticmethod
    def get_status_messages() -> Dict[str, str]:
        """状态消息"""
        return {
            "history_cleared": "History cleared",
            "max_steps_reached": "\n达到最大步数限制",
            "checking_models": "检测可用模型...",
            "using_default_model": "使用默认模型",
            "model_prompt": "Select model (number or Enter for first): ",
            "invalid_number": "Invalid number",
            "please_enter_number": "Please enter a number",
            "using_first_model": "\nUsing first model"
        }
