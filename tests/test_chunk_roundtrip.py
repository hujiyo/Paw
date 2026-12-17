# -*- coding: utf-8 -*-
import copy
import json
import unittest
from datetime import datetime, timedelta

from chunk_system import Chunk, ChunkManager, ChunkType


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "demo",
            "description": "示例工具",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
            },
        },
    }
]


def build_full_manager() -> ChunkManager:
    """构造包含全部 ChunkType 且每个语块字段都不同的管理器。"""
    manager = ChunkManager(max_tokens=4096, tools_schema=copy.deepcopy(TOOLS_SCHEMA))
    manager.add_system_prompt("你是测试助手。\n系统提示词需要完整保留。")
    manager.add_user_input("第一问\n带换行和 emoji 🙂")
    manager.add_thought("内部思考：先调用工具")
    manager.add_tool_call("tool_call: demo(path='a.txt')")
    manager.add_assistant_response(
        "准备调用工具",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "demo", "arguments": "{\"path\": \"a.txt\"}"},
            }
        ],
    )
    manager.add_tool_result(
        "工具结果：文件内容", tool_call_id="call_1", tool_name="demo"
    )
    manager.add_assistant_response("最终回答")

    base_time = datetime(2026, 1, 2, 3, 4, 5, 123456)
    for index, chunk in enumerate(manager.chunks):
        chunk.timestamp = base_time + timedelta(seconds=index * 7, microseconds=index * 13)
        new_tokens = (index + 1) * 11
        manager.current_tokens += new_tokens - chunk.tokens
        chunk.tokens = new_tokens
        chunk.metadata["index"] = index
        chunk.metadata["nested"] = {
            "values": [index, "文本", None, True, 1.5],
            "flag": index % 2 == 0,
        }
    return manager


