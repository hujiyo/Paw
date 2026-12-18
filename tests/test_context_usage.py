import unittest

from context.chunks import Chunk, ChunkManager, ChunkType
from context.compaction import format_compact_summary
from context.usage import build_context_usage
from core.tokens import DEFAULT_COUNTER, count_json, count_text


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "demo",
            "description": "示例工具",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


class ContextUsageTests(unittest.TestCase):
    def setUp(self):
        self._counter_state = (DEFAULT_COUNTER.scale, DEFAULT_COUNTER.samples)
        DEFAULT_COUNTER.scale = 1.0
        DEFAULT_COUNTER.samples = 0

    def tearDown(self):
        DEFAULT_COUNTER.scale, DEFAULT_COUNTER.samples = self._counter_state

    def tokens(self, usage):
        return {category.key: category.tokens for category in usage.categories}

    def test_breakdown_counts_only_content_sent_to_model(self):
        skills_banner = "# Available Skills\n- demo: 示例技能"
        system_head = "这是系统提示词。"
        tool_calls = [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "demo", "arguments": "{}"},
            }
        ]
        manager = ChunkManager(max_tokens=10000, tools_schema=TOOLS_SCHEMA)
        manager.add_system_prompt(system_head + "\n\n" + skills_banner)
        manager.add_user_input("用户消息")
        manager.add_assistant_response("助手内容", tool_calls=tool_calls)
        manager.add_tool_result("工具结果", tool_call_id="call_1", tool_name="demo")
        manager.add_thought("不发送给模型的思考")
        manager.add_tool_call("不发送给模型的旧式工具记录")
        # 旧会话遗留的终端屏幕不再发送给模型，也不计入占用。
        manager.chunks.append(Chunk("旧终端输出", ChunkType.SHELL))

        usage = build_context_usage(
            manager, "demo-model", skills_prompt=skills_banner
        )
        tokens = self.tokens(usage)
        system_text = system_head + "\n\n" + skills_banner

        self.assertEqual(usage.model, "demo-model")
        self.assertEqual(usage.budget, 10000)
        self.assertEqual(
            tokens["system"],
            count_text(system_text) - count_text(skills_banner),
        )
        self.assertEqual(tokens["skills"], count_text(skills_banner))
        self.assertEqual(tokens["tools"], count_json(TOOLS_SCHEMA))
        self.assertEqual(
            tokens["conversation"],
            count_text("用户消息")
            + count_text("助手内容")
            + count_json(tool_calls),
        )
        self.assertEqual(tokens["tool_results"], count_text("工具结果"))
        self.assertNotIn("terminal", tokens)
        self.assertEqual(usage.total, sum(tokens.values()))
        self.assertEqual(usage.free, 10000 - usage.total)
        self.assertAlmostEqual(usage.percent, usage.total / 10000 * 100)
        self.assertEqual(usage.calibration_samples, 0)

    def test_skills_are_only_separated_when_present_in_the_system_prompt(self):
        manager = ChunkManager(max_tokens=5000)
        manager.add_system_prompt("基础系统提示词")
        usage = build_context_usage(manager, "", skills_prompt="会话中不存在的清单")
        tokens = self.tokens(usage)

        self.assertEqual(usage.model, "未记录模型")
        self.assertEqual(tokens["skills"], 0)
        self.assertEqual(tokens["system"], count_text("基础系统提示词"))

    def test_calibration_and_budget_overflow_are_reported(self):
        manager = ChunkManager(max_tokens=1)
        manager.add_user_input("上下文已经超过预算")
        usage = build_context_usage(manager, "demo-model")
        self.assertGreater(usage.total, usage.budget)
        self.assertEqual(usage.free, 0)
        self.assertGreater(usage.percent, 100)

        before = self.tokens(usage)["conversation"]
        DEFAULT_COUNTER.calibrate(100, 300)
        calibrated = build_context_usage(manager, "demo-model")

        self.assertEqual(calibrated.calibration_samples, 1)
        self.assertAlmostEqual(calibrated.calibration_scale, 3.0)
        self.assertEqual(
            self.tokens(calibrated)["conversation"],
            DEFAULT_COUNTER.count("上下文已经超过预算"),
        )
        self.assertNotEqual(before, self.tokens(calibrated)["conversation"])

    def test_responses_provider_items_are_counted_as_conversation(self):
        items = [{
            "id": "rs_1",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "推理摘要"}],
            "encrypted_content": "opaque-reasoning",
        }]
        manager = ChunkManager(max_tokens=10000, tools_schema=TOOLS_SCHEMA)
        manager.add_system_prompt("系统")
        manager.add_user_input("问题")
        manager.add_assistant_response(
            "回答", metadata={"provider_items": items}
        )

        usage = build_context_usage(manager, "demo-model")
        tokens = self.tokens(usage)
        self.assertEqual(
            tokens["conversation"], count_text("问题") + count_json(items)
        )

    def test_compaction_summary_replaces_archived_messages(self):
        summary = "这段摘要替代之前的对话。"
        manager = ChunkManager(max_tokens=10000, tools_schema=TOOLS_SCHEMA)
        manager.add_system_prompt("系统提示")
        manager.add_user_input("很长的旧问题")
        manager.add_assistant_response("很长的旧回答")
        manager.add_tool_result("旧工具结果", tool_call_id="call_1", tool_name="demo")
        manager.add_compact_summary(summary)
        manager.add_user_input("新问题")

        usage = build_context_usage(manager, "demo-model")
        tokens = self.tokens(usage)

        self.assertEqual(
            tokens["conversation"],
            count_text(format_compact_summary(summary)) + count_text("新问题"),
        )
        self.assertEqual(tokens["tool_results"], 0)
        self.assertEqual(
            usage.total,
            tokens["system"] + tokens["tools"] + tokens["conversation"],
        )
        self.assertEqual(
            manager.current_tokens,
            sum(chunk.tokens for _, chunk in manager.get_active_chunks()),
        )


if __name__ == "__main__":
    unittest.main()
