# -*- coding: utf-8 -*-
import copy
import json
import unittest
from datetime import datetime, timedelta

from context.chunks import Chunk, ChunkManager, ChunkType
from context.compaction import format_compact_summary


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
    """构造包含主要 ChunkType 且每个语块字段都不同的管理器。"""
    manager = ChunkManager(max_tokens=4096, tools_schema=copy.deepcopy(TOOLS_SCHEMA))
    manager.add_system_prompt("你是测试助手。\n系统提示词需要完整保留。")
    manager.add_user_input("第一问\n带换行和 emoji 🙂")
    manager.add_reminder(
        "time-context\n- 当前时间: 2026-01-02T03:04:05+08:00",
        "time-context",
    )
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
            set(ChunkType) - {ChunkType.SHELL, ChunkType.COMPACT},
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

    def test_legacy_time_context_is_loaded_as_reminder(self):
        legacy = {
            "content": "time-context\n旧读数",
            "type": "time_context",
            "timestamp": "2026-01-02T03:04:05",
            "tokens": 5,
            "metadata": {},
        }
        restored = ChunkManager.from_json([legacy])

        self.assertEqual(len(restored.chunks), 1)
        chunk = restored.chunks[0]
        self.assertEqual(chunk.chunk_type, ChunkType.REMINDER)
        self.assertEqual(chunk.metadata["source"], "time-context")
        self.assertEqual(
            restored.get_context_for_llm(),
            [
                {
                    "role": "user",
                    "content": "<system-reminder>\ntime-context\n旧读数\n</system-reminder>",
                }
            ],
        )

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

    def test_compaction_hides_older_context_but_keeps_history(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("旧问题")
        manager.add_assistant_response("旧回答")
        history_count = len(manager.chunks)

        summary_chunk = manager.add_compact_summary(
            "旧问题已处理，结论是继续。",
            instructions="保留测试决定",
            context_tokens_before=1234,
        )

        self.assertEqual(len(manager.chunks), history_count + 1)
        self.assertEqual(summary_chunk.chunk_type, ChunkType.COMPACT)
        self.assertEqual(summary_chunk.metadata["instructions"], "保留测试决定")
        self.assertEqual(summary_chunk.metadata["context_tokens_before"], 1234)
        self.assertEqual(
            manager.get_context_for_llm(),
            [
                {"role": "system", "content": "系统提示"},
                {
                    "role": "user",
                    "content": format_compact_summary("旧问题已处理，结论是继续。"),
                },
            ],
        )
        self.assertEqual(
            manager.current_tokens,
            sum(c.tokens for _, c in manager.get_active_chunks()),
        )

        manager.add_user_input("新问题")
        manager.add_assistant_response("新回答")
        messages = manager.get_context_for_llm()
        self.assertEqual(messages[-2:], [
            {"role": "user", "content": "新问题"},
            {"role": "assistant", "content": "新回答"},
        ])
        self.assertEqual(
            [chunk.content for _, chunk in manager.get_editable_chunks()],
            ["新问题", "新回答"],
        )

        restored = ChunkManager.from_json(manager.to_json(), max_tokens=4096)
        self.assertEqual(restored.get_context_for_llm(), messages)
        self.assertEqual(restored.current_tokens, manager.current_tokens)
        self.assertEqual(
            sum(c.chunk_type == ChunkType.COMPACT for c in restored.chunks), 1
        )

    def test_compaction_boundary_is_immutable(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("旧问题")
        summary = manager.add_compact_summary("摘要")
        boundary = manager.chunks.index(summary)

        self.assertFalse(manager.delete_chunk(boundary))
        self.assertFalse(manager.edit_chunk_content(boundary, "改写摘要"))
        self.assertEqual(manager.delete_chunks_from(boundary), 0)
        self.assertFalse(manager.delete_chunk(1))
        self.assertFalse(manager.edit_chunk_content(1, "改写旧问题"))
        self.assertEqual(manager.get_context_for_llm()[-1], {
            "role": "user",
            "content": format_compact_summary("摘要"),
        })

    def test_latest_compaction_summary_is_the_only_active_summary(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("第一问")
        manager.add_compact_summary("第一份摘要")
        manager.add_user_input("第二问")
        manager.add_compact_summary("第二份摘要")

        active = [chunk for _, chunk in manager.get_active_chunks()]
        messages = manager.get_context_for_llm()

        self.assertEqual(len(active), 2)
        self.assertEqual(active[1].content, "第二份摘要")
        self.assertEqual(messages[-1]["content"], format_compact_summary("第二份摘要"))
        self.assertNotIn("第一份摘要", "\n".join(
            str(message.get("content", "")) for message in messages
        ))

    def test_delete_active_assistant_removes_matching_tool_result_only(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("问题")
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
        manager.add_tool_result("结果", tool_call_id="call_1", tool_name="demo")
        manager.add_assistant_response("终点")
        manager.add_user_input("下一问")
        manager.add_assistant_response("下个终点")

        assistant_index = next(
            index
            for index, chunk in enumerate(manager.chunks)
            if chunk.chunk_type == ChunkType.ASSISTANT
            and chunk.content == "调用工具"
        )
        self.assertTrue(manager.delete_chunk(assistant_index))

        messages = manager.get_context_for_llm()
        self.assertEqual(
            [message["content"] for message in messages],
            ["系统", "问题", "终点", "下一问", "下个终点"],
        )
        self.assertEqual(manager.current_tokens, sum(
            chunk.tokens for _, chunk in manager.get_active_chunks()
        ))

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

    def test_empty_assistant_completion_marker_is_not_sent_to_model(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("问题")
        manager.add_assistant_response(
            "", metadata={"empty_completion": True}
        )

        self.assertEqual(
            manager.get_context_for_llm(),
            [
                {"role": "system", "content": "系统"},
                {"role": "user", "content": "问题"},
            ],
        )

    def test_responses_provider_items_roundtrip_and_edit_invalidation(self):
        items = [{
            "id": "rs_1",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "推理"}],
            "encrypted_content": "opaque",
        }]
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("问题")
        manager.add_assistant_response(
            "回答", metadata={"provider_items": copy.deepcopy(items)}
        )

        message = manager.get_context_for_llm()[-1]
        self.assertEqual(message["_provider_items"], items)
        self.assertEqual(message["content"], "回答")

        restored = ChunkManager.from_json(json.loads(json.dumps(manager.to_json())))
        self.assertEqual(
            restored.get_context_for_llm()[-1]["_provider_items"], items
        )

        self.assertTrue(restored.edit_chunk_content(2, "改写的回答"))
        self.assertNotIn("_provider_items", restored.get_context_for_llm()[-1])

    def test_responses_continuation_returns_only_messages_after_anchor(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("问题一")
        manager.add_assistant_response(
            "回答一",
            metadata={
                "responses_state": {
                    "response_id": "resp_1",
                    "model": "m",
                }
            },
        )
        manager.add_user_input("问题二")
        manager.add_reminder("提醒内容", "time-context")

        continuation = manager.get_responses_continuation("m")
        self.assertIsNotNone(continuation)
        response_id, messages = continuation
        self.assertEqual(response_id, "resp_1")
        self.assertEqual(messages, [
            {"role": "user", "content": "问题二"},
            {
                "role": "user",
                "content": "<system-reminder>\n提醒内容\n</system-reminder>",
            },
        ])

        restored = ChunkManager.from_json(
            json.loads(json.dumps(manager.to_json(), ensure_ascii=False))
        )
        self.assertEqual(restored.get_responses_continuation("m"), continuation)

    def test_responses_continuation_supports_tool_result_delta(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("查天气")
        manager.add_assistant_response(
            "",
            tool_calls=[{
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": "{}"},
            }],
            metadata={
                "responses_state": {
                    "response_id": "resp_tool",
                    "model": "m",
                }
            },
        )
        manager.add_tool_result("晴", tool_call_id="call_1", tool_name="get_weather")

        continuation = manager.get_responses_continuation("m")
        self.assertEqual(continuation, (
            "resp_tool",
            [
                {
                    "role": "tool",
                    "content": "晴",
                    "tool_call_id": "call_1",
                    "name": "get_weather",
                },
            ],
        ))

    def test_responses_continuation_invalidated_by_edit_and_model_change(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("问题")
        manager.add_assistant_response(
            "回答",
            metadata={
                "responses_state": {
                    "response_id": "resp_1",
                    "model": "m",
                }
            },
        )
        manager.add_user_input("继续")

        self.assertIsNone(manager.get_responses_continuation("other-model"))
        self.assertIsNotNone(manager.get_responses_continuation("m"))
        self.assertTrue(manager.edit_chunk_content(1, "改写的问题"))
        self.assertIsNone(manager.get_responses_continuation("m"))

    def test_responses_continuation_invalidated_by_system_prompt_change(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("旧系统")
        manager.add_user_input("问题")
        manager.add_assistant_response(
            "回答",
            metadata={
                "responses_state": {
                    "response_id": "resp_1",
                    "model": "m",
                }
            },
        )
        manager.add_user_input("继续")

        self.assertIsNotNone(manager.get_responses_continuation("m"))
        manager.update_latest_system_prompt("新系统")
        self.assertIsNone(manager.get_responses_continuation("m"))

    def test_responses_continuation_starts_fresh_after_compaction(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("旧问题")
        manager.add_assistant_response(
            "旧回答",
            metadata={
                "responses_state": {
                    "response_id": "resp_old",
                    "model": "m",
                }
            },
        )
        manager.add_compact_summary("压缩摘要")

        self.assertIsNone(manager.get_responses_continuation("m"))

    def test_responses_continuation_state_removed_with_pruned_tool_call(self):
        manager = ChunkManager(max_tokens=4096)
        manager.add_system_prompt("系统")
        manager.add_user_input("问题")
        assistant = manager.add_assistant_response(
            "回答",
            tool_calls=[{
                "id": "call_1",
                "type": "function",
                "function": {"name": "demo", "arguments": "{}"},
            }],
            metadata={
                "responses_state": {
                    "response_id": "resp_1",
                    "model": "m",
                },
                "provider_items": [{
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "demo",
                    "arguments": "{}",
                }],
            },
        )
        manager._prune_provider_items(assistant, {"call_1"})

        self.assertNotIn("responses_state", assistant.metadata)
        self.assertIsNone(manager.get_responses_continuation("m"))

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
