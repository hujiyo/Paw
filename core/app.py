#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""应用层：把内核、工具、模型与会话装配成可编程的 Paw 运行时。

不处理终端输入与渲染。调用方通过公有方法驱动对话、切换会话与查询状态；
内核事件仍然通过 EventSink 交给渲染器。后续的定时唤醒等入口也可以直接
复用这一层，而不需要经过终端。
"""

import asyncio
import copy
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core import events as ev
from core.agent import AgentKernel, TurnOutcome
from core.catalog import build_registry, register_memory_tools
from core.config import AppConfig, data_dir, load_config, resolve_api_key
from core.context import BudgetReport, ContextBudget
from core.llm import LLMClient
from core.prompts import SystemPromptBuilder
from core.session import Session
from core.storage import SessionStore
from core.tokens import count_json


class PawApp:
    def __init__(self, workspace_dir: str, sink):
        self.sink = sink
        self.config: AppConfig = load_config()
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()

        from tools import BaseTools, WebTools

        self.tools = BaseTools(
            sandbox_dir=str(self.workspace_dir),
            config=self.config.to_dict(),
        )
        self.web_tools = WebTools(config=self.config.web.__dict__)
        self.registry = build_registry(self.tools, self.web_tools)

        self.model: Optional[str] = self.config.api.model
        self.llm = self._build_llm()

        self.prompt_builder = SystemPromptBuilder(self.config, self.tools)
        self.store = SessionStore(data_dir() / "paw.db")
        self.budget = ContextBudget(
            max_tokens=self.config.context.max_tokens,
            keep_recent_turns=self.config.context.keep_recent_turns,
        )
        self.kernel = AgentKernel(
            sink=self.sink,
            llm=self.llm,
            registry=self.registry,
            store=self.store,
            budget=self.budget,
            system_prompt_builder=self.prompt_builder,
            show_reasoning=self.config.context.show_reasoning,
        )

        self.memory_manager = None
        self._pending_memory_save = None
        self._stop_event = asyncio.Event()
        self._tasks: List[asyncio.Task] = []

    def _build_llm(self) -> LLMClient:
        api = self.config.api
        return LLMClient(
            api.url,
            resolve_api_key(api),
            self.model or "default",
            style=api.style,
            temperature=api.temperature,
            max_tokens=api.max_tokens,
            extra_body=api.extra_body,
        )

    # ---------- 事件 ----------

    def emit(self, event: str, data: Dict[str, Any]) -> None:
        self.sink.emit(event, data)

    def _system(self, text: str, kind: str = "dim") -> None:
        self.emit(ev.SYSTEM_MESSAGE, {"text": text, "type": kind})

    # ---------- 启动与关闭 ----------

    async def start(self) -> None:
        self._tasks.append(asyncio.create_task(self.store.run_flusher(self._stop_event)))
        if self.config.memory.enabled:
            self._tasks.append(asyncio.create_task(self._init_memory()))
        self._emit_status()

    async def shutdown(self) -> None:
        self.kernel.set_stop()
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.store.flush()
        self.tools.async_shell.close()

    def set_stop(self) -> None:
        self.kernel.set_stop()

    # ---------- 一轮对话 ----------

    async def send_message(self, text: str) -> Optional[TurnOutcome]:
        if not self.model:
            self._system(
                "[模型] 尚未配置模型。请编辑配置文件，或先用 /model 选择模型。",
                "error",
            )
            return None

        outcome: Optional[TurnOutcome] = None
        try:
            self.kernel.ensure_session(
                workspace_dir=str(self.workspace_dir),
                model=self.model,
                mode=self._mode(),
            )
            await self._recall_before_turn(text)
            outcome = await self.kernel.run_turn(text)
        except Exception as e:
            self.emit(ev.SHOW_ERROR, {"text": f"处理消息失败: {e}"})
        finally:
            self._persist_memory()
            self._emit_status()
        return outcome

    async def _recall_before_turn(self, text: str) -> None:
        """按需唤醒记忆。记忆系统未启用时不做任何事。"""
        if self.memory_manager is None:
            return
        session = self.kernel.session
        try:
            recalled = await self.memory_manager.recall_async(text, n_results=3, min_score=0.4)
            if recalled:
                self.kernel.pending_context = self.memory_manager.get_recalled_prompt()
        except Exception as e:
            self._system(f"[记忆] 检索失败: {e}", "dim")
        if session is not None and not text.startswith("[系统"):
            self._pending_memory_save = (text, session)

    async def retry_turn(self, turn_index: int) -> Optional[TurnOutcome]:
        """重试第 N 个用户轮次：删掉该轮回复，用同样的用户输入重新生成。"""
        session = self.kernel.session
        if session is None:
            self._system("[会话] 当前没有活动会话。", "error")
            return None
        user_indices = [i for i, m in enumerate(session.messages) if m.role == "user"]
        if turn_index < 0 or turn_index >= len(user_indices):
            self._system("[会话] 该轮次不存在。", "error")
            return None

        user_pos = user_indices[turn_index]
        text = session.messages[user_pos].content
        end = len(session.messages)
        for i in range(user_pos + 1, len(session.messages)):
            if session.messages[i].role == "user":
                end = i
                break
        del session.messages[user_pos:end]
        self.store.mark_dirty(session)
        return await self.send_message(text)

    async def continue_turn(self) -> Optional[TurnOutcome]:
        session = self.kernel.session
        if session is None:
            self._system("[会话] 当前没有活动会话。", "error")
            return None
        # 用一条明确的继续指令作为本轮输入，不要手工建消息再传空串
        return await self.send_message("[系统提示: 请继续你之前的回复，不要重复已说过的内容]")

    # ---------- 会话操作 ----------

    def _mode(self) -> str:
        return self.kernel.session.mode if self.kernel.session else "default"

    def current_session(self) -> Optional[Session]:
        return self.kernel.session

    def new_session(self) -> Session:
        session = self.kernel.create_session(
            workspace_dir=str(self.workspace_dir),
            model=self.model,
            mode=self._mode(),
        )
        self._emit_status()
        return session

    def load_session(self, session_id: str) -> Optional[Session]:
        session = self.kernel.load_session(session_id)
        if session is None:
            return None
        if session.workspace_dir:
            self.workspace_dir = Path(session.workspace_dir).expanduser().resolve()
            self.tools.sandbox_dir = self.workspace_dir
        if session.model:
            self.model = session.model
            self.llm.model = session.model
        self._emit_status()
        return session

    def delete_session(self, session_id: str) -> Optional[str]:
        """删除会话；成功返回 None，否则返回给用户看的原因。"""
        current = self.kernel.session
        if current is not None and session_id == current.session_id:
            return "无法删除当前会话"
        if not self.store.delete(session_id):
            return f"会话不存在: {session_id}"
        return None

    def list_sessions(self, limit: int = 50) -> List[dict]:
        return self.store.list_sessions(limit=limit)

    def clear_session(self) -> bool:
        session = self.kernel.session
        if session is None:
            return False
        session.messages.clear()
        self.store.mark_dirty(session)
        self.store.flush()
        self._emit_status()
        return True

    def preview_context(self) -> Tuple[List[Dict[str, Any]], Optional[BudgetReport]]:
        """返回下一次请求会发送的消息与预算报告，不修改当前会话。"""
        session = self.kernel.session
        if session is None:
            return [], None
        system_prompt = self.kernel.build_system_prompt(session)
        tools_tokens = count_json(self.registry.schemas())
        reserve = min(4096, max(512, self.llm.max_tokens))
        budget = ContextBudget(
            max_tokens=self.budget.max_tokens,
            keep_recent_turns=self.budget.keep_recent_turns,
        )
        preview = copy.deepcopy(session)
        messages, report = budget.fit(
            preview,
            system_prompt,
            tools_tokens,
            lambda s: s.to_llm_messages(system_prompt),
            reserve=reserve,
        )
        return messages, report

    # ---------- 模型 / 模式 ----------

    async def fetch_models(self) -> List[str]:
        return await self.llm.list_models(self.model or "")

    def set_model(self, name: str) -> None:
        self.model = name
        self.llm.model = name
        session = self.kernel.session
        if session is not None:
            session.model = name
            self.store.mark_dirty(session)
        self._emit_status()

    def set_mode(self, mode: str) -> Optional[str]:
        """切换模式；成功返回 None，否则返回给用户看的原因。"""
        from prompts import SystemPrompts

        mode = mode.strip().lower()
        if mode not in SystemPrompts.list_modes():
            return f"未知模式 '{mode}'，可用: {', '.join(SystemPrompts.list_modes())}"
        session = self.kernel.session
        if session is None:
            session = self.new_session()
        session.mode = mode
        self.store.mark_dirty(session)
        self._emit_status()
        return None

    # ---------- 记忆 ----------

    async def list_memory(self, keyword: str = "") -> Optional[List[Dict[str, Any]]]:
        """返回记忆条目；未启用时返回 None。"""
        if self.memory_manager is None:
            if self.config.memory.enabled:
                self._system("[记忆] 尚未就绪或初始化失败，请查看启动时的错误信息。", "error")
            else:
                self._system(
                    "[记忆] 未启用。请在配置文件中打开 memory.enabled 并配置 Embedding 服务。",
                    "dim",
                )
            return None
        store = self.memory_manager.conversation_store
        try:
            if keyword:
                conversations = await store.search(query=keyword, n_results=50, min_score=0.2)
            else:
                conversations = await asyncio.to_thread(store.list_all, limit=100)
        except Exception as e:
            self.emit(ev.SHOW_ERROR, {"text": f"读取记忆失败: {e}"})
            return None

        # 统一成展示需要的结构（id + metadata）
        payload = []
        for item in conversations:
            meta = dict(item.get("metadata") or {})
            document = item.get("document") or ""
            # 记忆库只把问答存成 document 文本，这里拆回两段
            for line in document.splitlines():
                if line.startswith("用户: "):
                    meta.setdefault("user_message", line[len("用户: "):])
                elif line.startswith("AI: "):
                    meta.setdefault("assistant_message", line[len("AI: "):])
            meta.setdefault("timestamp", item.get("timestamp", ""))
            meta.setdefault("project", item.get("project", ""))
            payload.append({"id": item.get("id", ""), "metadata": meta})
        return payload

    async def _init_memory(self) -> None:
        try:
            from memory import MemoryManager

            cfg = self.config.memory
            self.memory_manager = await asyncio.to_thread(
                MemoryManager,
                project_path=self.workspace_dir,
                embedding_url=cfg.embedding_url,
                embedding_key=cfg.embedding_key,
                embedding_model=cfg.embedding_model,
                recall=self.config.recall,
            )
            register_memory_tools(self.registry, self.memory_manager)
            self.prompt_builder.memory_manager = self.memory_manager
            self._system("[记忆] 系统已就绪", "dim")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._system(f"[记忆] 初始化失败: {e}", "error")

    def _persist_memory(self) -> None:
        pending = self._pending_memory_save
        self._pending_memory_save = None
        if not pending or self.memory_manager is None:
            return
        user_text, session = pending
        # 只取本轮 user 消息之后的第一条助手回复；倒序找会拿到上一轮的内容
        user_index = None
        for i in range(len(session.messages) - 1, -1, -1):
            message = session.messages[i]
            if message.role == "user" and message.content == user_text:
                user_index = i
                break
        if user_index is None:
            return
        answer = None
        for message in session.messages[user_index + 1:]:
            if message.role == "assistant" and message.content:
                answer = message.content
                break
        if not answer:
            return
        try:
            self.memory_manager.save_conversation(user_text, answer)
        except Exception as e:
            self._system(f"[记忆] 保存失败: {e}", "dim")

    # ---------- 状态 ----------

    def get_status(self) -> Dict[str, Any]:
        session = self.kernel.session
        tokens = sum(m.estimate_tokens() for m in session.messages) if session else 0
        return {
            "workspace": str(self.workspace_dir),
            "model": self.model or "",
            "mode": self._mode(),
            "session_id": session.session_id if session else "",
            "turns": session.count_turns() if session else 0,
            "tokens": tokens,
            "limit": self.budget.effective_max(),
        }

    def _emit_status(self) -> None:
        self.emit(ev.STATUS_UPDATE, self.get_status())


__all__ = ["PawApp"]