class ChunkRoundTripTests(unittest.TestCase):
    def test_to_json_keeps_legacy_list_shape_and_is_detached(self):
        manager = build_full_manager()
        exported = manager.to_json()

        self.assertIsInstance(exported, list)
        self.assertEqual(len(exported), len(manager.chunks))
        for item in exported:
            self.assertEqual(
                set(item), {"content", "type", "timestamp", "tokens", "metadata"}
            )
        # 旧消费方依赖它可以直接 JSON 序列化
        json.dumps(exported, ensure_ascii=False)

        exported[0]["metadata"]["nested"]["values"].append("changed")
        self.assertNotIn(
            "changed", manager.chunks[0].metadata["nested"]["values"]
        )

    def test_roundtrip_all_chunk_types_and_fields(self):
        manager = build_full_manager()
        exported = manager.to_json()
        serialized = json.loads(json.dumps(exported, ensure_ascii=False))
        restored = ChunkManager.from_json(
            serialized,
            max_tokens=manager.max_tokens,
            tools_schema=copy.deepcopy(TOOLS_SCHEMA),
        )

        self.assertEqual(len(restored.chunks), len(manager.chunks))
        self.assertEqual(
            {c.chunk_type for c in restored.chunks},
            set(ChunkType) - {ChunkType.SHELL},
        )
        for original, loaded in zip(manager.chunks, restored.chunks):
            self.assertIsInstance(loaded, Chunk)
            self.assertEqual(loaded.chunk_type, original.chunk_type)
            self.assertEqual(loaded.content, original.content)
            self.assertEqual(loaded.timestamp, original.timestamp)
            self.assertEqual(loaded.timestamp.isoformat(), original.timestamp.isoformat())
            self.assertEqual(loaded.tokens, original.tokens)
            self.assertEqual(loaded.metadata, original.metadata)

        self.assertEqual(
            [c.chunk_type for c in restored.chunks],
            [c.chunk_type for c in manager.chunks],
        )
        self.assertEqual(restored.max_tokens, manager.max_tokens)
        self.assertEqual(restored.tools_schema, manager.tools_schema)
        self.assertEqual(restored.current_tokens, manager.current_tokens)
        self.assertEqual(
            restored.current_tokens, sum(c.tokens for c in restored.chunks)
        )
        self.assertEqual(restored.tools_tokens, manager.tools_tokens)
        self.assertEqual(restored.get_context_for_llm(), manager.get_context_for_llm())
        self.assertEqual(restored.to_json(), exported)

    def test_restored_manager_can_continue_and_edit(self):
        manager = build_full_manager()
        restored = ChunkManager.from_json(
            manager.to_json(),
            max_tokens=manager.max_tokens,
            tools_schema=copy.deepcopy(TOOLS_SCHEMA),
        )

        restored.add_user_input("恢复后的追问")
        restored.add_assistant_response("恢复后的回答")
        self.assertEqual(restored.chunks[-2].chunk_type, ChunkType.USER)
        self.assertEqual(restored.chunks[-2].content, "恢复后的追问")
        self.assertEqual(restored.chunks[-1].chunk_type, ChunkType.ASSISTANT)
        self.assertEqual(restored.chunks[-1].content, "恢复后的回答")
        self.assertEqual(restored.current_tokens, sum(c.tokens for c in restored.chunks))
        messages = restored.get_context_for_llm()
        self.assertEqual(messages[-2], {"role": "user", "content": "恢复后的追问"})
        self.assertEqual(
            messages[-1], {"role": "assistant", "content": "恢复后的回答"}
        )

        editable = restored.get_editable_chunks()
        first_editable_index = editable[0][0]
        self.assertTrue(
            restored.edit_chunk_content(first_editable_index, "编辑后的首条用户消息")
        )
        self.assertEqual(
            restored.chunks[first_editable_index].content, "编辑后的首条用户消息"
        )
        self.assertEqual(restored.current_tokens, sum(c.tokens for c in restored.chunks))
        self.assertEqual(
            restored.get_context_for_llm()[1],
            {"role": "user", "content": "编辑后的首条用户消息"},
        )

        # 删除一条最后的普通 assistant 消息后仍可继续
        last_index = len(restored.chunks) - 1
        self.assertTrue(restored.delete_chunk(last_index))
        self.assertEqual(restored.current_tokens, sum(c.tokens for c in restored.chunks))

    def test_from_json_handles_legacy_missing_tokens_and_empty_list(self):
        timestamp = "2026-01-02T03:04:05.123456"
        restored = ChunkManager.from_json(
            [
                {
                    "type": "user",
                    "content": "旧格式没有 tokens",
                    "timestamp": timestamp,
                    "metadata": {"k": "v"},
                },
                {
                    "type": "assistant",
                    "content": "",
                    "timestamp": timestamp,
                    "tokens": 0,
                    "metadata": {},
                },
            ]
        )
        self.assertEqual(restored.chunks[0].tokens, len("旧格式没有 tokens") // 4)
        self.assertEqual(restored.chunks[1].tokens, 0)
        self.assertEqual(restored.current_tokens, sum(c.tokens for c in restored.chunks))
        self.assertEqual(restored.tools_tokens, 0)
        self.assertEqual(restored.max_tokens, 64000)
        self.assertEqual(restored.chunks[0].metadata, {"k": "v"})
        self.assertEqual(restored.chunks[0].timestamp.isoformat(), timestamp)

        empty = ChunkManager.from_json([])
        self.assertEqual(empty.chunks, [])
        self.assertEqual(empty.current_tokens, 0)
        self.assertEqual(empty.tools_tokens, 0)

    def test_from_json_does_not_alias_input_metadata(self):
        timestamp = "2026-01-02T03:04:05.123456"
        metadata = {"nested": {"values": [1, 2]}}
        restored = ChunkManager.from_json(
            [
                {
                    "type": "tool_result",
                    "content": "结果",
                    "timestamp": timestamp,
                    "tokens": 3,
                    "metadata": metadata,
                }
            ]
        )
        metadata["nested"]["values"].append(3)
        self.assertEqual(restored.chunks[0].metadata, {"nested": {"values": [1, 2]}})

    def test_legacy_shell_snapshot_is_restored_but_never_sent_to_model(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_user_input("你好")
        manager.chunks.append(Chunk("旧终端屏幕\n$ echo hi", ChunkType.SHELL))

        restored = ChunkManager.from_json(manager.to_json(), max_tokens=4096)
        self.assertIn(ChunkType.SHELL, {chunk.chunk_type for chunk in restored.chunks})
        self.assertEqual(
            restored.get_context_for_llm(),
            [{"role": "user", "content": "你好"}],
        )

    def test_from_json_rejects_invalid_data(self):
        ts = "2026-01-02T03:04:05.123456"
        invalid_inputs = [
            ({"chunks": []}, TypeError),
            (["not a dict"], TypeError),
            ([{"content": "x", "timestamp": ts}], ValueError),
            ([{"type": "user", "content": "x"}], ValueError),
            ([{"type": "unknown", "content": "x", "timestamp": ts}], ValueError),
            ([{"type": 1, "content": "x", "timestamp": ts}], TypeError),
            ([{"type": "user", "content": 123, "timestamp": ts}], TypeError),
            ([{"type": "user", "content": "x", "timestamp": "not-a-time"}], ValueError),
            ([{"type": "user", "content": "x", "timestamp": ts, "metadata": []}], TypeError),
            ([{"type": "user", "content": "x", "timestamp": ts, "tokens": "3"}], TypeError),
            ([{"type": "user", "content": "x", "timestamp": ts, "tokens": True}], TypeError),
            ([{"type": "user", "content": "x", "timestamp": ts, "tokens": -1}], ValueError),
        ]
        for data, expected_exception in invalid_inputs:
            with self.subTest(data=data):
                with self.assertRaises(expected_exception):
                    ChunkManager.from_json(data)


if __name__ == "__main__":
    unittest.main()
