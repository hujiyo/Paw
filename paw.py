#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Paw的启动器
统一入口，上帝视角，完全可视化
科幻风格的神经界面体验
"""

import os
import sys
import json
import asyncio
import argparse
import signal
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple
import re
import yaml
import aiohttp
import time

# 设置环境为UTF-8（Windows兼容）
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')
    os.environ['PYTHONIOENCODING'] = 'utf-8'

# 导入核心组件
from tools import BaseTools
from chunk_system import ChunkManager, ChunkType, Chunk
from context_usage import build_context_usage
from tool_definitions import TOOLS_SCHEMA, register_all_tools, register_web_tools, get_tools_schema
from web_tools import WebTools
from tool_registry import ToolRegistry
from prompts import SystemPrompts, UIPrompts, ToolPrompts
from ui import UI, ThinkingIndicator
from branch_executor import AutoContextManager
from call import LLMClient, LLMConfig
from compaction import CompactionError, summarize_conversation
from config_utils import resolve_api_key
from effort_config import AUTO_EFFORT, build_effort_settings
from mode_prompts import DEFAULT_MODE, build_mode_registry
from session_store import EmptySessionError, SessionStore, has_valid_user_message
from tool_runtime import run_tool


TIME_CONTEXT_REFRESH_SECONDS = 600


def _as_naive_local(value: datetime) -> datetime:
    """把带有偏移的时间换算成本地无偏移时间，便于与 datetime.now() 相减。"""
    if value.tzinfo is not None:
        return value.astimezone().replace(tzinfo=None)
    return value


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}秒"
    if total < 3600:
        return f"{total // 60}分{total % 60}秒"
    return f"{total // 3600}小时{(total % 3600) // 60}分"


class Paw:
    """
    Paw - 数字生命体主程序
    统一标准启动，完全可视化，上帝视角
    """

    def __init__(self, api_url: str = None, model: str = None, api_key: str = None, minimal: bool = False, workspace_dir: str = None):
        """初始化

        Args:
            api_url: API地址，如果为None则从config.yaml或环境变量读取
            model: 模型名称，如果为None则从config.yaml或环境变量读取
            api_key: API密钥，如果为None则从config.yaml或环境变量读取
            minimal: 是否使用极简模式（减少状态栏等装饰）
            workspace_dir: 工作目录路径，如果为None则从 PAW_HOME 环境变量读取
        """
        # 基础配置
        self._startup_t0 = time.perf_counter()
        self._startup_marks = []

        def _mark(label: str):
            now = time.perf_counter()
            self._startup_marks.append((label, now - self._startup_t0))

        # UI系统（统一入口）
        self.ui = UI(minimal_mode=minimal)
        _mark("UI 初始化")

        # 读取配置文件
        config = self._load_config()
        self.config = config
        _mark("读取 config.yaml")
        
        # 从配置读取身份信息（支持用户自定义名字和称谓）
        # 变量命名: paw=Paw的名字, hujiyo=用户名, honey=用户昵称
        identity = config.get('identity', {})
        self.paw = identity.get('name', 'Paw')
        self.hujiyo = identity.get('username', 'hujiyo')
        self.honey = identity.get('honey', '老公')
        self.mode_registry = build_mode_registry(config.get('modes'))

        # 核心组件（传递配置和工作目录）
        self.tools = BaseTools(sandbox_dir=workspace_dir, config=config)
        _mark("BaseTools 初始化")
        
        # 保存工作目录信息（用于提示词）
        self.workspace_dir = self.tools.sandbox_dir
        self.workspace_name = self.workspace_dir.name
        
        # 注册所有工具到 ToolRegistry
        register_all_tools(self.tools)
        _mark("注册工具")
        
        # API配置（优先级：参数 > config.yaml > 环境变量 > 默认值）
        api_config = config.get('api') or {}
        self.api_url = api_url or api_config.get('url') or os.getenv("API_URL", "http://localhost:1234/v1/chat/completions")
        self.model = model or api_config.get('model') or os.getenv("MODEL", None)
        self.api_key = resolve_api_key(api_config, explicit_key=api_key)
        self.api_style = api_config.get('style') or "auto"
        self.api_temperature = float(api_config.get('temperature', 0.7))
        self.api_max_tokens = int(api_config.get('max_tokens', 32768))
        self.api_extra_body = api_config.get('extra_body') or {}
        self.show_reasoning = bool(api_config.get('show_reasoning', False))
        self.effort_settings = build_effort_settings(api_config.get('effort'))
        self.tool_timeout = float((config.get('tool_execution') or {}).get('timeout', 30.0))
        
        # LLM 客户端（统一的 API 调用）
        self.llm = LLMClient(LLMConfig(
            api_url=self.api_url,
            model=self.model,
            api_key=self.api_key,
            style=self.api_style,
            temperature=self.api_temperature,
            max_tokens=self.api_max_tokens,
            extra_body=self.api_extra_body,
        ))
        
        # Web 工具（需要 API 配置来生成摘要）
        self.web_tools = WebTools(
            config=config.get('web', {}),
            api_url=self.api_url,
            model_getter=lambda: self.model,  # 动态获取当前模型
            api_key=self.api_key
        )
        register_web_tools(self.web_tools)
        _mark("WebTools 初始化")
        
        # 上下文管理（使用语块系统，传入工具schema）
        self.chunk_manager = ChunkManager(max_tokens=64000, tools_schema=TOOLS_SCHEMA)
        _mark("ChunkManager 初始化")

        # 会话状态
        import uuid
        self.session_id = str(uuid.uuid4())[:8]
        self.current_session_id: Optional[str] = None
        self.current_mode: str = DEFAULT_MODE
        self.current_effort: Optional[str] = None
        self.session_store = SessionStore()
        self._startup_resume = None
        self._turn_active = False
        self._stop_requested = False
        self._main_task = None
        
        # 上下文分支管理器（延迟初始化，等API配置确定后）
        self.context_manager = None
        
        # 系统提示词（第一人称）
        self.system_prompt = self._create_system_prompt()
        _mark("构建 system_prompt")
        
        # 注意：消息历史现在完全由chunk_manager管理
        # 不再使用self.messages
        
        # 启动耗时记录仅供内部排查，不对用户输出
    
    def _load_config(self) -> dict:
        """加载config.yaml配置文件"""
        override = os.getenv("PAW_CONFIG_PATH")
        config_path = Path(override).expanduser() if override else Path(__file__).parent / "config.yaml"
        if config_path.exists():
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    return yaml.safe_load(f) or {}
            except Exception as e:
                self.ui.print_error(f"警告: 无法读取config.yaml - {e}")
                return {}
        return {}
    
    # ==================== 会话持久化 ====================

    def _new_session_meta(self) -> Dict[str, Any]:
        return self.session_store.new_session(
            workspace_dir=str(self.workspace_dir),
            model=self.model,
            mode=self.current_mode,
            effort=self.current_effort,
        )

    def _ensure_session_id(self) -> str:
        if not self.current_session_id:
            self.current_session_id = self._new_session_meta()["session_id"]
        return self.current_session_id

    def _persist_session(self, allow_empty: bool = False) -> Optional[Dict[str, Any]]:
        """保存当前会话并返回元数据；没有有效用户消息时不创建记录。"""
        if not self.current_session_id:
            if not allow_empty and not has_valid_user_message(self.chunk_manager):
                return None
            self._ensure_session_id()
        try:
            meta = self.session_store.save(
                self.chunk_manager,
                self.current_session_id,
                workspace_dir=str(self.workspace_dir),
                model=self.model,
                mode=self.current_mode,
                effort=self.current_effort,
                allow_empty=allow_empty,
            )
        except EmptySessionError:
            return None
        except Exception as e:
            self.ui.print_error(f"[会话] 保存失败: {e}")
            return None
        self.session_id = meta["session_id"]
        return meta

    def _start_new_session(self, save_current: bool = True) -> None:
        """结束当前会话状态并准备一个延迟落库的新会话。"""
        if save_current:
            self._persist_session()
        if not self.mode_registry.is_valid_mode(self.current_mode):
            removed_mode = self.current_mode
            self.current_mode = DEFAULT_MODE
            self.ui.print_dim(
                f"[模式] {removed_mode} 已不在当前配置中，新会话使用 default"
            )
        if getattr(self, "tools", None) is not None:
            self.tools.reset_session_state()
        self.tools._todo_plan = []
        self.current_effort = None
        self.chunk_manager.clear()
        self.current_session_id = self._new_session_meta()["session_id"]
        self.system_prompt = self._create_system_prompt()
        if self.context_manager is not None:
            self.context_manager.branch_manager.main_chunk_manager = self.chunk_manager

    def _resolve_session_id(self, query: str) -> Optional[str]:
        query = (query or "").strip()
        if not query:
            return None
        sessions = self.session_store.list_sessions(limit=1000)
        for session in sessions:
            if session["session_id"] == query:
                return query
        matches = [s["session_id"] for s in sessions if s["session_id"].startswith(query)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            self.ui.print_error(
                f"[会话] ID 前缀 {query} 不唯一: " + ", ".join(matches[:5])
            )
        else:
            self.ui.print_error(f"[会话] 不存在: {query}")
        return None

    def _show_sessions(self) -> None:
        sessions = self.session_store.list_sessions(limit=100)
        if not sessions:
            self.ui.print_dim("[会话] 还没有保存的会话")
            return
        self.ui.print_dim("[会话] 已保存的会话（* 为当前会话）:")
        for item in sessions:
            marker = "*" if item["session_id"] == self.current_session_id else " "
            updated = item["updated_at"][5:16].replace("T", " ")
            model = item.get("model") or "未记录模型"
            self.ui.print_dim(
                f" {marker} {item['session_id']}  {item['title']}  "
                f"[{item['turn_count']} 轮 · {model} · {item['mode']} · {updated}]"
            )

    def _restore_todo_state(self) -> None:
        """从当前上下文的最后一次 update_plan 结果恢复计划状态。"""
        plan = []
        for chunk in self.chunk_manager.chunks:
            if chunk.chunk_type != ChunkType.TOOL_RESULT:
                continue
            if chunk.metadata.get("name") != "update_plan":
                continue
            try:
                payload = json.loads(chunk.content)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(payload, dict) and isinstance(payload.get("plan"), list):
                plan = payload["plan"]
        self.tools._todo_plan = plan

    def _load_session(self, session_id: str) -> bool:
        record = self.session_store.load(session_id)
        if record is None:
            self.ui.print_error(f"[会话] 不存在: {session_id}")
            return False
        workspace = None
        if record.workspace_dir:
            workspace = Path(record.workspace_dir).expanduser().resolve()
            if not workspace.exists():
                self.ui.print_error(f"[会话] 原工作目录不存在: {workspace}")
                return False
        try:
            restored = ChunkManager.from_json(
                record.chunks,
                max_tokens=self.chunk_manager.max_tokens,
                tools_schema=TOOLS_SCHEMA,
            )
        except (TypeError, ValueError) as e:
            self.ui.print_error(f"[会话] 无法恢复 {session_id}: {e}")
            return False
        raw_mode = (
            record.mode
            if isinstance(record.mode, str) and record.mode.strip()
            else DEFAULT_MODE
        )
        mode_missing = not self.mode_registry.is_valid_mode(raw_mode)
        if mode_missing:
            mode = raw_mode.strip().lower()
        else:
            mode = self.mode_registry.normalize_name(raw_mode)

        self._persist_session()
        self.tools.reset_session_state()

        self.chunk_manager = restored
        self.current_session_id = record.session_id
        self.current_mode = mode
        self.current_effort = self._restore_effort_override(record.effort)
        if record.model:
            self.model = record.model
            self.llm.config.model = record.model
        if workspace is not None and workspace != self.workspace_dir:
            self.workspace_dir = workspace
            self.workspace_name = workspace.name
            self.tools.sandbox_dir = workspace
        restored_system = [
            chunk.content
            for chunk in self.chunk_manager.chunks
            if chunk.chunk_type == ChunkType.SYSTEM
        ]
        if mode_missing and restored_system:
            self.system_prompt = restored_system[-1]
            self.ui.print_dim(
                f"[会话] 模式 {mode} 已不在当前配置中，"
                "沿用会话保存的系统提示词；可用 /mode 切换"
            )
        elif mode_missing:
            self.current_mode = DEFAULT_MODE
            self.system_prompt = self._create_system_prompt()
            self.ui.print_dim(
                f"[会话] 模式 {mode} 已不在当前配置中且缺少系统提示词快照，使用 default"
            )
        elif restored_system:
            # 恢复会话沿用快照里的系统提示词，保持模型可见前缀与保存前一致；
            # 只有缺少系统提示词的旧快照才在这里生成。
            self.system_prompt = restored_system[-1]
        else:
            self.system_prompt = self._create_system_prompt()
        if self.context_manager is not None:
            self.context_manager.branch_manager.main_chunk_manager = self.chunk_manager
            self.context_manager.executor_config.model = self.model
        self._restore_todo_state()
        self.ui.refresh_conversation_history(
            self.chunk_manager.chunks,
            self.model,
        )
        self.ui.print_dim(f"[会话] 已加载 {record.session_id}: {record.title}")
        return True

    def _change_mode(self, value: str) -> bool:
        try:
            mode_definition = self.mode_registry.get(value)
        except (TypeError, ValueError) as e:
            self.ui.print_error(f"[模式] {e}")
            return False
        self.current_mode = mode_definition.name
        self.system_prompt = self._create_system_prompt()
        self._persist_session()
        self.ui.print_dim(f"[模式] 已切换为 {mode_definition.name}")
        return True

    def _current_effort_name(self) -> Optional[str]:
        if self.current_effort is not None:
            return self.current_effort
        return self.effort_settings.default

    def _current_effort_value(self) -> Optional[str]:
        name = self._current_effort_name()
        if name is None:
            return None
        return self.effort_settings.levels[name]

    def _restore_effort_override(self, saved_effort: Any) -> Optional[str]:
        """恢复会话保存的档位；已从配置删除时提示并改用当前默认值。"""
        if saved_effort is None:
            return None
        if isinstance(saved_effort, str) and saved_effort.strip():
            try:
                return self.effort_settings.normalize_name(saved_effort)
            except ValueError:
                pass
        fallback = self.effort_settings.default
        if fallback is None:
            target = "接口默认（不发送强度参数）"
        else:
            target = f"配置默认档位 {fallback}"
        self.ui.print_dim(
            f"[思考强度] 会话保存的档位 {saved_effort} 已不在当前配置中，已改用{target}"
        )
        return None

    def _format_effort_choices(self) -> str:
        return "、".join(
            f"{name}={value}" for name, value in self.effort_settings.levels.items()
        )

    def _handle_effort_command(self, user_input: str) -> None:
        if not self.effort_settings.enabled:
            self.ui.print_dim(
                "[思考强度] 未配置档位；请在 config.yaml 的 api.effort 中配置 levels"
            )
            return
        parts = user_input.split()
        if len(parts) == 1:
            name = self._current_effort_name()
            choices = self._format_effort_choices()
            if name is None:
                self.ui.print_dim(
                    f"[思考强度] 当前: 接口默认（不发送强度参数） | 可选: {choices}"
                )
            else:
                source = "当前会话" if self.current_effort is not None else "配置默认"
                self.ui.print_dim(
                    f"[思考强度] 当前: {name}（{source}，"
                    f"发送值 {self.effort_settings.levels[name]}） | 可选: {choices}"
                )
            return
        if len(parts) != 2:
            self.ui.print_dim("用法: /effort | /effort <档位名> | /effort auto")
            return
        value = parts[1]
        if value.strip().lower() == AUTO_EFFORT:
            self.current_effort = None
            self._persist_session()
            fallback = self.effort_settings.default
            if fallback is None:
                self.ui.print_dim(
                    "[思考强度] 已清除会话档位，使用接口默认（不发送强度参数）"
                )
            else:
                self.ui.print_dim(
                    f"[思考强度] 已清除会话档位，使用配置默认档位 {fallback}"
                )
            return
        try:
            name = self.effort_settings.normalize_name(value)
        except (TypeError, ValueError) as exc:
            self.ui.print_error(f"[思考强度] {exc}")
            return
        self.current_effort = name
        self._persist_session()
        self.ui.print_dim(
            f"[思考强度] 已切换为 {name}（当前会话，"
            f"发送值 {self.effort_settings.levels[name]}）"
        )

    def _show_status(self) -> None:
        usage = self._get_context_usage()
        self.ui.print_dim(
            f"[状态] 会话: {self.current_session_id or '未开始'} | 工作目录: {self.workspace_dir}"
        )
        effort_text = ""
        if self.effort_settings.enabled:
            effort_name = self._current_effort_name()
            if effort_name is None:
                effort_text = " | 思考强度: 接口默认"
            else:
                source = "当前会话" if self.current_effort is not None else "配置默认"
                effort_text = f" | 思考强度: {effort_name}（{source}）"
        self.ui.print_dim(
            f"[状态] 模型: {self.model} | 模式: {self.current_mode}{effort_text} | "
            f"上下文: {usage.total}/{usage.budget} tokens | "
            f"活动语块: {len(self.chunk_manager.get_active_chunks())}"
        )

    def _get_context_usage(self):
        """实时估算当前上下文占用。"""
        return build_context_usage(
            self.chunk_manager,
            self.model,
            skills_prompt=self.tools.get_skills_prompt(),
        )

    def _show_context_usage(self) -> None:
        self.ui.show_context_usage(self._get_context_usage())

    async def _compact_context(self, instructions: Optional[str] = None) -> bool:
        """用一次无工具摘要替换当前模型可见的对话上下文。"""
        conversation = [
            message
            for message in self.chunk_manager.get_context_for_llm()
            if message.get("role") != "system"
        ]
        if not conversation:
            self.ui.print_dim("[压缩] 当前没有可压缩的对话")
            return False

        self.ui.print_dim("[压缩] 正在生成上下文摘要...")
        try:
            summary = await summarize_conversation(
                self.llm, conversation, instructions
            )
        except CompactionError as exc:
            self.ui.print_error(f"[压缩] {exc}")
            return False

        before = self._get_context_usage()
        self.chunk_manager.add_compact_summary(
            summary,
            instructions=instructions,
            context_tokens_before=before.total,
        )
        after = self._get_context_usage()
        self._persist_session()
        self.ui.refresh_conversation_history(
            self.chunk_manager.chunks,
            self.model,
        )
        self.ui.print_dim(
            f"[压缩] 上下文已压缩: {before.total} → {after.total} tokens"
        )
        return True

    def _handle_sigint(self, signum, frame) -> None:
        """生成中把 Ctrl+C 转为当前轮次的停止请求；空闲时取消输入。"""
        if self._turn_active:
            self._stop_requested = True
            if self._main_task is not None:
                self._main_task.cancel()
            return
        raise KeyboardInterrupt

    def _create_system_prompt(self) -> str:
        """按固定运行层、当前角色层和 Skill 清单组合系统提示词。"""
        # 获取终端状态
        terminal_status = self.tools.get_terminal_status()
        
        # 构建终端信息
        active_sessions = terminal_status.get('active_session_ids', [])
        if active_sessions:
            terminal_info = (
                f"工作目录: {terminal_status.get('working_directory')}；"
                f"运行中的终端会话: {', '.join(str(item) for item in active_sessions)}"
            )
        else:
            terminal_info = (
                f"工作目录: {terminal_status.get('working_directory')}；"
                "没有运行中的终端会话"
            )
        
        runtime_prompt = SystemPrompts.get_runtime_prompt(
            self.workspace_name, terminal_info
        )
        mode_definition = self.mode_registry.get(self.current_mode)
        if mode_definition.replace_persona:
            role_prompt = mode_definition.prompt
        else:
            role_prompt = SystemPrompts.get_default_persona_prompt(
                self.paw, hujiyo=self.hujiyo, honey=self.honey
            )
            if mode_definition.prompt:
                role_prompt = role_prompt + "\n\n" + mode_definition.prompt
        prompt = runtime_prompt + "\n\n" + role_prompt

        # 注入可用 Skill 清单（正文在模型调用 load_skill 时再读取）
        skills_prompt = self.tools.get_skills_prompt()
        if skills_prompt:
            prompt = prompt + "\n\n" + skills_prompt
        
        # 添加或更新系统提示词到语块管理器
        has_system = any(c.chunk_type == ChunkType.SYSTEM for c in self.chunk_manager.chunks)
        if has_system:
            self.chunk_manager.update_latest_system_prompt(prompt)
        else:
            self.chunk_manager.add_system_prompt(prompt)
        return prompt

    def _maybe_add_time_context(self, force: bool = False) -> Optional[Chunk]:
        """在模型可见上下文末尾追加时间读数，不改写已有前缀。

        新用户回合总会采样一次；工具循环中仅当距上一次读数超过
        TIME_CONTEXT_REFRESH_SECONDS 时追加。读数写入语块并随会话持久化，
        恢复会话后原有前缀保持不变。
        """
        now = datetime.now()
        active = [chunk for _, chunk in self.chunk_manager.get_active_chunks()]
        previous = None
        last_time_context = None
        for chunk in reversed(active):
            if chunk.chunk_type in (ChunkType.SYSTEM, ChunkType.COMPACT):
                continue
            if previous is None and chunk.chunk_type in (
                ChunkType.USER,
                ChunkType.ASSISTANT,
                ChunkType.TOOL_RESULT,
                ChunkType.TIME_CONTEXT,
            ):
                previous = chunk
            if chunk.chunk_type == ChunkType.TIME_CONTEXT:
                last_time_context = chunk
                break

        if not force and last_time_context is not None:
            elapsed = (
                now - _as_naive_local(last_time_context.timestamp)
            ).total_seconds()
            if elapsed < TIME_CONTEXT_REFRESH_SECONDS:
                return None

        local_now = now.astimezone()
        offset = local_now.strftime("%z")
        offset_text = (
            f"UTC{offset[:3]}:{offset[3:]}" if len(offset) == 5 else "本地时区"
        )
        if previous is None:
            baseline = "上一条模型可见消息"
            elapsed_text = "unavailable"
        else:
            baseline = (
                "上一条时间上下文"
                if previous.chunk_type == ChunkType.TIME_CONTEXT
                else "上一条模型可见消息"
            )
            elapsed_text = _format_elapsed(
                (now - _as_naive_local(previous.timestamp)).total_seconds()
            )

        text = (
            "time-context\n"
            "系统在发送本请求前采样的当前时间（不是用户输入）:\n"
            f"- 当前时间: {local_now.isoformat(timespec='seconds')}\n"
            f"- 时区偏移: {offset_text}\n"
            f"- 距{baseline}: {elapsed_text}"
        )
        chunk = self.chunk_manager.add_time_context(text)
        chunk.timestamp = now
        return chunk
    
    def _try_fix_json(self, raw_json: str) -> dict:
        """尝试修复常见的 JSON 格式问题
        
        Args:
            raw_json: 原始的无效 JSON 字符串
            
        Returns:
            修复后的 dict，如果无法修复则返回 None
        """
        import re
        
        fixed = raw_json.strip()
        
        # 1. 补全被截断的 JSON（缺少结尾 }）
        if not fixed.endswith('}'):
            fixed += '}'
        
        # 2. 修复未加引号的值，如 "includes":*.py -> "includes":"*.py"
        # 匹配 :"值" 或 :值 的模式，值不是 { [ " 数字 true false null 开头的
        fixed = re.sub(
            r':(\s*)([^"\[\]{}\s,][^,}\]]*?)(\s*[,}])',
            r':"\2"\3',
            fixed
        )
        
        # 3. 修复数组中未加引号的值，如 [*.py] -> ["*.py"]
        fixed = re.sub(
            r'\[(\s*)([^"\[\]{}\s,][^,\]]*?)(\s*)\]',
            r'["\2"]',
            fixed
        )
        
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            pass
        
        # 4. 更激进的修复：尝试用 ast.literal_eval（处理单引号等）
        try:
            import ast
            # 把单引号替换成双引号
            fixed2 = raw_json.replace("'", '"')
            return json.loads(fixed2)
        except:
            pass
        
        return None
    
    def _get_tool_display(self, tool_name: str, result: str, args: dict = None) -> dict:
        """生成工具显示信息
        
        Returns:
            {
                'line1': 第一行内容,
                'line2': 第二行内容(可选),
                'has_line2': 是否有第二行
            }
        """
        args = args or {}
        
        if tool_name == "run_command":
            cmd = args.get("command", "")[:60]
            return {'line1': cmd, 'line2': '', 'has_line2': False, 'is_command': True}
        
        elif tool_name == "interrupt_command":
            session_id = args.get("session_id", "?")
            return {'line1': f'session {session_id}', 'line2': '', 'has_line2': False}

        elif tool_name == "write_stdin":
            session_id = args.get("session_id", "?")
            chars = args.get("chars", "")
            action = "输入" if chars else "等待输出"
            return {'line1': f'session {session_id} · {action}', 'line2': '', 'has_line2': False}
        
        elif tool_name == "read_file":
            path = args.get("file_path", "")
            filename = path.split('/')[-1].split('\\')[-1] if path else ""
            total_lines = result.count('\n') + 1 if result else 0
            offset = args.get("offset")
            limit = args.get("limit")
            if offset and limit:
                end = offset + limit - 1
                range_str = f"({offset}-{end}/{total_lines})"
            elif offset:
                range_str = f"({offset}-end/{total_lines})"
            else:
                range_str = f"(all {total_lines}行)"
            return {'line1': f"{filename} {range_str}", 'line2': '', 'has_line2': False}
        
        elif tool_name == "create_file":
            path = args.get("file_path", "")
            filename = path.split('/')[-1].split('\\')[-1] if path else ""
            return {'line1': filename, 'line2': '', 'has_line2': False}

        elif tool_name == "edit_file":
            path = args.get("file_path", "")
            filename = path.split('/')[-1].split('\\')[-1] if path else ""
            return {'line1': filename, 'line2': '', 'has_line2': False}

        elif tool_name == "glob":
            pattern = args.get("pattern", "")
            lines = [
                line for line in result.strip().split('\n')
                if line and not line.startswith('[') and not line.startswith('No matches')
            ]
            if not lines:
                return {'line1': f'"{pattern}" 无匹配', 'line2': '', 'has_line2': False}
            names = [line.rstrip('/').split('/')[-1] for line in lines[:3]]
            preview = ', '.join(names)
            if len(lines) > 3:
                preview += f'... (+{len(lines)-3})'
            return {'line1': f'"{pattern}" {len(lines)}匹配', 'line2': preview, 'has_line2': True}

        elif tool_name == "grep":
            pattern = args.get("pattern", "")
            result_text = result.strip()
            if not result_text or result_text.startswith('No matches found'):
                return {'line1': f'"{pattern}" 无匹配', 'line2': '', 'has_line2': False}
            lines = [line for line in result_text.split('\n') if line and not line.startswith('[')]
            first = lines[0] if lines else ''
            summary = first[:60] + '...' if len(first) > 60 else first
            if len(lines) > 1:
                summary += f' (+{len(lines)-1})'
            return {'line1': f'"{pattern}"', 'line2': summary, 'has_line2': True}

        elif tool_name == "update_plan":
            # 解析 JSON 结果
            try:
                data = json.loads(result) if isinstance(result, str) else result
                if not data.get("success"):
                    return {'line1': data.get("error", "未知错误"), 'line2': '', 'has_line2': False}
                completed = data.get("completed", 0)
                total = data.get("total", 0)
                explanation = data.get("explanation", "")
                plan = data.get("plan", [])
                # line1: 进度摘要
                line1 = f"{completed}/{total} completed"
                if explanation:
                    line1 = f"{explanation} ({line1})"
                # line2: 每个步骤一行
                if plan:
                    status_icons = {"pending": "○", "in_progress": "◉", "completed": "●"}
                    lines = []
                    for item in plan:
                        icon = status_icons.get(item["status"], "○")
                        step = item["step"][:50] + "..." if len(item["step"]) > 50 else item["step"]
                        lines.append(f"{icon} {step}")
                    return {'line1': line1, 'line2': '\n'.join(lines), 'has_line2': True}
                return {'line1': line1, 'line2': '', 'has_line2': False}
            except:
                return {'line1': '计划已更新', 'line2': '', 'has_line2': False}
        
        elif tool_name == "get_plan":
            # 解析 JSON 结果
            try:
                data = json.loads(result) if isinstance(result, str) else result
                plan = data.get("plan", [])
                completed = data.get("completed", 0)
                total = data.get("total", 0)
                if not plan:
                    return {'line1': '无计划', 'line2': '', 'has_line2': False}
                # line1: 进度
                line1 = f"{completed}/{total} completed"
                # line2: 步骤列表
                status_icons = {"pending": "○", "in_progress": "◉", "completed": "●"}
                lines = []
                for item in plan:
                    icon = status_icons.get(item["status"], "○")
                    step = item["step"][:50] + "..." if len(item["step"]) > 50 else item["step"]
                    lines.append(f"{icon} {step}")
                return {'line1': line1, 'line2': '\n'.join(lines), 'has_line2': True}
            except:
                return {'line1': '查询计划', 'line2': '', 'has_line2': False}
        
        elif tool_name == "search_web":
            query = args.get("query", "")
            # 解析 JSON 结果
            try:
                import json
                data = json.loads(result) if isinstance(result, str) else result
                results = data.get("results", [])
                count = len(results)
                if count == 0:
                    return {'line1': f'无结果 "{query}"', 'line2': '', 'has_line2': False}
                # 每行显示: [id] title
                lines = []
                for r in results:
                    url_id = r.get("id", "????")
                    title = r.get("title", "")
                    if len(title) > 55:
                        title = title[:52] + "..."
                    lines.append(f"[{url_id}] {title}")
                # 把条数放前面，query 放后面（会被截断）
                return {'line1': f'{count}条 "{query}"', 'line2': '\n'.join(lines), 'has_line2': True}
            except:
                return {'line1': f'"{query}"', 'line2': '', 'has_line2': False}
        
        elif tool_name == "load_url_content":
            url_arg = args.get("url", "")
            # 解析 JSON 结果
            try:
                import json
                data = json.loads(result) if isinstance(result, str) else result
                title = data.get("title", "无标题")[:40]
                url_id = data.get("url_id", "")
                pages = data.get("pages", [])
                # line1 显示: [url_id] title 或 title
                if url_id:
                    line1 = f"[{url_id}] {title}"
                else:
                    line1 = title
                if not pages:
                    return {'line1': line1, 'line2': '(空内容)', 'has_line2': True}
                # 每行显示一个 page: page_id + summary（摘要最多30字，不截断）
                lines = []
                for p in pages:
                    pid = p.get("page_id", "????")
                    summary = p.get("summary", "")
                    lines.append(f"[{pid}] {summary}")
                return {'line1': line1, 'line2': '\n'.join(lines), 'has_line2': True}
            except:
                return {'line1': url_arg[:40], 'line2': '', 'has_line2': False}
        
        elif tool_name == "read_page":
            page_id = args.get("page_id", "")
            # 解析 JSON 结果
            try:
                import json
                data = json.loads(result) if isinstance(result, str) else result
                page_num = data.get("page_num", "?")
                total = data.get("total_pages", "?")
                size = data.get("size", 0)
                return {'line1': f"[{page_id}] 第{page_num}/{total}页 ({size}字节)", 'line2': '', 'has_line2': False}
            except:
                return {'line1': f"[{page_id}]", 'line2': '', 'has_line2': False}
        
        else:
            # 默认
            brief = result.replace('\n', ' ')[:40]
            return {'line1': brief, 'line2': '', 'has_line2': False}
    
    async def _call_llm_with_tools(self, messages: List[Dict]) -> Dict[str, Any]:
        """调用语言模型（支持Function Calling + 流式输出）
        
        Returns:
            {
                "role": "assistant",
                "content": str | None,
                "tool_calls": List[Dict] | None,
                "finish_reason": str
            }
        """
        # 用于跟踪流式输出的实际内容与控制换行
        has_content = False
        last_chunk = ''
        accumulated = ''
        reasoning_printed = False
        content_started = False
        indicator = None if self.show_reasoning else ThinkingIndicator(self.ui)

        def on_reasoning(text: str):
            """流式推理回调：只展示，不写入会话上下文。"""
            nonlocal reasoning_printed
            if not text:
                return
            if indicator is not None:
                indicator.start()
                return
            if not reasoning_printed:
                reasoning_printed = True
                self.ui.print_reasoning("\n思考: " + text, end='', flush=True)
            else:
                self.ui.print_reasoning(text, end='', flush=True)

        def on_content(text: str):
            """流式内容回调"""
            nonlocal has_content, last_chunk, accumulated, content_started
            if indicator is not None:
                indicator.stop()
            if reasoning_printed and not content_started:
                print()
            content_started = True
            if not has_content:
                has_content = True
            last_chunk = text
            accumulated += text
            self.ui.print_assistant(text, end='', flush=True)
        
        # 使用统一的 LLM 客户端（传入当前 model，因为可能在运行时选择）
        try:
            try:
                response = await self.llm.chat(
                    messages,
                    model=self.model,
                    tools=TOOLS_SCHEMA,
                    tool_choice="auto",
                    temperature=self.api_temperature,
                    max_tokens=self.api_max_tokens,
                    effort=self._current_effort_value(),
                    stream=True,
                    on_content=on_content,
                    on_reasoning=on_reasoning,
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                task = asyncio.current_task()
                if task is not None and hasattr(task, "uncancel"):
                    while task.cancelling():
                        task.uncancel()
                if indicator is not None:
                    await indicator.aclose()
                if reasoning_printed and not content_started:
                    print()
                if has_content and last_chunk and not last_chunk.endswith('\n'):
                    print()
                self.ui.print_dim("[已停止]")
                return {
                    "role": "assistant",
                    "content": accumulated or None,
                    "tool_calls": [],
                    "finish_reason": "stopped",
                }
        finally:
            if indicator is not None:
                await indicator.aclose()
        
        # 处理换行（只有当最后一行不是换行符时才打印换行）
        if reasoning_printed and not content_started:
            print()
        if has_content and last_chunk and not last_chunk.endswith('\n'):
            print()
        
        # 错误处理
        if response.is_error:
            if "API错误" in (response.content or ""):
                error_template = ToolPrompts.get_error_messages()["api_error"]
                error_msg = error_template.format(status="", error=response.content)
            else:
                error_template = ToolPrompts.get_error_messages()["connection_error"]
                error_msg = error_template.format(error=response.content)
            return {
                "content": error_msg,
                "tool_calls": [],
                "finish_reason": "error"
            }
        
        return {
            "role": "assistant",
            "content": response.content,
            "tool_calls": response.tool_calls,
            "finish_reason": response.finish_reason
        }
    
    def _tool_timeout_for(self, tool_name: str, args: Dict[str, Any]) -> float:
        """为终端轮询工具预留等待预算，避免工具运行时在正常返回前先超时。"""
        timeout = self.tool_timeout
        if tool_name in ("run_command", "write_stdin"):
            yield_ms = args.get("yield_time_ms")
            if isinstance(yield_ms, (int, float)) and not isinstance(yield_ms, bool):
                timeout = max(timeout, min(max(yield_ms, 0), 30_000) / 1000 + 5)
        return timeout

    async def _execute_tool(self, tool_call: Dict) -> Dict[str, Any]:
        """执行工具调用 - 使用 ToolRegistry 统一管理"""
        tool_name = tool_call.get("tool")
        args = tool_call.get("args", {})
        
        try:
            # 从 ToolRegistry 获取工具配置
            tool_config = ToolRegistry.get(tool_name)
            
            if tool_config is None:
                # 工具未注册
                error_msg = ToolPrompts.get_error_messages()["unknown_tool"].format(tool_name=tool_name)
                return {"success": False, "error": error_msg}
            
            # 同步 handler 在线程中运行，协程 handler 在当前循环运行，两者都有超时
            handler = tool_config.handler
            result = await run_tool(
                handler,
                args,
                timeout=self._tool_timeout_for(tool_name, args),
                name=tool_name,
            )
            
            # 统一返回格式
            if isinstance(result, str):
                # 判断是成功还是失败 - 只检查错误前缀，避免误判文件内容
                error_prefixes = ["Error:", "Failed", "错误:", "失败:"]
                is_error = any(result.startswith(prefix) for prefix in error_prefixes)
                
                if is_error:
                    return {"success": False, "error": result}
                else:
                    # 默认视为成功（包括read_file返回的文件内容）
                    return {"success": True, "result": result}
            elif isinstance(result, dict):
                # 如果已经是字典格式
                if result.get("success"):
                    # 优先使用 result 字段，其次 stdout，最后序列化整个字典
                    output = result.get("result") or result.get("stdout")
                    if output:
                        return {"success": True, "result": output}
                    else:
                        # 将整个结果字典序列化为 JSON 字符串（Web 工具等）
                        import json
                        result_copy = {k: v for k, v in result.items() if k != "success"}
                        if result_copy:
                            return {"success": True, "result": json.dumps(result_copy, ensure_ascii=False, indent=2)}
                        else:
                            success_msg = ToolPrompts.get_error_messages()["command_success"]
                            return {"success": True, "result": success_msg}
                else:
                    default_error = ToolPrompts.get_error_messages()["unknown_error"]
                    error = result.get("error") or result.get("stderr", default_error)
                    return {"success": False, "error": error}
            else:
                return result
                
        except Exception as e:
            return {"success": False, "error": f"{type(e).__name__}: {e}"}
    
    def _estimate_tokens(self, messages: List[Dict]) -> int:
        """估算token数量"""
        total_chars = 0
        for msg in messages:
            total_chars += len(msg.get("content", ""))
        return int(total_chars * 0.25)  # 粗略估算
    
    def clear_history(self):
        """清空对话历史（保留system prompt）"""
        self.chunk_manager.clear()
        # 重新添加系统提示词
        self.chunk_manager.add_system_prompt(self.system_prompt)
        status_msg = UIPrompts.get_status_messages()["history_cleared"]
        self.ui.print_dim(status_msg)
    
    def _drop_pending_tool_calls(self, pending_ids: List[str]) -> None:
        """移除尚未完成的工具调用，避免留下没有结果的 tool_calls。"""
        pending = {call_id for call_id in pending_ids if call_id}
        if not pending:
            return
        active_chunks = [
            chunk for _, chunk in self.chunk_manager.get_active_chunks()
        ]
        for chunk in reversed(active_chunks):
            if chunk.chunk_type != ChunkType.ASSISTANT:
                continue
            calls = chunk.metadata.get("tool_calls")
            if not calls:
                continue
            remaining = [tc for tc in calls if tc.get("id") not in pending]
            if remaining:
                chunk.metadata["tool_calls"] = remaining
            else:
                chunk.metadata.pop("tool_calls", None)
            return

    async def retry_turn(self, turn_index: Optional[int] = None) -> bool:
        """重试指定用户轮次（从 0 开始），默认最后一轮。"""
        turns = [
            (index, chunk)
            for index, chunk in self.chunk_manager.get_active_chunks()
            if chunk.chunk_type == ChunkType.USER
            and chunk.content.strip()
            and not chunk.content.startswith("[系统")
        ]
        if not turns:
            self.ui.print_dim("[重试] 还没有可重试的用户消息")
            return False
        if turn_index is None:
            position, chunk = turns[-1]
        else:
            if turn_index < 0 or turn_index >= len(turns):
                self.ui.print_error(f"[重试] 轮次超出范围，可用 0..{len(turns) - 1}")
                return False
            position, chunk = turns[turn_index]
        user_text = chunk.content
        self.chunk_manager.delete_chunks_from(position + 1)
        self._restore_todo_state()
        self._persist_session()
        self.ui.refresh_conversation_history(
            self.chunk_manager.chunks,
            self.model,
        )
        await self.process_input(user_text, add_user=False)
        return True

    async def process_input(self, user_input: str, add_user: bool = True) -> str:
        """处理用户输入 - 完全符合OpenAI Function Calling标准"""
        # 0. 添加用户输入
        if add_user:
            self._maybe_add_time_context(force=True)
            self.chunk_manager.add_user_input(user_input)
            self._persist_session()
        
        # 主循环（无步数限制）
        step_count = 0
        final_response = ""
        turn_finish_reason = "stop"
        no_action_count = 0  # 连续无工具调用计数
        
        while True:
            step_count += 1
            
            # 从chunk_manager获取上下文消息
            if self._maybe_add_time_context() is not None:
                self._persist_session()
            messages = self.chunk_manager.get_context_for_llm()
            
            # 调用支持Function Calling的API
            assistant_message = await self._call_llm_with_tools(messages)
            
            # 提取内容和工具调用
            content = assistant_message.get("content")
            tool_calls = assistant_message.get("tool_calls")
            turn_finish_reason = assistant_message.get("finish_reason", "stop")

            if turn_finish_reason == "error":
                self.ui.print_error(content or "模型请求失败")
                self._persist_session()
                return ""
            
            
            # 添加assistant消息到chunk_manager
            if content or tool_calls:
                self.chunk_manager.add_assistant_response(content, tool_calls=tool_calls)
                self._persist_session()
            if content:
                final_response = content

            if turn_finish_reason == "stopped":
                break
            
            # 注意：响应已在_call_llm_with_tools中流式显示
            
            # 执行工具调用
            if tool_calls:
                for i, tool_call in enumerate(tool_calls):
                    # 提取工具信息
                    tool_call_id = tool_call.get("id")
                    function_name = tool_call["function"]["name"]
                    raw_args = tool_call["function"]["arguments"]
                    
                    # 安全解析工具参数（处理 API 返回的无效 JSON）
                    try:
                        function_args = json.loads(raw_args) if raw_args else {}
                    except json.JSONDecodeError as e:
                        self.ui.print_error(f"工具参数解析失败: {e}")
                        self.ui.print_dim(f"原始参数: {raw_args[:200]}..." if len(raw_args) > 200 else f"原始参数: {raw_args}")
                        # 尝试修复常见的 JSON 问题
                        function_args = self._try_fix_json(raw_args)
                        if function_args is not None:
                            self.ui.print_dim("已自动修复 JSON 格式")
                        else:
                            # 无法修复时仍要补上 tool 结果，保证 tool_calls 协议完整
                            self.ui.print_error(f"跳过工具调用: {function_name}")
                            self.chunk_manager.add_tool_result(
                                f"错误: 工具参数不是合法 JSON: {e}",
                                tool_call_id=tool_call_id,
                                tool_name=function_name,
                            )
                            self._persist_session()
                            continue
                    
                    # 显示工具调用（简洁格式，紧凑排列）
                    args_str = json.dumps(function_args, ensure_ascii=False) if function_args else ""
                    self.ui.show_tool_start(function_name, args_str)
                    
                    # 执行工具
                    try:
                        result = await self._execute_tool({
                            "tool": function_name,
                            "args": function_args
                        })
                    except (KeyboardInterrupt, asyncio.CancelledError):
                        task = asyncio.current_task()
                        if task is not None and hasattr(task, "uncancel"):
                            while task.cancelling():
                                task.uncancel()
                        pending_ids = [tc.get("id") for tc in tool_calls[i:]]
                        self._drop_pending_tool_calls(pending_ids)
                        self._persist_session()
                        self.ui.print_dim("[已停止]")
                        turn_finish_reason = "stopped"
                        break
                    
                    # 获取工具执行结果
                    success = result.get("success", False)
                    
                    # 确保result_text总是被定义
                    if success:
                        result_text = str(result.get("result", ""))
                        # 获取显示信息
                        display = self._get_tool_display(function_name, result_text, function_args)
                        self.ui.show_tool_result(function_name, display, success=True)
                    else:
                        error_msg = result.get('error', '未知错误')
                        result_text = f"错误: {error_msg}"
                        self.ui.show_tool_result(function_name, {'line1': error_msg, 'line2': '', 'has_line2': False}, success=False)
                    
                    # 获取工具配置，检查上下文策略
                    tool_config = ToolRegistry.get(function_name)
                    
                    # 获取 max_call_pairs 配置（用于配对清理）
                    max_call_pairs = tool_config.max_call_pairs if tool_config else 0
                    
                    # 添加工具结果到chunk_manager（OpenAI标准）
                    # 如果设置了 max_call_pairs，会自动清理超出的旧配对
                    self.chunk_manager.add_tool_result(
                        result_text,
                        tool_call_id=tool_call_id,
                        tool_name=function_name,
                        max_call_pairs=max_call_pairs
                    )
                    self._persist_session()
                    
                if turn_finish_reason == "stopped":
                    break
            
            # 检查是否完成
            if not tool_calls:
                # 没有工具调用，立即停止
                # 如果 LLM 完全没响应（无内容、无工具调用），提示用户
                if not content and step_count == 1:
                    self.ui.print_dim("[LLM 无响应，可能是模型问题或上下文过长]")
                break
            else:
                # 有工具调用，重置计数
                no_action_count = 0
        
        self._persist_session()
        return final_response
    
    async def _fetch_available_models(self) -> List[str]:
        """获取API可用的模型列表"""
        try:
            return await self.llm.list_models(self.model or "")
        except Exception as e:
            self.ui.print_dim(f"模型检测失败: {e}")
            return []
    
    async def _enter_edit_mode(self):
        """进入对话编辑模式"""
        # 获取可编辑的语块
        editable_chunks = self.chunk_manager.get_editable_chunks()
        
        if not editable_chunks:
            self.ui.print_dim("没有可编辑的对话内容")
            return
        
        # 显示编辑器界面
        current_index = len(editable_chunks) - 1  # 默认选中最后一条
        
        while True:
            # 重新获取可编辑语块（因为可能被删除了）
            editable_chunks = self.chunk_manager.get_editable_chunks()
            if not editable_chunks:
                self.ui.print_dim("所有对话内容已清空")
                break
            
            # 确保索引有效
            if current_index >= len(editable_chunks):
                current_index = len(editable_chunks) - 1
            if current_index < 0:
                current_index = 0
            
            # 显示编辑器并获取用户操作
            action, real_idx, new_content = self.ui.show_chunk_editor(editable_chunks, current_index)
            
            if action == 'quit':
                break
            
            elif action == 'edit':
                # 编辑语块内容
                success = self.chunk_manager.edit_chunk_content(real_idx, new_content)
                self.ui.show_edit_result('edit', success)
            
            elif action == 'delete':
                # 删除单个语块
                success = self.chunk_manager.delete_chunk(real_idx)
                self.ui.show_edit_result('delete', success)
                # 删除后调整索引
                if success and current_index > 0:
                    current_index -= 1
            
            elif action == 'delete_from':
                # 回滚：删除此条及之后的所有
                deleted_count = self.chunk_manager.delete_chunks_from(real_idx)
                self.ui.show_edit_result('delete_from', deleted_count > 0, f"(删除了 {deleted_count} 条)")
                # 删除后调整索引
                if deleted_count > 0:
                    current_index = max(0, len(self.chunk_manager.get_editable_chunks()) - 1)
        
        # 退出编辑模式，备用屏幕已自动恢复主屏幕
        # 重新渲染对话历史，同步编辑后的内容到主屏幕
        self._persist_session()
        self.ui.refresh_conversation_history(
            self.chunk_manager.chunks,
            self.model,
        )
    
    async def _enter_context_branch_mode(self, instruction: str = None):
        """进入上下文编辑分支模式
        
        Args:
            instruction: 自定义编辑指令（可选）
        """
        if self.context_manager is None:
            self.ui.print_error("上下文管理器未初始化")
            return
        
        self.ui.print_dim("\n" + "="*50)
        self.ui.print_dim("进入上下文编辑分支...")
        self.ui.print_dim("="*50)
        
        # 显示当前状态
        usage_before = self._get_context_usage()
        self.ui.print_dim(
            f"当前Token使用: {usage_before.total}/{usage_before.budget} "
            f"({usage_before.percent:.1f}%)"
        )
        self.ui.print_dim(f"当前Chunk数量: {len(self.chunk_manager.chunks)}")
        
        # 执行优化
        try:
            result = await self.context_manager.manual_optimize(instruction)
            
            if result.get("triggered"):
                self.ui.print_dim("\n[优化结果]")
                self.ui.print_dim(f"  触发原因: {result.get('trigger_reason', 'manual')}")
                self.ui.print_dim(f"  迭代次数: {result.get('iterations', 0)}")
                self.ui.print_dim(f"  操作数量: {result.get('operations', 0)}")
                self.ui.print_dim(f"  已提交: {result.get('committed', False)}")
                self.ui.print_dim(f"  节省Token: {result.get('tokens_saved', 0)}")
                
                # 显示优化后状态
                usage_after = self._get_context_usage()
                self.ui.print_dim(
                    f"\n优化后Token使用: {usage_after.total}/{usage_after.budget} "
                    f"({usage_after.percent:.1f}%)"
                )
            else:
                self.ui.print_dim(f"\n未执行优化: {result.get('reason', result.get('error', '未知'))}")
                
        except Exception as e:
            self.ui.print_error(f"上下文优化失败: {e}")
        
        self._persist_session()
        self.ui.print_dim("="*50 + "\n")
    
    def _show_context_stats(self):
        """显示上下文管理统计信息"""
        if self.context_manager is None:
            self.ui.print_error("上下文管理器未初始化")
            return
        
        stats = self.context_manager.get_stats()
        
        print("\n" + "="*50)
        print("上下文管理统计")
        print("="*50)
        print(f"自动触发次数: {stats['auto_triggers']}")
        print(f"手动触发次数: {stats['manual_triggers']}")
        print(f"累计节省Token: {stats['total_tokens_saved']}")
        
        if stats['branch_history']:
            print(f"\n最近分支历史 (最多5条):")
            for i, record in enumerate(stats['branch_history'][-5:], 1):
                print(f"  {i}. {record['timestamp'][:19]} - {record['trigger']} - {record['operations']}次操作")
        
        # 当前状态
        usage = self._get_context_usage()
        print(f"\n当前Token使用: {usage.total}/{usage.budget} ({usage.percent:.1f}%)")
        print(f"当前Chunk数量: {len(self.chunk_manager.chunks)}")
        print("="*50 + "\n")
    
    async def _select_model(self, use_alternate_screen: bool = False) -> str:
        """选择模型
        
        Args:
            use_alternate_screen: 是否使用备用屏幕（运行时切换模型时为 True）
        """
        if use_alternate_screen:
            self.ui.enter_alternate_screen()
        
        try:
            models = await self._fetch_available_models()
            
            if not models:
                self.ui.show_model_input_prompt()
                while True:
                    model_name = self.ui.get_input("模型名称 (如 glm-4-flash): ")
                    if model_name:
                        return model_name
                    self.ui.print_error("模型名称不能为空")
            
            self.ui.show_model_list(models)
            
            # 让用户选择
            status_msgs = UIPrompts.get_status_messages()
            while True:
                try:
                    choice = self.ui.get_model_choice(status_msgs["model_prompt"])
                    if not choice:
                        return models[0]
                    
                    idx = int(choice) - 1
                    if 0 <= idx < len(models):
                        return models[idx]
                    else:
                        self.ui.print_error(status_msgs["invalid_number"])
                except ValueError:
                    self.ui.print_error(status_msgs["please_enter_number"])
                except KeyboardInterrupt:
                    self.ui.print_dim(status_msgs["using_first_model"])
                    return models[0]
        finally:
            if use_alternate_screen:
                self.ui.leave_alternate_screen()
    
    async def run(self):
        """主运行循环"""
        # 如果没有指定模型，自动选择
        if not self.model:
            self.model = await self._select_model()
        if self.model:
            self.llm.config.model = self.model
            
        # 模型选择完毕，清屏准备进入主界面
        self.ui.clear_screen()
        
        # 初始化上下文分支管理器
        if self.context_manager is None:
            self.context_manager = AutoContextManager(
                chunk_manager=self.chunk_manager,
                system_prompt_getter=lambda: self.system_prompt,
                api_url=self.api_url,
                model=self.model,
                api_key=self.api_key,
                ui_callback=self.ui.print_dim,
                token_threshold=0.7,  # 70% token使用率触发
                turn_threshold=20     # 20轮对话触发
            )
        
        # 启动横幅
        self.ui.print_welcome()
        self.ui.show_status_bar(self.model)

        # 按命令行的 --resume 恢复指定会话或最近的会话
        resume_target = getattr(self, "_startup_resume", None)
        if resume_target:
            if resume_target == "__latest__":
                meta = self.session_store.latest()
                if meta:
                    self._load_session(meta["session_id"])
                else:
                    self.ui.print_dim("[会话] 没有可恢复的会话")
            else:
                resolved = self._resolve_session_id(resume_target)
                if resolved:
                    self._load_session(resolved)
        
        # 生成中的第一下 Ctrl+C 只取消当前轮次；空闲时由处理器直接取消输入
        self._main_task = asyncio.current_task()
        try:
            signal.signal(signal.SIGINT, self._handle_sigint)
        except (ValueError, OSError):
            pass

        # 主循环
        while True:
            try:
                # 获取用户输入
                user_input = self.ui.get_user_input()
                
                if user_input.lower() in ['exit', 'quit', 'bye', '/exit', '/quit', '/bye']:
                    self.ui.print_goodbye()
                    break
                
                # 空输入处理
                if not user_input:
                    # 检查是否有对话历史（通过chunk数量判断）
                    user_chunks = [c for c in self.chunk_manager.chunks if c.chunk_type == ChunkType.USER]
                    if len(user_chunks) == 0:  # 没有用户输入，是第一次空输入
                        # 发送系统唤醒消息，让AI开始自主生活
                        system_wake_msg = "[系统提示]: Paw闹铃启动... 请赶紧醒过来开始今天的生活。[系统提示]hujiyo状态：[离线]"
                        self.ui.print_system(system_wake_msg)
                        user_input = system_wake_msg
                    else:
                        # 有对话历史，添加继续标记
                        user_input = "[系统提示:继续]"
                
                # 特殊命令
                if user_input in ('/clear', '/new'):
                    self._start_new_session(save_current=True)
                    self.ui.refresh_conversation_history(
                        self.chunk_manager.chunks,
                        self.model,
                    )
                    self.ui.print_dim(f"[会话] 已开始新会话 {self.current_session_id}")
                    continue

                if user_input == '/help':
                    self.ui.show_command_help(UIPrompts.get_command_help())
                    continue
                
                if user_input == '/chunks':
                    self.chunk_manager.print_context(show_llm_view=True)
                    continue
                
                if user_input == '/model':
                    # 重新选择模型（使用备用屏幕，退出后恢复对话历史）
                    new_model = await self._select_model(use_alternate_screen=True)
                    self.model = new_model
                    self.llm.config.model = new_model
                    if self.context_manager is not None:
                        self.context_manager.executor_config.model = new_model
                    self.ui.show_model_selected(self.model)
                    self._persist_session()
                    continue
                
                if user_input == '/messages':
                    # 显示完整的消息历史（调试用）
                    messages = self.chunk_manager.get_context_for_llm()
                    self.ui.show_messages_debug(messages)
                    continue
                
                if user_input == '/edit':
                    # 进入对话编辑模式
                    await self._enter_edit_mode()
                    continue
                
                if user_input == '/compact' or user_input.startswith('/compact '):
                    parts = user_input.split(maxsplit=1)
                    instructions = parts[1].strip() if len(parts) > 1 else None
                    self._turn_active = True
                    try:
                        await self._compact_context(instructions)
                    finally:
                        self._turn_active = False
                    self._stop_requested = False
                    continue
                
                context_parts = user_input.split()
                if context_parts and context_parts[0] == '/context':
                    if len(context_parts) == 1:
                        self._show_context_usage()
                    elif context_parts[1:] == ['auto-edit']:
                        await self._enter_context_branch_mode()
                    elif context_parts[1:] == ['stats']:
                        self._show_context_stats()
                    else:
                        self.ui.print_dim(
                            "用法: /context | /context auto-edit | /context stats"
                        )
                    continue

                if user_input.startswith('/mode'):
                    parts = user_input.split(maxsplit=1)
                    if len(parts) == 1:
                        self.ui.print_dim(f"[模式] 当前模式: {self.current_mode}")
                        for item in self.mode_registry.list_modes_with_meta():
                            self.ui.print_dim(f"  {item['name']} — {item['desc']}")
                    else:
                        self._change_mode(parts[1].strip())
                    continue

                if user_input == '/effort' or user_input.startswith('/effort '):
                    self._handle_effort_command(user_input)
                    continue

                if user_input == '/sessions':
                    self._show_sessions()
                    continue

                if user_input.startswith('/resume'):
                    parts = user_input.split(maxsplit=1)
                    if len(parts) == 1:
                        self.ui.print_dim("用法: /resume <会话ID或唯一前缀>（输入 /sessions 查看）")
                        continue
                    resolved = self._resolve_session_id(parts[1].strip())
                    if resolved:
                        self._load_session(resolved)
                    continue

                if user_input.startswith('/delete-session'):
                    parts = user_input.split(maxsplit=1)
                    if len(parts) == 1:
                        self.ui.print_dim("用法: /delete-session <会话ID或唯一前缀>")
                        continue
                    resolved = self._resolve_session_id(parts[1].strip())
                    if not resolved:
                        continue
                    was_current = resolved == self.current_session_id
                    deleted = self.session_store.delete(resolved)
                    if not deleted:
                        self.ui.print_error(f"[会话] 删除失败或不存在: {resolved}")
                        continue
                    self.ui.print_dim(f"[会话] 已删除 {resolved}")
                    if was_current:
                        self._start_new_session(save_current=False)
                        self.ui.refresh_conversation_history(
                            self.chunk_manager.chunks,
                            self.model,
                        )
                    continue

                if user_input.startswith('/rename'):
                    parts = user_input.split(maxsplit=1)
                    if len(parts) == 1:
                        self.ui.print_dim("用法: /rename <新标题>")
                        continue
                    if not self.current_session_id:
                        self.ui.print_dim("[会话] 当前会话尚未保存")
                        continue
                    try:
                        meta = self.session_store.rename(self.current_session_id, parts[1].strip())
                        self.ui.print_dim(f"[会话] 已重命名为: {meta['title']}")
                    except Exception as e:
                        self.ui.print_error(f"[会话] 重命名失败: {e}")
                    continue

                if user_input == '/status':
                    self._show_status()
                    continue

                if user_input == '/retry' or user_input.startswith('/retry '):
                    parts = user_input.split(maxsplit=1)
                    turn_index: Optional[int] = None
                    if len(parts) == 2:
                        try:
                            turn_index = int(parts[1])
                        except ValueError:
                            self.ui.print_error("用法: /retry [轮次序号，从 0 开始]")
                            continue
                    self._turn_active = True
                    try:
                        await self.retry_turn(turn_index)
                    finally:
                        self._turn_active = False
                    self._stop_requested = False
                    continue

                if user_input.startswith('/'):
                    help_msg = UIPrompts.get_command_help()
                    self.ui.show_command_help(help_msg)
                    continue
                
                # 处理正常输入
                self._turn_active = True
                try:
                    await self.process_input(user_input)
                finally:
                    self._turn_active = False
                self._stop_requested = False
                
            except KeyboardInterrupt:
                interrupted_msg = UIPrompts.get_startup_messages()["interrupted"]
                self.ui.print_dim(interrupted_msg)
                continue
            except EOFError:
                self.ui.print_goodbye()
                break
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and hasattr(task, "uncancel"):
                    while task.cancelling():
                        task.uncancel()
                if not self._stop_requested:
                    raise
                self._stop_requested = False
                self._persist_session()
                self.ui.print_dim("[已停止]")
                continue
            except Exception as e:
                self.ui.print_error(f"Error: {e}")

        self._persist_session()
        self.tools.close()


async def main():
    """主入口 - 唯一标准启动方式"""
    # 解析命令行参数
    parser = argparse.ArgumentParser(
        description='Paw - AGI级别的猫娘终端智能体',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
示例:
  paw                      # 使用 PAW_HOME 环境变量指定的默认工作目录
  paw my_project/          # 使用 my_project 作为工作目录
  paw /path/to/workspace   # 使用绝对路径作为工作目录

环境变量:
  PAW_HOME                 # 默认工作目录路径
'''
    )
    parser.add_argument(
        'workspace',
        nargs='?',
        default=None,
        help='工作目录路径 (默认: PAW_HOME 环境变量)'
    )
    parser.add_argument(
        '--minimal', '-m',
        action='store_true',
        help='使用极简模式'
    )
    parser.add_argument(
        '--resume',
        nargs='?',
        const='__latest__',
        default=None,
        metavar='SESSION_ID',
        help='恢复最近的会话，或恢复指定会话ID（也支持唯一前缀）'
    )
    args = parser.parse_args()
    
    # 确定工作目录: 命令行参数 > PAW_HOME 环境变量
    workspace_dir = args.workspace or os.getenv('PAW_HOME')
    if not workspace_dir:
        print("\033[31m错误: 未指定工作目录\033[0m")
        print("\n请通过以下方式之一指定工作目录:")
        print("  1. 命令行参数: paw <workspace_path>")
        print("  2. 设置环境变量: set PAW_HOME=<workspace_path>")
        return
    
    # 检查依赖
    try:
        import colorama
    except ImportError:
        print("请安装 colorama: pip install colorama")
        return
    
    # 创建并运行Paw
    try:
        paw = Paw(workspace_dir=workspace_dir, minimal=args.minimal)
        paw._startup_resume = args.resume
    except ValueError as e:
        print(f"[配置] {e}", file=sys.stderr)
        return 1
    await paw.run()
    return 0


if __name__ == "__main__":
    # 标准启动
    raise SystemExit(asyncio.run(main()))
