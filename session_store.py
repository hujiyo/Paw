#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""会话持久化存储。

每个会话对应 SQLite 中 sessions 表的一行：元数据保存在列中，完整的语块
列表（ChunkManager.to_json() 的结果）保存在 payload_json 中。默认数据库
为 ~/.paw/sessions/sessions.sqlite3，与记忆库、paw.db 相互独立。

约定：
- 有效用户消息：类型为 user、内容非空，且不以 “[系统” 开头的语块。
  空会话、只有系统提示或系统注入消息的会话不算有内容的会话，
  save() 默认抛出 EmptySessionError，不会自动落库。
- message_count 是 payload 中的语块总数；turn_count 是有效用户消息数。
- 时间戳统一保存为 ISO 8601 字符串（微秒精度）。
- list_sessions() 与 latest() 返回元数据字典；load() 返回带 chunks 的
  Session 对象，缺失时返回 None。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Union

DEFAULT_TITLE = "新对话"
TITLE_MAX_LENGTH = 30
SYSTEM_USER_PREFIX = "[系统"
DEFAULT_MODE = "default"
_UNSET = object()

_META_COLUMNS = (
    "session_id, title, is_manual_title, workspace_dir, model, mode, effort, "
    "created_at, updated_at, message_count, turn_count"
)


class SessionNotFoundError(LookupError):
    """要求的会话不存在。"""


class EmptySessionError(ValueError):
    """会话没有有效用户消息，不能作为正常会话落库。"""


def default_db_path() -> Path:
    """默认会话数据库路径，每次调用时根据当前用户目录计算。"""
    return Path.home() / ".paw" / "sessions" / "sessions.sqlite3"


def _now() -> str:
    return datetime.now().isoformat(timespec="microseconds")


def _normalize_timestamp(value: Union[str, datetime], fallback: str) -> str:
    if value is None:
        return fallback
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"无效的时间戳: {value!r}") from exc
    else:
        raise TypeError("时间戳必须是 ISO 8601 字符串或 datetime")
    return dt.isoformat(timespec="microseconds")


def _normalize_title(title: str) -> str:
    if not isinstance(title, str):
        raise TypeError("会话标题必须是字符串")
    normalized = " ".join(title.split())
    if not normalized:
        raise ValueError("会话标题不能为空")
    return normalized


def _chunks_as_dicts(chunks: Any) -> List[Dict[str, Any]]:
    """把 ChunkManager 或 to_json() 的返回值统一成语块字典列表。"""
    if hasattr(chunks, "to_json") and callable(chunks.to_json):
        chunks = chunks.to_json()
    if not isinstance(chunks, (list, tuple)):
        raise TypeError("chunks 必须是 ChunkManager 或 to_json() 返回的语块列表")
    result: List[Dict[str, Any]] = []
    for index, item in enumerate(chunks):
        if not isinstance(item, dict):
            raise TypeError(f"chunk[{index}] 必须是字典")
        result.append(item)
    return result


def _is_valid_user_message(item: Dict[str, Any]) -> bool:
    if item.get("type") != "user":
        return False
    content = item.get("content")
    if not isinstance(content, str):
        return False
    text = content.strip()
    return bool(text) and not text.startswith(SYSTEM_USER_PREFIX)


def has_valid_user_message(chunks: Any) -> bool:
    """判断语块中是否存在有效用户消息（可以自动落库的会话内容）。"""
    return any(_is_valid_user_message(item) for item in _chunks_as_dicts(chunks))


def make_auto_title(chunks: Any) -> str:
    """从首条有效用户消息生成默认标题；没有有效消息时返回 DEFAULT_TITLE。"""
    for item in _chunks_as_dicts(chunks):
        if _is_valid_user_message(item):
            text = " ".join(item["content"].split())
            if len(text) > TITLE_MAX_LENGTH:
                text = text[:TITLE_MAX_LENGTH] + "..."
            return text
    return DEFAULT_TITLE


def _count_turns(chunks: List[Dict[str, Any]]) -> int:
    return sum(1 for item in chunks if _is_valid_user_message(item))


