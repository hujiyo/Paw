# -*- coding: utf-8 -*-
import copy
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from chunk_system import ChunkManager
from session_store import (
    DEFAULT_TITLE,
    EmptySessionError,
    Session,
    SessionNotFoundError,
    SessionStore,
    has_valid_user_message,
    make_auto_title,
)


def make_manager(
    user_text: str = "你好，帮我看一下这个报错",
    assistant_text: str = "好的，我来看看。",
) -> ChunkManager:
    manager = ChunkManager(
        max_tokens=32000,
        tools_schema=[
            {
                "type": "function",
                "function": {
                    "name": "demo",
                    "description": "测试工具",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
    )
    manager.add_system_prompt("这是系统提示词，不应成为会话标题")
    manager.add_user_input(user_text)
    manager.add_assistant_response(assistant_text)
    return manager


class SessionStoreTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "data" / "sessions.sqlite3"
        self.store = SessionStore(self.db_path)

    def reopen(self) -> SessionStore:
        return SessionStore(self.db_path)

    # ---------- 空库 / 结构 ----------

    def test_empty_store(self):
        self.assertTrue(self.db_path.is_file())
        self.assertEqual(self.store.path, self.db_path)
        self.assertEqual(self.store.list_sessions(), [])
        self.assertIsNone(self.store.latest())
        self.assertIsNone(self.store.load("missing"))
        self.assertFalse(self.store.exists("missing"))
        self.assertFalse(self.store.delete("missing"))
        with self.assertRaises(SessionNotFoundError):
            self.store.rename("missing", "新标题")
        self.assertEqual(self.store.list_sessions(), [])

    def test_schema_columns_and_indexes(self):
        conn = sqlite3.connect(self.db_path)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(sessions)")}
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            conn.close()
        self.assertEqual(
            columns,
            {
                "session_id",
                "title",
                "is_manual_title",
                "workspace_dir",
                "model",
                "mode",
                "effort",
                "created_at",
                "updated_at",
                "message_count",
                "turn_count",
                "payload_json",
            },
        )
        self.assertEqual(tables, {"sessions"})
        self.assertIn("idx_sessions_updated_at", indexes)
        self.assertIn("idx_sessions_workspace_updated", indexes)

    def test_existing_database_without_effort_column_is_migrated(self):
        old_db = self.tmp_path / "old.sqlite3"
        conn = sqlite3.connect(old_db)
        try:
            conn.execute(
                """
                CREATE TABLE sessions (
                    session_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    is_manual_title INTEGER NOT NULL DEFAULT 0,
                    workspace_dir TEXT NOT NULL DEFAULT '',
                    model TEXT,
                    mode TEXT NOT NULL DEFAULT 'default',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                )
                """
            )
            manager = make_manager()
            conn.execute(
                "INSERT INTO sessions (session_id, title, is_manual_title, "
                "workspace_dir, model, mode, created_at, updated_at, "
                "message_count, turn_count, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "old00001",
                    "旧会话",
                    0,
                    "",
                    "old-model",
                    "default",
                    "2026-01-01T10:00:00.000000",
                    "2026-01-01T10:00:00.000000",
                    len(manager.chunks),
                    1,
                    json.dumps(manager.to_json(), ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        store = SessionStore(old_db)
        conn = sqlite3.connect(old_db)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        finally:
            conn.close()
        self.assertIn("effort", columns)
        loaded = store.load("old00001")
        self.assertIsNotNone(loaded)
        self.assertIsNone(loaded.effort)
        self.assertIsNone(loaded.meta()["effort"])

        saved = store.save(make_manager(), "old00001", effort="low")
        self.assertEqual(saved["effort"], "low")
        self.assertEqual(store.load("old00001").effort, "low")

    def test_default_path_is_isolated_from_paw_database(self):
        fake_home = self.tmp_path / "home"
        fake_home.mkdir()
        with mock.patch.dict(
            os.environ,
            {"HOME": str(fake_home), "USERPROFILE": str(fake_home)},
        ):
            default_store = SessionStore()
            expected_path = fake_home / ".paw" / "sessions" / "sessions.sqlite3"
            self.assertEqual(default_store.path, expected_path)
            meta = default_store.save(make_manager(), model="m")
            self.assertEqual(len(default_store.list_sessions()), 1)
            self.assertEqual(meta["model"], "m")

            self.assertTrue(expected_path.is_file())
            self.assertFalse((fake_home / ".paw" / "paw.db").exists())
            created_files = sorted(
                path.relative_to(fake_home).as_posix()
                for path in fake_home.rglob("*")
                if path.is_file()
            )
            self.assertEqual(created_files, [".paw/sessions/sessions.sqlite3"])

    # ---------- 新建 / 空会话 ----------

    def test_new_session_returns_metadata_without_persisting(self):
        workspace = str(self.tmp_path / "work")
        meta = self.store.new_session(
            workspace_dir=workspace, model="model-a", mode="agent"
        )
        self.assertEqual(len(meta["session_id"]), 8)
        self.assertEqual(meta["title"], DEFAULT_TITLE)
        self.assertFalse(meta["is_manual_title"])
        self.assertEqual(meta["workspace_dir"], workspace)
        self.assertEqual(meta["model"], "model-a")
        self.assertEqual(meta["mode"], "agent")
        self.assertEqual(meta["message_count"], 0)
        self.assertEqual(meta["turn_count"], 0)
        self.assertNotIn("chunks", meta)
        self.assertNotIn("payload_json", meta)
        # 仅生成元数据，不落库
        self.assertEqual(self.store.list_sessions(), [])
        self.assertFalse(self.store.exists(meta["session_id"]))

        manual = self.store.new_session(title="  手动   标题  ")
        self.assertEqual(manual["title"], "手动 标题")
        self.assertTrue(manual["is_manual_title"])
        self.assertEqual(self.store.list_sessions(), [])

    def test_new_session_metadata_includes_effort(self):
        self.assertIsNone(self.store.new_session()["effort"])
        self.assertEqual(self.store.new_session(effort="high")["effort"], "high")

    def test_save_refuses_sessions_without_valid_user_message(self):
        empty = ChunkManager()
        system_only = ChunkManager()
        system_only.add_system_prompt("系统提示词不能当标题")
        thought_only = ChunkManager()
        thought_only.add_thought("内部思考不能当标题")
        wake_only = ChunkManager()
        wake_only.add_user_input("[系统提示]: Paw闹铃启动...")
        wake_only.add_assistant_response("早上好")

        for manager in (empty, system_only, thought_only, wake_only):
            with self.subTest(manager=manager):
                with self.assertRaises(EmptySessionError):
                    self.store.save(manager)
        self.assertEqual(self.store.list_sessions(), [])

        self.assertFalse(has_valid_user_message(empty))
        self.assertFalse(has_valid_user_message(system_only))
        self.assertEqual(make_auto_title(system_only), DEFAULT_TITLE)
        self.assertEqual(make_auto_title(wake_only), DEFAULT_TITLE)
        self.assertTrue(has_valid_user_message(make_manager()))

        # 显式 allow_empty=True 才写入；标题仍不能取自系统消息
        meta = self.store.save(system_only, allow_empty=True)
        self.assertEqual(meta["title"], DEFAULT_TITLE)
        self.assertFalse(meta["is_manual_title"])
        self.assertEqual(meta["message_count"], 1)
        self.assertEqual(meta["turn_count"], 0)
        self.assertEqual(len(self.store.list_sessions()), 1)

    # ---------- 标题 ----------

    def test_title_uses_first_valid_user_message_and_skips_system_messages(self):
        manager = ChunkManager()
        manager.add_system_prompt("系统提示词不应成为标题")
        manager.add_user_input("[系统提示]: 自动唤醒")
        manager.add_assistant_response("被唤醒后的回复")
        manager.add_user_input("  第一行真实问题\n\n   第二行   带空格  ")
        manager.add_user_input("第二条用户消息也不应成为标题")
        manager.add_assistant_response("回答")

        meta = self.store.save(manager)
        self.assertEqual(meta["title"], "第一行真实问题 第二行 带空格")
        self.assertFalse(meta["is_manual_title"])
        self.assertEqual(meta["message_count"], len(manager.chunks))
        self.assertEqual(meta["turn_count"], 2)

        loaded = self.store.load(meta["session_id"])
        self.assertEqual(loaded.title, "第一行真实问题 第二行 带空格")
        self.assertEqual(loaded.chunks, manager.to_json())

    def test_long_first_user_message_is_truncated(self):
        long_text = "一二三四五六七八九十" * 4  # 40 个字符
        manager = ChunkManager()
        manager.add_user_input("\n  " + long_text + "  \n更多")
        meta = self.store.save(manager)
        self.assertEqual(meta["title"], long_text[:30] + "...")
        self.assertEqual(len(meta["title"]), 33)

    # ---------- 保存 / 列出 / 读取 / 重命名 / 删除 ----------

    def test_save_list_load_rename_delete(self):
        manager = make_manager()
        workspace = str(self.tmp_path / "workspace")
        meta = self.store.save(
            manager,
            title=None,
            workspace_dir=workspace,
            model="model-a",
            mode="agent",
            created_at="2026-01-01T09:00:00",
            updated_at="2026-01-01T10:00:00",
        )
        session_id = meta["session_id"]
        self.assertEqual(len(session_id), 8)
        self.assertEqual(meta["title"], "你好，帮我看一下这个报错")
        self.assertFalse(meta["is_manual_title"])
        self.assertEqual(meta["workspace_dir"], workspace)
        self.assertEqual(meta["model"], "model-a")
        self.assertEqual(meta["mode"], "agent")
        self.assertEqual(meta["created_at"], "2026-01-01T09:00:00.000000")
        self.assertEqual(meta["updated_at"], "2026-01-01T10:00:00.000000")
        self.assertEqual(meta["message_count"], len(manager.chunks))
        self.assertEqual(meta["turn_count"], 1)
        self.assertNotIn("payload_json", meta)

        reopened = self.reopen()
        self.assertEqual(reopened.list_sessions(), [meta])
        self.assertEqual(reopened.latest(), meta)
        record = reopened.load(session_id)
        self.assertIsInstance(record, Session)
        self.assertEqual(record.chunks, manager.to_json())
        self.assertEqual(record.meta(), meta)
        self.assertEqual(make_auto_title(record.chunks), meta["title"])

        renamed = reopened.rename(session_id, "  重命名   后的标题 ")
        self.assertEqual(renamed["title"], "重命名 后的标题")
        self.assertTrue(renamed["is_manual_title"])
        self.assertEqual(renamed["updated_at"], meta["updated_at"])
        self.assertEqual(renamed["created_at"], meta["created_at"])
        self.assertEqual(self.reopen().load(session_id).title, "重命名 后的标题")

        with self.assertRaises(ValueError):
            reopened.rename(session_id, "   ")
        self.assertEqual(reopened.load(session_id).title, "重命名 后的标题")

        self.assertTrue(reopened.delete(session_id))
        self.assertIsNone(reopened.load(session_id))
        self.assertIsNone(reopened.latest())
        self.assertEqual(reopened.list_sessions(), [])
        self.assertFalse(reopened.delete(session_id))
        with self.assertRaises(SessionNotFoundError):
            reopened.rename(session_id, "不存在的会话")

    def test_save_accepts_raw_to_json_result(self):
        manager = make_manager()
        raw = manager.to_json()
        meta = self.store.save(raw)
        self.assertEqual(meta["title"], "你好，帮我看一下这个报错")
        self.assertEqual(self.store.load(meta["session_id"]).chunks, raw)

        # 保存后修改调用方的导出结果不应影响数据库内容
        raw[1]["content"] = "修改后的内容"
        self.assertEqual(
            self.store.load(meta["session_id"]).chunks[1]["content"],
            "你好，帮我看一下这个报错",
        )

    def test_explicit_title_on_new_session_is_manual(self):
        meta = self.store.save(make_manager(), title="  手动标题  ")
        self.assertEqual(meta["title"], "手动标题")
        self.assertTrue(meta["is_manual_title"])
        self.assertEqual(self.store.load(meta["session_id"]).title, "手动标题")

        with self.assertRaises(ValueError):
            self.store.save(make_manager(), title="   ")
        with self.assertRaises(ValueError):
            self.store.save(make_manager(), is_manual_title=True)
        self.assertEqual(len(self.store.list_sessions()), 1)

    # ---------- 更新 ----------

    def test_update_existing_session_preserves_created_at_and_manual_title(self):
        manager = make_manager()
        meta = self.store.save(
            manager,
            workspace_dir=str(self.tmp_path / "w"),
            model="m1",
            mode="agent",
            created_at="2026-01-01T09:00:00",
            updated_at="2026-01-01T10:00:00",
        )
        session_id = meta["session_id"]
        self.store.rename(session_id, "手动标题")

        manager.add_user_input("第二轮问题")
        manager.add_assistant_response("第二轮回答")
        updated = self.store.save(
            manager,
            session_id,
            model="m2",
            created_at="2030-01-01T00:00:00",
            updated_at="2026-01-01T11:00:00",
        )
        self.assertEqual(updated["session_id"], session_id)
        self.assertEqual(updated["created_at"], meta["created_at"])
        self.assertEqual(updated["updated_at"], "2026-01-01T11:00:00.000000")
        self.assertEqual(updated["title"], "手动标题")
        self.assertTrue(updated["is_manual_title"])
        self.assertEqual(updated["model"], "m2")
        self.assertEqual(updated["mode"], "agent")
        self.assertEqual(updated["workspace_dir"], meta["workspace_dir"])
        self.assertEqual(updated["message_count"], len(manager.chunks))
        self.assertEqual(updated["turn_count"], 2)
        self.assertEqual(len(self.store.list_sessions()), 1)

        loaded = self.store.load(session_id)
        self.assertEqual(loaded.chunks, manager.to_json())
        self.assertEqual(loaded.meta(), updated)

        # 显式传入新标题会替换手动标题
        titled = self.store.save(
            manager, session_id, title="新的手动标题", updated_at="2026-01-01T12:00:00"
        )
        self.assertEqual(titled["title"], "新的手动标题")
        self.assertTrue(titled["is_manual_title"])

        # 显式关闭手动标题后恢复自动标题
        automatic = self.store.save(
            manager, session_id, is_manual_title=False, updated_at="2026-01-01T13:00:00"
        )
        self.assertEqual(automatic["title"], "你好，帮我看一下这个报错")
        self.assertFalse(automatic["is_manual_title"])

        # 编辑首条用户消息后，自动标题跟随更新
        editable = manager.get_editable_chunks()
        self.assertTrue(manager.edit_chunk_content(editable[0][0], "编辑后的首条问题"))
        edited = self.store.save(manager, session_id, updated_at="2026-01-01T14:00:00")
        self.assertEqual(edited["title"], "编辑后的首条问题")
        self.assertFalse(edited["is_manual_title"])

    def test_effort_is_preserved_when_omitted_and_cleared_explicitly(self):
        meta = self.store.save(make_manager(), model="m", effort="high")
        session_id = meta["session_id"]
        self.assertEqual(meta["effort"], "high")
        self.assertEqual(self.store.load(session_id).effort, "high")

        manager = make_manager("第二轮问题", "第二轮回答")
        updated = self.store.save(manager, session_id, model="m2")
        self.assertEqual(updated["effort"], "high")
        self.assertEqual(self.store.load(session_id).meta(), updated)

        cleared = self.store.save(manager, session_id, effort=None)
        self.assertIsNone(cleared["effort"])
        self.assertIsNone(self.store.load(session_id).effort)

        with self.assertRaises(ValueError):
            self.store.save(manager, session_id, effort="   ")
        self.assertIsNone(self.store.load(session_id).effort)

    def test_save_require_existing_does_not_create_unknown_session(self):
        with self.assertRaises(SessionNotFoundError):
            self.store.save(make_manager(), "unknown-id", require_existing=True)
        self.assertEqual(self.store.list_sessions(), [])
        self.assertIsNone(self.store.load("unknown-id"))

    def test_failed_serialization_or_write_does_not_corrupt_existing_session(self):
        manager = make_manager()
        meta = self.store.save(
            manager,
            title="原手动标题",
            updated_at="2026-01-01T10:00:00",
        )
        session_id = meta["session_id"]
        original = self.store.load(session_id)

        # 序列化失败发生在事务之前
        bad_chunks = manager.to_json()
        bad_chunks[0]["metadata"] = {"bad": object()}
        with self.assertRaises(ValueError):
            self.store.save(bad_chunks, session_id, title="不应写入的标题")
        after_bad_input = self.store.load(session_id)
        self.assertEqual(after_bad_input.meta(), original.meta())
        self.assertEqual(after_bad_input.chunks, original.chunks)

        # 数据库写入在事务中失败时应回滚
        real_connect = self.store._connect

        class FailingUpdateConnection:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql.lstrip().upper().startswith("UPDATE SESSIONS"):
                    raise sqlite3.OperationalError("模拟写入失败")
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        self.store._connect = lambda: FailingUpdateConnection(real_connect())
        manager.add_user_input("这次更新不应保存")
        manager.add_assistant_response("不应保存的回答")
        with self.assertRaises(sqlite3.OperationalError):
            self.store.save(
                manager, session_id, title="新标题", updated_at="2026-01-01T11:00:00"
            )
        self.store._connect = real_connect

        after_failure = self.reopen().load(session_id)
        self.assertEqual(after_failure.meta(), original.meta())
        self.assertEqual(after_failure.chunks, original.chunks)
        self.assertTrue(after_failure.is_manual_title)
        self.assertEqual(after_failure.title, "原手动标题")
        self.assertEqual(after_failure.updated_at, "2026-01-01T10:00:00.000000")

    # ---------- 排序 ----------

    def test_list_orders_by_updated_at_desc_and_latest(self):
        def manager_for(text: str) -> ChunkManager:
            manager = ChunkManager()
            manager.add_user_input(text)
            manager.add_assistant_response("回答")
            return manager

        self.store.save(
            manager_for("会话A"),
            workspace_dir="w",
            created_at="2026-01-01T08:00:00",
            updated_at="2026-01-01T10:00:00",
        )
        session_b = self.store.save(
            manager_for("会话B"),
            workspace_dir="w",
            created_at="2026-01-01T09:00:00",
            updated_at="2026-01-01T12:00:00",
        )
        session_c = self.store.save(
            manager_for("会话C"),
            workspace_dir="w",
            created_at="2026-01-01T07:00:00",
            updated_at="2026-01-01T11:00:00",
        )

        # 按 updated_at 倒序，而不是插入顺序或 created_at
        self.assertEqual(
            [item["title"] for item in self.store.list_sessions()],
            ["会话B", "会话C", "会话A"],
        )
        self.assertEqual(self.store.latest()["session_id"], session_b["session_id"])
        self.assertEqual(
            [item["session_id"] for item in self.store.list_sessions(limit=2)],
            [session_b["session_id"], session_c["session_id"]],
        )
        self.assertEqual(self.store.list_sessions(limit=0), [])
        with self.assertRaises(ValueError):
            self.store.list_sessions(limit=-1)

        session_a_id = next(
            item["session_id"]
            for item in self.store.list_sessions()
            if item["title"] == "会话A"
        )
        self.store.save(
            manager_for("会话A"),
            session_a_id,
            updated_at="2026-01-01T13:00:00",
        )
        self.assertEqual(
            [item["title"] for item in self.store.list_sessions()],
            ["会话A", "会话B", "会话C"],
        )
        self.assertEqual(self.store.latest()["title"], "会话A")
        self.assertEqual(
            self.store.load(session_a_id).created_at, "2026-01-01T08:00:00.000000"
        )

    def test_equal_updated_at_puts_later_insert_first(self):
        self.store.save(make_manager("先写入"), updated_at="2026-01-01T10:00:00")
        self.store.save(make_manager("后写入"), updated_at="2026-01-01T10:00:00")
        self.assertEqual(
            [item["title"] for item in self.store.list_sessions()],
            ["后写入", "先写入"],
        )

    # ---------- 与 ChunkManager 的端到端往返 ----------

    def test_chunk_manager_roundtrip_through_store_and_continue(self):
        manager = ChunkManager(
            max_tokens=20000,
            tools_schema=copy.deepcopy(make_manager().tools_schema),
        )
        manager.add_system_prompt("系统提示词")
        manager.add_user_input("第一条问题")
        manager.add_thought("思考")
        manager.add_tool_call("工具调用")
        manager.add_assistant_response(
            "调用工具",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "demo", "arguments": "{}"},
                }
            ],
        )
        manager.add_tool_result("工具结果", tool_call_id="call_1", tool_name="demo")
        manager.add_assistant_response("最终回答")

        meta = self.store.save(
            manager,
            model="m",
            created_at="2026-01-01T09:00:00",
            updated_at="2026-01-01T10:00:00",
        )
        record = self.store.load(meta["session_id"])
        restored = ChunkManager.from_json(
            record.chunks,
            max_tokens=manager.max_tokens,
            tools_schema=copy.deepcopy(manager.tools_schema),
        )
        self.assertEqual(
            [c.chunk_type for c in restored.chunks],
            [c.chunk_type for c in manager.chunks],
        )
        self.assertEqual(restored.chunks, manager.chunks)
        self.assertEqual(restored.get_context_for_llm(), manager.get_context_for_llm())
        self.assertEqual(restored.current_tokens, manager.current_tokens)
        self.assertEqual(restored.tools_tokens, manager.tools_tokens)
        self.assertEqual(restored.to_json(), manager.to_json())

        restored.add_user_input("恢复后的新问题")
        restored.add_assistant_response("恢复后的回答")
        updated = self.store.save(
            restored, meta["session_id"], updated_at="2026-01-01T11:00:00"
        )
        self.assertEqual(updated["title"], meta["title"])
        self.assertEqual(updated["created_at"], meta["created_at"])
        self.assertEqual(updated["turn_count"], 2)
        self.assertEqual(updated["message_count"], len(restored.chunks))
        self.assertEqual(
            self.store.load(meta["session_id"]).chunks, restored.to_json()
        )


if __name__ == "__main__":
    unittest.main()