@dataclass
class Session:
    """从数据库读取的完整会话（元数据 + 语块列表）。"""

    session_id: str
    title: str
    is_manual_title: bool
    workspace_dir: str
    model: Optional[str]
    mode: str
    effort: Optional[str]
    created_at: str
    updated_at: str
    message_count: int
    turn_count: int
    chunks: List[Dict[str, Any]] = field(default_factory=list)

    def meta(self) -> Dict[str, Any]:
        """返回不含 payload 的元数据字典。"""
        return {
            "session_id": self.session_id,
            "title": self.title,
            "is_manual_title": self.is_manual_title,
            "workspace_dir": self.workspace_dir,
            "model": self.model,
            "mode": self.mode,
            "effort": self.effort,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "message_count": self.message_count,
            "turn_count": self.turn_count,
        }


class SessionStore:
    """SQLite 会话仓库。每次操作使用独立连接，写操作在事务内完成。"""

    def __init__(self, path: Optional[Union[str, Path]] = None):
        self.path = Path(path) if path is not None else default_db_path()
        self.db_path = self.path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    # ---------- 连接与事务 ----------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    is_manual_title INTEGER NOT NULL DEFAULT 0,
                    workspace_dir TEXT NOT NULL DEFAULT '',
                    model TEXT,
                    mode TEXT NOT NULL DEFAULT 'default',
                    effort TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                )
                """
            )
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(sessions)")
            }
            if "effort" not in columns:
                conn.execute("ALTER TABLE sessions ADD COLUMN effort TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_updated_at "
                "ON sessions(updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_workspace_updated "
                "ON sessions(workspace_dir, updated_at DESC)"
            )

    @staticmethod
    def _meta_from_row(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "session_id": row["session_id"],
            "title": row["title"],
            "is_manual_title": bool(row["is_manual_title"]),
            "workspace_dir": row["workspace_dir"],
            "model": row["model"],
            "mode": row["mode"],
            "effort": row["effort"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "message_count": row["message_count"],
            "turn_count": row["turn_count"],
        }

    @staticmethod
    def _require_session_id(session_id: Any) -> str:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id 必须是非空字符串")
        return session_id

    @staticmethod
    def _generate_session_id(conn: sqlite3.Connection) -> str:
        while True:
            candidate = uuid.uuid4().hex[:8]
            exists = conn.execute(
                "SELECT 1 FROM sessions WHERE session_id = ?", (candidate,)
            ).fetchone()
            if exists is None:
                return candidate

    # ---------- 读 ----------

    def load(self, session_id: str) -> Optional[Session]:
        """读取完整会话；不存在时返回 None。payload 损坏时抛出 ValueError。"""
        session_id = self._require_session_id(session_id)
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT {_META_COLUMNS}, payload_json FROM sessions "
                "WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        try:
            chunks = json.loads(row["payload_json"])
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"会话 {session_id} 的 payload_json 不是有效 JSON"
            ) from exc
        if not isinstance(chunks, list):
            raise ValueError(f"会话 {session_id} 的 payload_json 必须是语块列表")
        return Session(
            session_id=row["session_id"],
            title=row["title"],
            is_manual_title=bool(row["is_manual_title"]),
            workspace_dir=row["workspace_dir"],
            model=row["model"],
            mode=row["mode"],
            effort=row["effort"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            message_count=row["message_count"],
            turn_count=row["turn_count"],
            chunks=chunks,
        )

    def list_sessions(self, limit: int = 50) -> List[Dict[str, Any]]:
        """列出会话元数据，按 updated_at 倒序（时间相同则后写入的在前）。"""
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError("limit 必须是整数")
        if limit < 0:
            raise ValueError("limit 不能为负数")
        if limit == 0:
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT {_META_COLUMNS} FROM sessions "
                "ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            conn.close()
        return [self._meta_from_row(row) for row in rows]

    def latest(self) -> Optional[Dict[str, Any]]:
        """返回最近更新的会话元数据；空库返回 None。"""
        items = self.list_sessions(limit=1)
        return items[0] if items else None

    def exists(self, session_id: str) -> bool:
        session_id = self._require_session_id(session_id)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        finally:
            conn.close()
        return row is not None

    # ---------- 写 ----------

    def new_session(
        self,
        session_id: Optional[str] = None,
        *,
        title: Optional[str] = None,
        workspace_dir: Optional[Union[str, Path]] = None,
        model: Optional[str] = None,
        mode: str = DEFAULT_MODE,
        effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        """生成新会话的元数据，不写数据库；首次 save() 成功时才创建记录。

        未传 title 时标题为 DEFAULT_TITLE、is_manual_title=False；
        传入 title 时按手动标题标记 is_manual_title=True。
        """
        if session_id is None:
            session_id = uuid.uuid4().hex[:8]
        else:
            session_id = self._require_session_id(session_id)
        if title is None:
            title_value = DEFAULT_TITLE
            is_manual = False
        else:
            title_value = _normalize_title(title)
            is_manual = True
        now = _now()
        return {
            "session_id": session_id,
            "title": title_value,
            "is_manual_title": is_manual,
            "workspace_dir": str(workspace_dir) if workspace_dir is not None else "",
            "model": model,
            "mode": mode,
            "effort": effort,
            "created_at": now,
            "updated_at": now,
            "message_count": 0,
            "turn_count": 0,
        }

    def save(
        self,
        chunks: Any,
        session_id: Optional[str] = None,
        *,
        title: Optional[str] = None,
        is_manual_title: Optional[bool] = None,
        workspace_dir: Optional[Union[str, Path]] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        effort: Any = _UNSET,
        created_at: Optional[Union[str, datetime]] = None,
        updated_at: Optional[Union[str, datetime]] = None,
        allow_empty: bool = False,
        require_existing: bool = False,
    ) -> Dict[str, Any]:
        """保存（新建或更新）会话，返回不含 payload 的元数据字典。

        Args:
            chunks: ChunkManager，或 ChunkManager.to_json() 返回的语块列表。
            session_id: 要更新的会话 ID；为 None 时自动生成新 ID。
            title: 手动标题；省略时保留已有手动标题，否则根据语块自动生成。
            is_manual_title: 显式指定是否手动标题；True 时必须提供 title。
            workspace_dir / model / mode: 更新时传 None 保留原值。
            effort: 思考强度档位名；省略时保留已有值，显式传 None 清除。
            created_at: 仅新建时生效；更新时始终保留原 created_at。
            updated_at: 省略时取当前时间。
            allow_empty: 为 False（默认）时，没有有效用户消息的会话抛
                EmptySessionError，不写入数据库。
            require_existing: 为 True 时，session_id 必须已存在，否则抛
                SessionNotFoundError。

        Returns:
            保存后的会话元数据字典。
        """
        chunk_dicts = _chunks_as_dicts(chunks)
        try:
            payload_json = json.dumps(chunk_dicts, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"会话语块无法序列化为 JSON: {exc}") from exc
        data = json.loads(payload_json)

        if not allow_empty and not any(
            _is_valid_user_message(item) for item in data
        ):
            raise EmptySessionError(
                "会话没有有效用户消息，不能自动落库；"
                "如确需保存空会话请显式传入 allow_empty=True"
            )
        if require_existing and session_id is None:
            raise ValueError("require_existing=True 时必须提供 session_id")
        if session_id is not None:
            session_id = self._require_session_id(session_id)
        if title is not None:
            title = _normalize_title(title)
        if is_manual_title is not None:
            is_manual_title = bool(is_manual_title)
        if workspace_dir is not None:
            workspace_dir = str(workspace_dir)
        if model is not None and not isinstance(model, str):
            raise TypeError("model 必须是字符串或 None")
        if mode is not None and not isinstance(mode, str):
            raise TypeError("mode 必须是字符串或 None")
        if effort is not _UNSET and effort is not None:
            if not isinstance(effort, str) or not effort.strip():
                raise ValueError("effort 必须是非空字符串或 None")
            effort = effort.strip()

        now = _now()
        requested_created = _normalize_timestamp(created_at, now)
        requested_updated = _normalize_timestamp(updated_at, now)
        message_count = len(data)
        turn_count = _count_turns(data)
        auto_title = make_auto_title(data)

        with self._transaction() as conn:
            existing = None
            if session_id is not None:
                existing = conn.execute(
                    "SELECT title, is_manual_title, workspace_dir, model, mode, "
                    "effort, "
                    "created_at FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            if existing is None and require_existing:
                raise SessionNotFoundError(session_id)

            if existing is None:
                if session_id is None:
                    session_id = self._generate_session_id(conn)
                stored_created = requested_created
                stored_updated = requested_updated
                stored_workspace = workspace_dir if workspace_dir is not None else ""
                stored_model = model
                stored_mode = mode if mode is not None else DEFAULT_MODE
                stored_effort = None if effort is _UNSET else effort
                if title is not None:
                    title_value = title
                    manual_value = True if is_manual_title is None else is_manual_title
                else:
                    if is_manual_title:
                        raise ValueError("is_manual_title=True 时必须同时提供 title")
                    title_value = auto_title
                    manual_value = False
                conn.execute(
                    "INSERT INTO sessions (session_id, title, is_manual_title, "
                    "workspace_dir, model, mode, effort, created_at, updated_at, "
                    "message_count, turn_count, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        session_id,
                        title_value,
                        int(manual_value),
                        stored_workspace,
                        stored_model,
                        stored_mode,
                        stored_effort,
                        stored_created,
                        stored_updated,
                        message_count,
                        turn_count,
                        payload_json,
                    ),
                )
            else:
                stored_created = existing["created_at"]
                stored_updated = requested_updated
                stored_workspace = (
                    workspace_dir
                    if workspace_dir is not None
                    else existing["workspace_dir"]
                )
                stored_model = (
                    model if model is not None else existing["model"]
                )
                stored_mode = (
                    mode if mode is not None else existing["mode"]
                )
                stored_effort = (
                    existing["effort"] if effort is _UNSET else effort
                )
                if title is not None:
                    title_value = title
                    manual_value = True if is_manual_title is None else is_manual_title
                elif is_manual_title is True:
                    title_value = existing["title"]
                    manual_value = True
                elif is_manual_title is False:
                    title_value = auto_title
                    manual_value = False
                elif existing["is_manual_title"]:
                    title_value = existing["title"]
                    manual_value = True
                else:
                    title_value = auto_title
                    manual_value = False
                conn.execute(
                    "UPDATE sessions SET title = ?, is_manual_title = ?, "
                    "workspace_dir = ?, model = ?, mode = ?, effort = ?, "
                    "created_at = ?, updated_at = ?, message_count = ?, turn_count = ?, "
                    "payload_json = ? WHERE session_id = ?",
                    (
                        title_value,
                        int(manual_value),
                        stored_workspace,
                        stored_model,
                        stored_mode,
                        stored_effort,
                        stored_created,
                        stored_updated,
                        message_count,
                        turn_count,
                        payload_json,
                        session_id,
                    ),
                )

            row = conn.execute(
                f"SELECT {_META_COLUMNS} FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._meta_from_row(row)

    def rename(self, session_id: str, title: str) -> Dict[str, Any]:
        """把会话标题改为手动标题并返回元数据；会话不存在时抛异常。

        重命名不改动 updated_at，会话在列表中的时间顺序保持不变。
        """
        session_id = self._require_session_id(session_id)
        title = _normalize_title(title)
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE sessions SET title = ?, is_manual_title = 1 "
                "WHERE session_id = ?",
                (title, session_id),
            )
            if cursor.rowcount == 0:
                raise SessionNotFoundError(session_id)
            row = conn.execute(
                f"SELECT {_META_COLUMNS} FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._meta_from_row(row)

    def delete(self, session_id: str) -> bool:
        """删除会话；不存在时返回 False。"""
        session_id = self._require_session_id(session_id)
        with self._transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM sessions WHERE session_id = ?", (session_id,)
            )
            return cursor.rowcount > 0
