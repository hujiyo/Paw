"""通过本机回环假模型服务验证真实 CLI 子进程的端到端行为。"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from context.chunks import ChunkManager, ChunkType
from session.store import SessionStore
from tests.fake_llm_server import FakeLLMServer
from tests.fake_responses_server import FakeResponsesServer


REPO = Path(__file__).resolve().parents[1]
ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


def plain(text: str) -> str:
    return ANSI_RE.sub("", text).replace("\r", "")


def is_reminder(message) -> bool:
    return (
        message.get("role") == "user"
        and str(message.get("content", "")).startswith("<system-reminder>\n")
    )


def user_prompts(messages):
    return [
        message
        for message in messages
        if message.get("role") == "user" and not is_reminder(message)
    ]


def system_text(request) -> str:
    return "\n".join(
        str(message.get("content") or "")
        for message in request["body"]["messages"]
        if message.get("role") == "system"
    )


def make_config(
    server: FakeLLMServer, *, key_env="PAW_E2E_KEY", modes=None, effort=None,
    show_reasoning=None, chunk_size=64000, api_style="openai",
    responses_store=None,
) -> dict:
    config = {
        "identity": {"name": "Paw", "username": "e2e", "honey": "tester"},
        "api": {
            "key": "",
            "key_env": key_env,
            "url": (
                f"{server.base_url}/responses"
                if api_style == "responses"
                else f"{server.base_url}/chat/completions"
            ),
            "model": "fake-model",
            "style": api_style,
            "temperature": 0.2,
            "max_tokens": 321,
            "extra_body": {},
        },
        "terminal": {"shell": "powershell", "encoding": "utf-8"},
        "tool_execution": {"timeout": 2.0},
        "web": {"search_engine": "duckduckgo", "max_results": 5, "page_size": 4096, "use_jina_reader": False},
        "system": {"chunk_size": chunk_size},
    }
    if modes is not None:
        config["modes"] = modes
    if effort is not None:
        config["api"]["effort"] = effort
    if show_reasoning is not None:
        config["api"]["show_reasoning"] = show_reasoning
    if responses_store is not None:
        config["api"]["responses_store"] = responses_store
    return config


class CliHarnessE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="paw-e2e-")
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.work = root / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.config_path = root / "config.yaml"

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, server, stdin, *, args=(), key="test-key-123",
                key_env="PAW_E2E_KEY", modes=None, effort=None, show_reasoning=None,
                chunk_size=64000, api_style="openai", responses_store=None):
        self.config_path.write_text(
            yaml.safe_dump(
                make_config(
                    server, key_env=key_env, modes=modes, effort=effort,
                    show_reasoning=show_reasoning, chunk_size=chunk_size,
                    api_style=api_style, responses_store=responses_store,
                ),
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update(
            {
                "PAW_CONFIG_PATH": str(self.config_path),
                "PAW_HOME": str(self.work),
                "USERPROFILE": str(self.home),
                "HOME": str(self.home),
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
            }
        )
        env.pop("PAW_E2E_ABSENT", None)
        if key is None:
            env.pop(key_env, None)
        else:
            env[key_env] = key
        proc = subprocess.run(
            [sys.executable, "paw.py", str(self.work), *args],
            cwd=REPO,
            env=env,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=40,
        )
        return proc, plain(proc.stdout), plain(proc.stderr)

    def session_store(self):
        return SessionStore(self.home / ".paw" / "sessions" / "sessions.sqlite3")

    def test_streaming_reasoning_tool_call_and_autosave(self):
        (self.work / "note.txt").write_text("hello from note", encoding="utf-8")
        turns = [
            {
                "reasoning": "先读文件",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_read_1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path":"note.txt"}',
                        },
                    }
                ],
            },
            {"reasoning": "整理文件内容", "content": "文件里是: hello from note"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server, "请读一下 note.txt\n/resume\n/exit\n", show_reasoning=True
            )

            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("思考: 先读文件", out)
            self.assertIn("read_file", out)
            self.assertIn("文件里是: hello from note", out)
            self.assertEqual(len(server.requests), 2)

            first = server.requests[0]
            self.assertEqual(first["headers"].get("Authorization"), "Bearer test-key-123")
            self.assertEqual(first["body"]["model"], "fake-model")
            self.assertEqual(first["body"]["temperature"], 0.2)
            self.assertEqual(first["body"]["max_tokens"], 321)
            self.assertTrue(first["body"]["stream"])

            second = server.requests[1]
            tool_messages = [m for m in second["body"]["messages"] if m.get("role") == "tool"]
            self.assertTrue(tool_messages, msg=second["body"])
            self.assertIn("hello from note", str(tool_messages[0].get("content", "")))
            for request in server.requests:
                system_text = "\n".join(
                    str(message.get("content") or "")
                    for message in request["body"]["messages"]
                    if message.get("role") == "system"
                )
                self.assertNotIn("<current_state>", system_text)

        store = self.session_store()
        sessions = store.list_sessions()
        self.assertEqual(len(sessions), 1)
        record = store.load(sessions[0]["session_id"])
        types = [chunk["type"] for chunk in record.chunks]
        self.assertIn(ChunkType.USER.value, types)
        self.assertIn(ChunkType.TOOL_RESULT.value, types)
        self.assertIn(ChunkType.ASSISTANT.value, types)
        self.assertTrue(any("hello from note" in c["content"] for c in record.chunks if c["type"] == "tool_result"))

    def test_default_hides_reasoning_and_collapses_thinking(self):
        turns = [{"reasoning": "这段思考不该出现在终端", "content": "显示正文"}]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(server, "你好\n/exit\n")

            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertNotIn("这段思考不该出现在终端", out)
            self.assertNotIn("思考:", out)
            self.assertIn("Thinking…", out)
            self.assertIn("Thought for", out)
            self.assertIn("显示正文", out)
            self.assertLess(out.index("Thought for"), out.index("显示正文"))

    def test_time_reminder_is_appended_after_user_message(self):
        with FakeLLMServer(
            [{"content": "first reply"}, {"content": "second reply"}]
        ) as server:
            proc, out, err = self.run_cli(
                server, "first question\nsecond question\n/exit\n"
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(len(server.requests), 2)
            first_messages = server.requests[0]["body"]["messages"]
            second_messages = server.requests[1]["body"]["messages"]

        system_text = first_messages[0]["content"]
        self.assertEqual(first_messages[0]["role"], "system")
        self.assertNotIn("当前时间:", system_text)
        self.assertNotIn("运行时长:", system_text)
        self.assertEqual(first_messages[0], second_messages[0])

        first_reminders = [message for message in first_messages if is_reminder(message)]
        self.assertEqual(
            [message["content"].splitlines()[1] for message in first_reminders],
            ["time-context"],
        )
        prompts = user_prompts(first_messages)
        self.assertEqual(prompts[-1], {"role": "user", "content": "first question"})
        self.assertEqual(
            first_messages.index(prompts[-1]) + 1,
            first_messages.index(first_reminders[0]),
        )
        reminder_text = first_reminders[0]["content"]
        self.assertTrue(reminder_text.startswith("<system-reminder>\ntime-context\n"))
        self.assertIn("当前时间:", reminder_text)
        self.assertRegex(
            reminder_text, r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}"
        )
        self.assertIn("时区偏移: UTC", reminder_text)

        # 第二次请求完整复用第一次请求的前缀，仍处于 10 分钟间隔内，不追加新读数
        self.assertEqual(second_messages[:len(first_messages)], first_messages)
        self.assertEqual(
            second_messages[len(first_messages):],
            [
                {"role": "assistant", "content": "first reply"},
                {"role": "user", "content": "second question"},
            ],
        )

        store = self.session_store()
        record = store.load(store.list_sessions()[0]["session_id"])
        self.assertEqual(record.turn_count, 2)
        reminder_chunks = [
            chunk for chunk in record.chunks if chunk["type"] == "reminder"
        ]
        self.assertEqual(
            [chunk["metadata"]["source"] for chunk in reminder_chunks],
            ["time-context"],
        )
        self.assertNotIn(
            "当前时间:",
            "\n".join(
                chunk["content"] for chunk in record.chunks if chunk["type"] == "system"
            ),
        )

    def test_responses_previous_id_sends_only_new_messages(self):
        with FakeResponsesServer([
            {"id": "resp_1", "content": "answer one"},
            {"id": "resp_2", "content": "answer two"},
        ]) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\nsecond question\n/exit\n",
                api_style="responses",
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}"
            )
            self.assertEqual(len(server.requests), 2)
            first = server.requests[0]["body"]
            second = server.requests[1]["body"]

        self.assertTrue(first["store"])
        self.assertNotIn("previous_response_id", first)
        self.assertEqual(user_prompts(first["input"]), [
            {"role": "user", "content": "first question"},
        ])
        self.assertEqual(first["input"][0]["role"], "system")
        self.assertNotIn("instructions", first)
        self.assertEqual(second["previous_response_id"], "resp_1")
        self.assertTrue(second["store"])
        self.assertNotIn("instructions", second)
        self.assertTrue(all(item.get("role") != "system" for item in second["input"]))
        self.assertEqual(second["tools"], first["tools"])
        self.assertEqual(user_prompts(second["input"]), [
            {"role": "user", "content": "second question"},
        ])
        self.assertNotIn(
            "first question",
            json.dumps(second["input"], ensure_ascii=False),
        )

        store = self.session_store()
        record = store.load(store.list_sessions()[0]["session_id"])
        states = [
            chunk["metadata"].get("responses_state")
            for chunk in record.chunks
            if chunk["type"] == "assistant"
        ]
        self.assertEqual(states, [
            {"response_id": "resp_1", "model": "fake-model"},
            {"response_id": "resp_2", "model": "fake-model"},
        ])

    def test_responses_tool_loop_chains_without_resending_history(self):
        (self.work / "note.txt").write_text("hello stateful note", encoding="utf-8")
        with FakeResponsesServer([
            {
                "id": "resp_tool",
                "tool_calls": [{
                    "call_id": "call_read_1",
                    "name": "read_file",
                    "arguments": '{"file_path":"note.txt"}',
                }],
            },
            {"id": "resp_answer", "content": "文件已读取"},
            {"id": "resp_next", "content": "第二轮回答"},
        ]) as server:
            proc, out, err = self.run_cli(
                server,
                "请读 note.txt\n继续\n/exit\n",
                api_style="responses",
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}"
            )
            self.assertEqual(len(server.requests), 3)
            first = server.requests[0]["body"]
            second = server.requests[1]["body"]
            third = server.requests[2]["body"]

        self.assertNotIn("previous_response_id", first)
        self.assertEqual(second["previous_response_id"], "resp_tool")
        self.assertNotIn("instructions", second)
        self.assertTrue(all(item.get("role") != "system" for item in second["input"]))
        self.assertGreaterEqual(len(second["input"]), 1)
        self.assertTrue(all(
            item.get("type") == "function_call_output"
            for item in second["input"]
        ))
        self.assertEqual(second["input"][0]["call_id"], "call_read_1")
        self.assertIn("hello stateful note", second["input"][0]["output"])
        self.assertNotIn(
            "请读 note.txt",
            json.dumps(second["input"], ensure_ascii=False),
        )

        self.assertEqual(third["previous_response_id"], "resp_answer")
        self.assertEqual(user_prompts(third["input"]), [
            {"role": "user", "content": "继续"},
        ])
        self.assertNotIn(
            "请读 note.txt",
            json.dumps(third["input"], ensure_ascii=False),
        )
        self.assertNotIn(
            "hello stateful note",
            json.dumps(third["input"], ensure_ascii=False),
        )
        self.assertIn("文件已读取", out)
        self.assertIn("第二轮回答", out)

    def test_responses_expired_state_restarts_with_full_context(self):
        with FakeResponsesServer([
            {
                "id": "resp_old",
                "content": "第一轮回答",
                "forget_response": True,
            },
            {"id": "resp_new", "content": "重新开始后的回答"},
        ]) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\nsecond question\n/exit\n",
                api_style="responses",
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}"
            )
            self.assertEqual(len(server.requests), 3)
            rejected = server.requests[1]["body"]
            fallback = server.requests[2]["body"]

        self.assertEqual(rejected["previous_response_id"], "resp_old")
        self.assertEqual(user_prompts(rejected["input"]), [
            {"role": "user", "content": "second question"},
        ])
        self.assertNotIn("previous_response_id", fallback)
        self.assertTrue(fallback["store"])
        self.assertEqual(user_prompts(fallback["input"]), [
            {"role": "user", "content": "first question"},
            {"role": "user", "content": "second question"},
        ])
        self.assertIn("第一轮回答", json.dumps(fallback["input"], ensure_ascii=False))
        self.assertIn("[Responses]", out)
        self.assertIn("已重新发送完整上下文", out)
        self.assertIn("重新开始后的回答", out)

    def test_responses_resume_continues_saved_server_state(self):
        with FakeResponsesServer([
            {"id": "resp_1", "content": "第一轮回答"},
            {"id": "resp_2", "content": "第二轮回答"},
        ]) as server:
            proc, out, err = self.run_cli(
                server, "first question\n/exit\n", api_style="responses"
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}"
            )
            proc, out, err = self.run_cli(
                server,
                "second question\n/exit\n",
                api_style="responses",
                args=("--resume",),
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}"
            )
            self.assertEqual(len(server.requests), 2)
            first = server.requests[0]["body"]
            resumed = server.requests[1]["body"]

        self.assertNotIn("previous_response_id", first)
        self.assertEqual(resumed["previous_response_id"], "resp_1")
        self.assertTrue(resumed["store"])
        self.assertNotIn("instructions", resumed)
        self.assertEqual(user_prompts(resumed["input"]), [
            {"role": "user", "content": "second question"},
        ])
        self.assertNotIn(
            "first question",
            json.dumps(resumed["input"], ensure_ascii=False),
        )

    def test_agents_file_is_injected_on_first_request_and_updated(self):
        path = self.work / "AGENTS.md"
        path.write_text("RULE_V1_E2E", encoding="utf-8")
        with FakeLLMServer([{"content": "first reply"}]) as first_server:
            proc, out, err = self.run_cli(first_server, "first question\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            messages = first_server.requests[0]["body"]["messages"]
            agents = [
                message
                for message in messages
                if is_reminder(message)
                and message["content"].startswith("<system-reminder>\nagents-md\n")
            ]
            self.assertEqual(len(agents), 1)
            self.assertIn("RULE_V1_E2E", agents[0]["content"])
            prompts = user_prompts(messages)
            self.assertEqual(
                prompts[-1], {"role": "user", "content": "first question"}
            )
            self.assertGreater(messages.index(agents[0]), messages.index(prompts[-1]))

        store = self.session_store()
        session_id = store.list_sessions()[0]["session_id"]
        saved_agents = [
            chunk
            for chunk in store.load(session_id).chunks
            if chunk["type"] == "reminder"
            and chunk["metadata"]["source"] == "agents-md"
        ]
        self.assertEqual(len(saved_agents), 1)

        path.write_text("RULE_V2_E2E", encoding="utf-8")
        with FakeLLMServer([
            {"content": "second reply"},
            {"content": "third reply"},
        ]) as resumed_server:
            proc, out, err = self.run_cli(
                resumed_server,
                "second question\nthird question\n/exit\n",
                args=("--resume",),
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            second_messages = resumed_server.requests[0]["body"]["messages"]
            third_messages = resumed_server.requests[1]["body"]["messages"]

        def agents_reminders(messages):
            return [
                message
                for message in messages
                if is_reminder(message)
                and message["content"].startswith("<system-reminder>\nagents-md\n")
            ]

        second_agents = agents_reminders(second_messages)
        self.assertEqual(len(second_agents), 2)
        self.assertIn("RULE_V1_E2E", second_agents[0]["content"])
        self.assertIn("已更新", second_agents[1]["content"])
        self.assertIn("RULE_V2_E2E", second_agents[1]["content"])
        self.assertEqual(user_prompts(second_messages)[-1]["content"], "second question")
        self.assertEqual(second_messages[-1], second_agents[1])
        self.assertEqual(len(agents_reminders(third_messages)), 2)

        final_agents = [
            chunk
            for chunk in store.load(session_id).chunks
            if chunk["type"] == "reminder"
            and chunk["metadata"]["source"] == "agents-md"
        ]
        self.assertEqual(len(final_agents), 2)

    def test_resume_preserves_saved_context_verbatim(self):
        (self.work / "note.txt").write_text("hello from note", encoding="utf-8")
        turns = [
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_read_1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path":"note.txt"}',
                        },
                    }
                ],
            },
            {"content": "文件里是: hello from note"},
        ]
        with FakeLLMServer(turns) as first_server:
            proc, out, err = self.run_cli(first_server, "请读一下 note.txt\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            last_messages = first_server.requests[-1]["body"]["messages"]

        store = self.session_store()
        sessions = store.list_sessions()
        self.assertEqual(len(sessions), 1)
        session_id = sessions[0]["session_id"]
        record = store.load(session_id)
        saved_system = "\n".join(
            chunk["content"] for chunk in record.chunks if chunk["type"] == "system"
        )
        # 用哨兵替代真实提示词，避免测试依赖系统提示词中的实际时间
        sentinel = saved_system + "\n[恢复测试哨兵]"
        chunks = record.chunks
        for chunk in chunks:
            if chunk["type"] == "system":
                chunk["content"] = sentinel
        store.save(chunks, session_id)

        with FakeLLMServer([{"content": "继续的回复"}]) as second_server:
            proc, out, err = self.run_cli(
                second_server, "继续\n/exit\n", args=("--resume",)
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            resumed = second_server.requests[0]["body"]["messages"]

        self.assertEqual(resumed[0], {"role": "system", "content": sentinel})
        saved_history = [
            message for message in last_messages if message.get("role") != "system"
        ]
        self.assertEqual(resumed[1:1 + len(saved_history)], saved_history)
        self.assertEqual(
            resumed[1 + len(saved_history)],
            {"role": "assistant", "content": "文件里是: hello from note"},
        )
        self.assertEqual(resumed[-1], {"role": "user", "content": "继续"})
        tool_messages = [
            message for message in resumed if message.get("role") == "tool"
        ]
        self.assertEqual(len(tool_messages), 1)
        self.assertIn("hello from note", str(tool_messages[0].get("content", "")))

    def test_resume_redraw_matches_live_rendering(self):
        (self.work / "note.txt").write_text("hello from note", encoding="utf-8")
        (self.work / "AGENTS.md").write_text(
            "SECRET_AGENTS_BODY_FOR_RESUME", encoding="utf-8"
        )
        turns = [
            {
                "reasoning": "先读取 note.txt",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_read_redraw",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path":"note.txt"}',
                        },
                    }
                ],
            },
            {"reasoning": "整理读取结果", "content": "文件已经读完了。"},
        ]
        tool_line = "● read_file note.txt (all 1行)"
        time_marker = "↳ 上下文注入 · time-context"
        agents_marker = "↳ 上下文注入 · agents-md"
        with FakeLLMServer(turns) as first_server:
            proc, live_out, err = self.run_cli(
                first_server, "请读一下 note.txt\n/exit\n"
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{live_out}\nSTDERR:\n{err}"
            )
            self.assertIn(tool_line, live_out)
            self.assertEqual(live_out.count(time_marker), 1)
            self.assertIn(agents_marker, live_out)
            self.assertIn(time_marker + "\n" + agents_marker + "\n", live_out)
            self.assertNotIn("SECRET_AGENTS_BODY_FOR_RESUME", live_out)
            self.assertEqual(live_out.count("Thought for"), 2)

        with FakeLLMServer([]) as resumed_server:
            proc, resumed_out, err = self.run_cli(
                resumed_server, "/exit\n", args=("--resume",)
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{resumed_out}\nSTDERR:\n{err}"
            )

        self.assertIn(tool_line, resumed_out)
        self.assertIn("文件已经读完了。", resumed_out)
        self.assertEqual(resumed_out.count(time_marker), 1)
        self.assertIn(agents_marker, resumed_out)
        self.assertIn(time_marker + "\n" + agents_marker + "\n", resumed_out)
        self.assertNotIn("系统在发送本请求前采样的当前时间", resumed_out)
        self.assertNotIn("SECRET_AGENTS_BODY_FOR_RESUME", resumed_out)
        self.assertNotIn("⎿    1→hello from note", resumed_out)
        self.assertEqual(resumed_out.count("Thought for"), 2)
        self.assertNotIn("先读取 note.txt", resumed_out)
        self.assertNotIn("整理读取结果", resumed_out)

    def test_resume_restores_collapsed_thinking(self):
        reasoning = "折叠思考里的推理正文"
        with FakeLLMServer([{"reasoning": reasoning, "content": "正文回答"}]) as server:
            proc, live_out, err = self.run_cli(server, "你好\n/exit\n")
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{live_out}\nSTDERR:\n{err}"
            )
            self.assertIn("Thought for", live_out)
            self.assertNotIn(reasoning, live_out)

        store = self.session_store()
        record = store.load(store.list_sessions()[0]["session_id"])
        assistant = next(
            chunk for chunk in record.chunks if chunk["type"] == "assistant"
        )
        self.assertEqual(assistant["metadata"]["reasoning"], reasoning)
        self.assertEqual(assistant["metadata"]["reasoning_display"], "collapsed")
        self.assertIn("reasoning_seconds", assistant["metadata"])

        with FakeLLMServer([]) as resumed_server:
            proc, resumed_out, err = self.run_cli(
                resumed_server, "/exit\n", args=("--resume",)
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{resumed_out}\nSTDERR:\n{err}"
            )

        self.assertIn("Thought for", resumed_out)
        self.assertNotIn(reasoning, resumed_out)

    def test_resume_restores_expanded_thinking(self):
        reasoning = "展开思考里的推理正文"
        with FakeLLMServer([{"reasoning": reasoning, "content": "正文回答"}]) as server:
            proc, live_out, err = self.run_cli(
                server, "你好\n/exit\n", show_reasoning=True
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{live_out}\nSTDERR:\n{err}"
            )
            self.assertIn("思考: " + reasoning, live_out)

        with FakeLLMServer([]) as resumed_server:
            proc, resumed_out, err = self.run_cli(
                resumed_server,
                "/exit\n",
                args=("--resume",),
                show_reasoning=True,
            )
            self.assertEqual(
                proc.returncode, 0, msg=f"STDOUT:\n{resumed_out}\nSTDERR:\n{err}"
            )

        self.assertIn("思考: " + reasoning, resumed_out)

    def test_resume_rename_mode_and_status(self):
        modes = {
            "coding": {
                "prompt": "CUSTOM_CODING_ROLE：你是专业编程工程师。",
                "replace_persona": True,
            }
        }
        with FakeLLMServer([{"content": "first reply"}]) as first_server:
            proc, out, err = self.run_cli(
                first_server, "/mode coding\nfirst question\n/exit\n", modes=modes
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("[模式] 已切换为 coding", out)

        store = self.session_store()
        sessions = store.list_sessions()
        self.assertEqual(len(sessions), 1)
        session_id = sessions[0]["session_id"]

        turns = [{"content": "second reply"}]
        with FakeLLMServer(turns) as second_server:
            proc, out, err = self.run_cli(
                second_server,
                "/rename 重命名会话\nsecond question\n/mode default\n/mode\n/status\n/resume\n/exit\n",
                args=("--resume",),
                modes=modes,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn(f"[会话] 已加载 {session_id}", out)
            self.assertIn("重命名会话", out)
            self.assertIn("会话已有消息，不能切换模式", out)
            self.assertIn("当前模式: coding（已锁定", out)
            self.assertIn("模式: coding", out)
            self.assertIn("second reply", out)

            chat = second_server.requests[0]["body"]["messages"]
            contents = "\n".join(str(m.get("content", "")) for m in chat)
            self.assertIn("first question", contents)
            self.assertIn("first reply", contents)
            self.assertIn("second question", contents)

        record = store.load(session_id)
        self.assertEqual(record.title, "重命名会话")
        self.assertEqual(record.mode, "coding")
        system_text = "\n".join(c["content"] for c in record.chunks if c["type"] == "system")
        self.assertIn("CUSTOM_CODING_ROLE：你是专业编程工程师。", system_text)
        self.assertIn("RUNTIME AND TOOL CONTRACT", system_text)
        self.assertNotIn("我是Paw", system_text)

        with FakeLLMServer([]) as third_server:
            proc, out, err = self.run_cli(
                third_server,
                f"/delete-session {session_id}\n/resume\n/exit\n",
                args=("--resume",),
                modes=modes,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn(f"[会话] 已删除 {session_id}", out)
            self.assertIn("还没有保存的会话", out)
        self.assertEqual(store.list_sessions(), [])

    def test_resume_command_loads_saved_session_instead_of_load(self):
        with FakeLLMServer([{"content": "first reply"}]) as first_server:
            proc, out, err = self.run_cli(first_server, "first question\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
        store = self.session_store()
        session_id = store.list_sessions()[0]["session_id"]

        with FakeLLMServer([
            {"content": "fresh reply"},
            {"content": "resumed reply"},
        ]) as server:
            proc, out, err = self.run_cli(
                server,
                f"/resume\n/delete-session\n/load {session_id}\nsecond question\n"
                f"/resume {session_id}\nthird question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(
                out.count("[会话] 已保存的会话（* 为当前会话）:"), 2
            )
            self.assertIn(f"[会话] 已加载 {session_id}", out)
            chats = [r for r in server.requests if "tools" in r["body"]]
            self.assertEqual(len(chats), 2)
            fresh = str(chats[0]["body"]["messages"])
            self.assertIn("second question", fresh)
            self.assertNotIn("first question", fresh)
            self.assertNotIn("first reply", fresh)
            resumed = str(chats[1]["body"]["messages"])
            self.assertIn("third question", resumed)
            self.assertIn("first question", resumed)
            self.assertIn("first reply", resumed)
            self.assertNotIn("second question", resumed)
            self.assertNotIn("fresh reply", resumed)

        self.assertEqual(len(store.list_sessions()), 2)
        self.assertEqual(store.load(session_id).turn_count, 2)

    def test_fork_creates_new_session_from_selected_turn_boundary(self):
        with FakeLLMServer([
            {"content": "first reply"},
            {"content": "second reply"},
        ]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "first question\nsecond question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")

        store = self.session_store()
        source_id = store.list_sessions()[0]["session_id"]
        source_before = store.load(source_id)
        self.assertEqual(source_before.turn_count, 2)

        with FakeLLMServer([{"content": "fork reply"}]) as server:
            proc, out, err = self.run_cli(
                server,
                f"/resume {source_id}\n/fork\n1\nfork continuation\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("[分叉] 当前会话共 2 轮", out)
            self.assertIn("1. 保留前 1 轮", out)
            self.assertIn("2. 保留全部 2 轮", out)

            chats = [r for r in server.requests if "tools" in r["body"]]
            self.assertEqual(len(chats), 1)
            messages = chats[0]["body"]["messages"]
            text = str(messages)
            self.assertIn("first question", text)
            self.assertIn("first reply", text)
            self.assertIn("fork continuation", text)
            self.assertNotIn("second question", text)
            self.assertNotIn("second reply", text)

        metas = store.list_sessions()
        self.assertEqual(len(metas), 2)
        fork_id = next(
            item["session_id"]
            for item in metas
            if item["session_id"] != source_id
        )
        source_after = store.load(source_id)
        fork = store.load(fork_id)
        self.assertEqual(source_after.chunks, source_before.chunks)
        self.assertEqual(source_after.turn_count, 2)
        self.assertEqual(fork.turn_count, 2)
        self.assertEqual(fork.title, source_before.title)
        user_indices = [
            index
            for index, chunk in enumerate(source_before.chunks)
            if chunk["type"] == "user" and chunk["content"].strip()
        ]
        self.assertEqual(
            fork.chunks[:user_indices[1]],
            source_before.chunks[:user_indices[1]],
        )
        self.assertEqual(
            fork.chunks[user_indices[1]]["content"],
            "fork continuation",
        )
        self.assertIn("[分叉] 已创建并切换到新会话", out)
        self.assertIn(f"新会话 {fork_id}", out)

    def test_fork_full_session_copies_all_chunks_without_mutating_source(self):
        with FakeLLMServer([
            {"content": "first reply"},
            {"content": "second reply"},
        ]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "first question\nsecond question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")

        store = self.session_store()
        source_id = store.list_sessions()[0]["session_id"]
        source_before = store.load(source_id)
        with FakeLLMServer([]) as server:
            proc, out, err = self.run_cli(
                server,
                f"/resume {source_id}\n/fork\n2\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(server.requests, [])
            self.assertIn("2. 保留全部 2 轮", out)

        metas = store.list_sessions()
        self.assertEqual(len(metas), 2)
        fork_id = next(
            item["session_id"]
            for item in metas
            if item["session_id"] != source_id
        )
        source_after = store.load(source_id)
        fork = store.load(fork_id)
        self.assertEqual(source_after.chunks, source_before.chunks)
        self.assertEqual(fork.chunks, source_before.chunks)
        self.assertEqual(fork.turn_count, source_before.turn_count)
        self.assertEqual(fork.title, source_before.title)

    def test_fork_cancel_and_invalid_choice_leave_current_session_unchanged(self):
        with FakeLLMServer([]) as server:
            proc, out, err = self.run_cli(server, "/fork\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("[分叉] 当前会话还没有可保留的对话", out)
        store = self.session_store()
        self.assertEqual(store.list_sessions(), [])

        with FakeLLMServer([{"content": "only reply"}]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "only question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
        source_id = store.list_sessions()[0]["session_id"]

        with FakeLLMServer([]) as server:
            proc, out, err = self.run_cli(
                server,
                f"/resume {source_id}\n/fork\n\n/fork\n0\n/fork\n2\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(server.requests, [])
            self.assertIn("[分叉] 已取消", out)
            self.assertEqual(out.count("无效的轮数"), 2)
        self.assertEqual(len(store.list_sessions()), 1)

    def test_fork_boundary_keeps_complete_tool_round(self):
        (self.work / "note.txt").write_text("hello from fork note", encoding="utf-8")
        with FakeLLMServer([
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_fork_read",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path":"note.txt"}',
                        },
                    }
                ]
            },
            {"content": "first final reply"},
            {"content": "second reply"},
        ]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "read note\nsecond question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")

        store = self.session_store()
        source_id = store.list_sessions()[0]["session_id"]
        with FakeLLMServer([{"content": "after fork reply"}]) as server:
            proc, out, err = self.run_cli(
                server,
                f"/resume {source_id}\n/fork\n1\nafter fork question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            chats = [r for r in server.requests if "tools" in r["body"]]
            self.assertEqual(len(chats), 1)
            messages = chats[0]["body"]["messages"]
            tool_messages = [
                message for message in messages if message.get("role") == "tool"
            ]
            self.assertEqual(len(tool_messages), 1)
            self.assertIn("hello from fork note", str(tool_messages[0]["content"]))
            self.assertTrue(
                any(
                    call.get("id") == "call_fork_read"
                    for message in messages
                    for call in message.get("tool_calls") or []
                )
            )
            self.assertNotIn("second reply", str(messages))

    def test_fork_preserves_compaction_boundary_from_source(self):
        with FakeLLMServer([
            {"content": "first reply"},
            {"content": "summary for fork"},
            {"content": "second reply"},
        ]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "first question\n/compact\nsecond question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")

        store = self.session_store()
        source_id = store.list_sessions()[0]["session_id"]
        with FakeLLMServer([{"content": "after fork reply"}]) as server:
            proc, out, err = self.run_cli(
                server,
                f"/resume {source_id}\n/fork\n1\nthird question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            chats = [r for r in server.requests if "tools" in r["body"]]
            self.assertEqual(len(chats), 1)
            text = str(chats[0]["body"]["messages"])
            self.assertIn("summary for fork", text)
            self.assertIn("third question", text)
            self.assertNotIn("first question", text)
            self.assertNotIn("first reply", text)
            self.assertNotIn("second question", text)
            self.assertNotIn("second reply", text)

        fork_id = next(
            item["session_id"]
            for item in store.list_sessions()
            if item["session_id"] != source_id
        )
        fork = store.load(fork_id)
        self.assertIn(
            "compact_summary",
            [chunk["type"] for chunk in fork.chunks],
        )

    def test_config_modes_replace_or_extend_default_persona(self):
        modes = {
            "coding": {
                "prompt": "CUSTOM_CODING_ROLE：你是专业编程工程师。",
                "replace_persona": True,
            },
            "notes": {"prompt": "CUSTOM_NOTES_ROLE：回复保持简短。"},
        }
        turns = [
            {"content": "notes reply"},
            {"content": "coding reply"},
            {"content": "default reply"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "/mode\n/mode notes\nfirst question\n/new\n"
                "/mode coding\nsecond question\n/new\n"
                "/mode default\nthird question\n/new\n"
                "/mode missing\n/exit\n",
                modes=modes,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("当前模式: default", out)
            self.assertIn("coding — 替换默认角色", out)
            self.assertIn("notes — 附加到默认角色", out)
            self.assertNotIn("chatting", out)
            self.assertIn("未知对话模式 'missing'", out)
            self.assertEqual(len(server.requests), 3)

            notes_prompt = system_text(server.requests[0])
            self.assertIn("RUNTIME AND TOOL CONTRACT", notes_prompt)
            self.assertIn("我是Paw", notes_prompt)
            self.assertIn("CUSTOM_NOTES_ROLE：回复保持简短。", notes_prompt)
            self.assertNotIn("CUSTOM_CODING_ROLE", notes_prompt)

            coding_prompt = system_text(server.requests[1])
            self.assertIn("RUNTIME AND TOOL CONTRACT", coding_prompt)
            self.assertIn("CUSTOM_CODING_ROLE：你是专业编程工程师。", coding_prompt)
            for paw_marker in ("我是Paw", "猫娘", "ENTP", "AGI", "老公"):
                self.assertNotIn(paw_marker, coding_prompt)
            self.assertNotIn("CUSTOM_NOTES_ROLE", coding_prompt)

            default_prompt = system_text(server.requests[2])
            self.assertIn("RUNTIME AND TOOL CONTRACT", default_prompt)
            self.assertIn("我是Paw", default_prompt)
            self.assertNotIn("CUSTOM_CODING_ROLE", default_prompt)
            self.assertNotIn("CUSTOM_NOTES_ROLE", default_prompt)

    def test_resume_removed_mode_keeps_snapshot_then_new_session_uses_default(self):
        modes = {
            "coding": {
                "prompt": "RESUME_CODING_ROLE：这是会话保存的工程师角色。",
                "replace_persona": True,
            }
        }
        with FakeLLMServer([{"content": "first answer"}]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "/mode coding\nfirst question\n/exit\n",
                modes=modes,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")

        store = self.session_store()
        session_id = store.list_sessions()[0]["session_id"]
        record = store.load(session_id)
        saved_system = "\n".join(
            chunk["content"] for chunk in record.chunks if chunk["type"] == "system"
        )
        self.assertIn("RESUME_CODING_ROLE", saved_system)

        with FakeLLMServer(
            [{"content": "resumed answer"}, {"content": "new session answer"}]
        ) as second_server:
            proc, out, err = self.run_cli(
                second_server,
                "/status\n/mode\nresumed question\n/mode default\n"
                "/new\nnew question\n/exit\n",
                args=("--resume",),
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn(
                "模式 coding 已不在当前配置中，沿用会话保存的系统提示词", out
            )
            self.assertIn("模式: coding", out)
            self.assertIn("default — 默认 Paw 角色", out)
            self.assertNotIn("coding — 替换默认角色", out)
            self.assertIn("会话已有消息，不能切换模式", out)
            self.assertIn("新会话使用 default", out)
            self.assertEqual(len(second_server.requests), 2)

            self.assertEqual(system_text(second_server.requests[0]), saved_system)
            new_session_prompt = system_text(second_server.requests[1])
            self.assertIn("RUNTIME AND TOOL CONTRACT", new_session_prompt)
            self.assertIn("我是Paw", new_session_prompt)
            self.assertNotIn("RESUME_CODING_ROLE", new_session_prompt)

    def test_resume_keeps_saved_mode_prompt_until_new_session(self):
        modes_v1 = {
            "coding": {
                "prompt": "MODE_PROMPT_V1：旧版工程师角色。",
                "replace_persona": True,
            }
        }
        modes_v2 = {
            "coding": {
                "prompt": "MODE_PROMPT_V2：新版工程师角色。",
                "replace_persona": True,
            }
        }
        with FakeLLMServer([{"content": "first answer"}]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "/mode coding\nfirst question\n/exit\n",
                modes=modes_v1,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")

        with FakeLLMServer(
            [{"content": "resumed answer"}, {"content": "new session answer"}]
        ) as second_server:
            proc, out, err = self.run_cli(
                second_server,
                "resumed question\n/mode coding\n/new\n/mode coding\n"
                "new session question\n/exit\n",
                args=("--resume",),
                modes=modes_v2,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("会话已有消息，不能切换模式", out)
            self.assertEqual(len(second_server.requests), 2)
            resumed_prompt = system_text(second_server.requests[0])
            self.assertIn("MODE_PROMPT_V1", resumed_prompt)
            self.assertNotIn("MODE_PROMPT_V2", resumed_prompt)
            new_session_prompt = system_text(second_server.requests[1])
            self.assertIn("MODE_PROMPT_V2", new_session_prompt)
            self.assertNotIn("MODE_PROMPT_V1", new_session_prompt)
            self.assertNotIn("我是Paw", new_session_prompt)

    def test_invalid_mode_config_fails_before_calling_gateway(self):
        with FakeLLMServer([]) as server:
            proc, out, err = self.run_cli(
                server,
                "/exit\n",
                modes={"coding": {"prompt": ""}},
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("modes.coding.prompt 不能为空", err)
            self.assertEqual(server.requests, [])

    def test_effort_command_switches_session_level_and_auto_restores_default(self):
        effort = {
            "default": "high",
            "levels": {"low": "low", "high": "high", "深": "max"},
        }
        turns = [
            {"content": "first reply"},
            {"content": "compressed handoff summary"},
            {"content": "second reply"},
            {"content": "third reply"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\n"
                "/effort\n"
                "/compact\n"
                "/effort 深\n"
                "second question\n"
                "/effort missing\n"
                "/status\n"
                "/effort auto\n"
                "third question\n"
                "/exit\n",
                effort=effort,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("当前: high（配置默认，发送值 high）", out)
            self.assertIn("可选: low=low、high=high、深=max", out)
            self.assertIn("已切换为 深（当前会话，发送值 max）", out)
            self.assertIn("未知档位 'missing'", out)
            self.assertIn("思考强度: 深（当前会话）", out)
            self.assertIn("已清除会话档位，使用配置默认档位 high", out)

            self.assertEqual(len(server.requests), 4)
            first, compact, second, third = server.requests
            self.assertEqual(first["body"]["reasoning_effort"], "high")
            self.assertNotIn("reasoning_effort", compact["body"])
            self.assertFalse(compact["body"]["stream"])
            self.assertEqual(second["body"]["reasoning_effort"], "max")
            self.assertEqual(third["body"]["reasoning_effort"], "high")

    def test_effort_is_saved_restored_and_new_session_uses_default(self):
        effort = {"default": "high", "levels": {"low": "low", "high": "high", "max": "max"}}
        with FakeLLMServer([{"content": "first answer"}]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "/effort max\nfirst question\n/exit\n",
                effort=effort,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(first_server.requests[0]["body"]["reasoning_effort"], "max")

        store = self.session_store()
        session_id = store.list_sessions()[0]["session_id"]
        self.assertEqual(store.load(session_id).effort, "max")

        with FakeLLMServer(
            [{"content": "resumed answer"}, {"content": "new session answer"}]
        ) as second_server:
            proc, out, err = self.run_cli(
                second_server,
                "resumed question\n/new\nnew question\n/exit\n",
                args=("--resume",),
                effort=effort,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(len(second_server.requests), 2)
            self.assertEqual(
                second_server.requests[0]["body"]["reasoning_effort"], "max"
            )
            self.assertEqual(
                second_server.requests[1]["body"]["reasoning_effort"], "high"
            )

        self.assertEqual(store.load(session_id).effort, "max")
        records = [store.load(item["session_id"]) for item in store.list_sessions()]
        self.assertCountEqual([record.effort for record in records], [None, "max"])

    def test_effort_without_default_sends_nothing_until_selected(self):
        effort = {"levels": {"low": "low", "deep": "max"}}
        with FakeLLMServer(
            [{"content": "first answer"}, {"content": "second answer"}, {"content": "third answer"}]
        ) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\n/effort\n/effort deep\nsecond question\n"
                "/effort auto\nthird question\n/exit\n",
                effort=effort,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("当前: 接口默认（不发送强度参数）", out)
            self.assertIn("已清除会话档位，使用接口默认（不发送强度参数）", out)
            self.assertEqual(len(server.requests), 3)
            self.assertNotIn("reasoning_effort", server.requests[0]["body"])
            self.assertEqual(server.requests[1]["body"]["reasoning_effort"], "max")
            self.assertNotIn("reasoning_effort", server.requests[2]["body"])

    def test_resume_removed_effort_level_warns_and_uses_default(self):
        effort_v1 = {"default": "low", "levels": {"low": "low", "high": "high"}}
        with FakeLLMServer([{"content": "first answer"}]) as first_server:
            proc, out, err = self.run_cli(
                first_server,
                "/effort high\nfirst question\n/exit\n",
                effort=effort_v1,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(first_server.requests[0]["body"]["reasoning_effort"], "high")

        effort_v2 = {"default": "low", "levels": {"low": "low"}}
        with FakeLLMServer([{"content": "resumed answer"}]) as second_server:
            proc, out, err = self.run_cli(
                second_server,
                "resumed question\n/exit\n",
                args=("--resume",),
                effort=effort_v2,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn(
                "会话保存的档位 high 已不在当前配置中，已改用配置默认档位 low",
                out,
            )
            self.assertEqual(
                second_server.requests[0]["body"]["reasoning_effort"], "low"
            )

    def test_invalid_effort_config_fails_before_calling_gateway(self):
        with FakeLLMServer([]) as server:
            proc, out, err = self.run_cli(
                server,
                "/exit\n",
                effort={"levels": {"low": "low"}, "default": "missing"},
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("api.effort.default='missing' 不是已配置的档位", err)
            self.assertEqual(server.requests, [])

    def test_compact_replaces_model_context_and_persists_summary(self):
        turns = [
            {"content": "first reply"},
            {"content": "compressed handoff summary"},
            {"content": "second reply"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\n/compact 保留测试决定\nsecond question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("[压缩] 上下文已压缩", out)
            self.assertIn("上下文压缩摘要", out)
            self.assertIn("compressed handoff summary", out)
            self.assertEqual(len(server.requests), 3)

            compact_request = server.requests[1]
            compact_body = compact_request["body"]
            self.assertFalse(compact_body["stream"])
            self.assertNotIn("tools", compact_body)
            compact_messages = compact_body["messages"]
            self.assertEqual(compact_messages[0]["role"], "system")
            self.assertIn("只输出摘要正文", compact_messages[0]["content"])
            compact_text = "\n".join(
                str(message.get("content") or "") for message in compact_messages
            )
            self.assertIn("保留测试决定", compact_text)
            self.assertIn("first question", compact_text)
            self.assertIn("first reply", compact_text)

            next_messages = server.requests[2]["body"]["messages"]
            next_text = "\n".join(
                str(message.get("content") or "") for message in next_messages
            )
            self.assertNotIn("first question", next_text)
            self.assertNotIn("first reply", next_text)
            self.assertIn("compressed handoff summary", next_text)
            self.assertIn("second question", next_text)
            self.assertIn("本次会话从一段已压缩的上下文继续", next_text)

        store = self.session_store()
        sessions = store.list_sessions()
        self.assertEqual(len(sessions), 1)
        record = store.load(sessions[0]["session_id"])
        summary_chunks = [
            chunk for chunk in record.chunks if chunk["type"] == "compact_summary"
        ]
        self.assertEqual(len(summary_chunks), 1)
        self.assertEqual(summary_chunks[0]["content"], "compressed handoff summary")
        self.assertIn(
            "保留测试决定",
            summary_chunks[0].get("metadata", {}).get("instructions", ""),
        )
        self.assertEqual(record.title, "first question")
        self.assertEqual(record.turn_count, 2)

    def test_failed_compact_leaves_active_context_unchanged(self):
        turns = [
            {"content": "first reply"},
            {"status": 400, "content": "bad request"},
            {"content": "after failure reply"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\n/compact\nsecond question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("API错误 [400]", out)
            self.assertNotIn("[压缩] 上下文已压缩", out)
            self.assertEqual(len(server.requests), 3)

            messages = server.requests[2]["body"]["messages"]
            text = "\n".join(
                str(message.get("content") or "") for message in messages
            )
            self.assertIn("first question", text)
            self.assertIn("first reply", text)
            self.assertIn("second question", text)
            self.assertNotIn("本次会话从一段已压缩的上下文继续", text)

        store = self.session_store()
        sessions = store.list_sessions()
        self.assertEqual(len(sessions), 1)
        record = store.load(sessions[0]["session_id"])
        self.assertNotIn(
            "compact_summary", [chunk["type"] for chunk in record.chunks]
        )

    def test_retry_without_failed_request_does_not_regenerate(self):
        (self.work / "note.txt").write_text("hello from note", encoding="utf-8")
        turns = [
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_read_done",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path":"note.txt"}',
                        },
                    }
                ]
            },
            {"content": "first answer"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\n/retry\n/retry 0\n/new\n/resume\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("first answer", out)
            self.assertIn("[重试] 没有待重试的模型请求", out)
            self.assertIn("用法: /retry", out)
            self.assertIn("[会话] 已开始新会话", out)

            chats = [r for r in server.requests if "tools" in r["body"]]
            self.assertEqual(len(chats), 2, msg=[r["path"] for r in server.requests])
            self.assertEqual(len(server.requests), 2)
            first_msgs = chats[0]["body"]["messages"]
            self.assertEqual(first_msgs[-1]["role"], "user")
            self.assertTrue(is_reminder(first_msgs[-1]))
            self.assertEqual(
                user_prompts(first_msgs)[-1],
                {"role": "user", "content": "first question"},
            )

        store = self.session_store()
        sessions = store.list_sessions()
        self.assertEqual(len(sessions), 1)
        record = store.load(sessions[0]["session_id"])
        contents = [chunk["content"] for chunk in record.chunks]
        self.assertTrue(any("first answer" in text for text in contents))

    def test_empty_input_is_ignored(self):
        turns = [
            {"content": "first answer"},
            {"content": "second answer"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "\n   \nfirst question\n\n \nsecond question\n\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(len(server.requests), 2)
            self.assertEqual(
                user_prompts(server.requests[0]["body"]["messages"]),
                [{"role": "user", "content": "first question"}],
            )
            self.assertEqual(
                user_prompts(server.requests[1]["body"]["messages"]),
                [
                    {"role": "user", "content": "first question"},
                    {"role": "user", "content": "second question"},
                ],
            )

        sessions = self.session_store().list_sessions()
        self.assertEqual(len(sessions), 1)
        record = self.session_store().load(sessions[0]["session_id"])
        user_contents = [
            chunk["content"] for chunk in record.chunks if chunk["type"] == "user"
        ]
        self.assertEqual(user_contents, ["first question", "second question"])

    def test_retry_resumes_failed_request_without_rewinding_turn(self):
        (self.work / "note.txt").write_text("hello from note", encoding="utf-8")
        turns = [
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_read_retry",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path":"note.txt"}',
                        },
                    }
                ]
            },
            {"status": 400, "content": "bad request"},
            {"content": "续跑成功"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(server, "读取便签\n/retry\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("续跑成功", out)
            self.assertEqual(len(server.requests), 3)

            failed_request = server.requests[1]["body"]
            retry_request = server.requests[2]["body"]
            self.assertEqual(retry_request["messages"], failed_request["messages"])
            self.assertEqual(
                user_prompts(retry_request["messages"]),
                [{"role": "user", "content": "读取便签"}],
            )
            self.assertTrue(
                any(
                    message.get("role") == "tool"
                    and "hello from note" in str(message.get("content"))
                    for message in retry_request["messages"]
                )
            )

        sessions = self.session_store().list_sessions()
        self.assertEqual(len(sessions), 1)
        record = self.session_store().load(sessions[0]["session_id"])
        types = [chunk["type"] for chunk in record.chunks]
        self.assertEqual(types.count("user"), 1)
        self.assertEqual(types.count("tool_result"), 1)
        self.assertEqual(types.count("assistant"), 2)

    def test_new_user_input_clears_pending_retry(self):
        turns = [
            {"status": 400, "content": "bad request"},
            {"content": "second answer"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\nsecond question\n/retry\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("second answer", out)
            self.assertIn("[重试] 没有待重试的模型请求", out)
            self.assertEqual(len(server.requests), 2)
            self.assertEqual(
                user_prompts(server.requests[1]["body"]["messages"]),
                [
                    {"role": "user", "content": "first question"},
                    {"role": "user", "content": "second question"},
                ],
            )

    def test_rejected_mode_switch_keeps_unfinished_loop_and_mode(self):
        (self.work / "note.txt").write_text("hello from note", encoding="utf-8")
        modes = {"coding": {"prompt": "MODE_PROMPT_AFTER_SWITCH"}}
        turns = [
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_read_mode_switch",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path":"note.txt"}',
                        },
                    }
                ]
            },
            {"status": 400, "content": "bad request"},
            {"content": "切换模式后继续完成"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "读取便签\n/mode coding\n/retry\n/exit\n",
                modes=modes,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("会话已有消息，不能切换模式", out)
            self.assertNotIn("MODE_PROMPT_AFTER_SWITCH", system_text(server.requests[2]))
            self.assertIn("我是Paw", system_text(server.requests[2]))
            self.assertIn("切换模式后继续完成", out)
            self.assertEqual(len(server.requests), 3)
            retry_request = server.requests[2]["body"]
            self.assertEqual(
                user_prompts(retry_request["messages"]),
                [{"role": "user", "content": "读取便签"}],
            )
            self.assertTrue(
                any(
                    message.get("role") == "tool"
                    and "hello from note" in str(message.get("content"))
                    for message in retry_request["messages"]
                )
            )

    def test_retry_survives_process_restart_with_unfinished_request(self):
        (self.work / "note.txt").write_text("hello from note", encoding="utf-8")
        turns = [
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_read_restart",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"file_path":"note.txt"}',
                        },
                    }
                ]
            },
            {"status": 400, "content": "bad request"},
            {"content": "恢复后续跑成功"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(server, "读取便签\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(len(server.requests), 2)

            proc, out, err = self.run_cli(
                server, "/retry\n/exit\n", args=("--resume",)
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("恢复后续跑成功", out)
            self.assertEqual(len(server.requests), 3)
            failed_request = server.requests[1]["body"]
            retry_request = server.requests[2]["body"]
            self.assertEqual(
                retry_request["messages"], failed_request["messages"]
            )
            self.assertEqual(
                user_prompts(retry_request["messages"]),
                [{"role": "user", "content": "读取便签"}],
            )
            self.assertTrue(
                any(
                    message.get("role") == "tool"
                    and "hello from note" in str(message.get("content"))
                    for message in retry_request["messages"]
                )
            )

    def test_saved_tool_result_session_can_be_retried_after_resume(self):
        manager = ChunkManager(max_tokens=64000)
        manager.add_system_prompt("旧会话系统提示")
        manager.add_user_input("旧问题")
        manager.add_assistant_response(
            "先看看项目状态",
            tool_calls=[
                {
                    "id": "call_old",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        )
        manager.add_tool_result(
            "旧结果", tool_call_id="call_old", tool_name="read_file"
        )
        store = self.session_store()
        meta = store.save(
            manager,
            workspace_dir=str(self.work),
            model="fake-model",
        )
        session_id = meta["session_id"]

        with FakeLLMServer([{"content": "旧会话继续完成"}]) as server:
            proc, out, err = self.run_cli(
                server,
                "/retry\n/exit\n",
                args=("--resume", session_id),
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("旧会话继续完成", out)
            self.assertEqual(len(server.requests), 1)
            request = server.requests[0]["body"]
            self.assertEqual(
                user_prompts(request["messages"]),
                [{"role": "user", "content": "旧问题"}],
            )
            self.assertTrue(
                any(
                    message.get("role") == "tool"
                    and message.get("content") == "旧结果"
                    for message in request["messages"]
                )
            )

        record = self.session_store().load(session_id)
        self.assertEqual(
            [
                chunk["content"]
                for chunk in record.chunks
                if chunk["type"] == "assistant"
            ],
            ["先看看项目状态", "旧会话继续完成"],
        )

    def test_completed_session_has_no_retry_after_resume(self):
        with FakeLLMServer([{"content": "完成"}]) as server:
            proc, out, err = self.run_cli(server, "问题\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            record = self.session_store().load(
                self.session_store().list_sessions()[0]["session_id"]
            )
            self.assertTrue(record.chunks)

            proc, out, err = self.run_cli(
                server, "/retry\n/exit\n", args=("--resume",)
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("[重试] 没有待重试的模型请求", out)
            self.assertEqual(len(server.requests), 1)

    def test_resumed_session_discards_interrupted_partial_reply_on_retry(self):
        manager = ChunkManager(max_tokens=64000)
        manager.add_system_prompt("旧会话系统提示")
        manager.add_user_input("旧问题")
        manager.add_assistant_response(
            "半截回复", metadata={"interrupted": True}
        )
        store = self.session_store()
        meta = store.save(
            manager,
            workspace_dir=str(self.work),
            model="fake-model",
        )
        session_id = meta["session_id"]

        with FakeLLMServer([{"content": "重试后的完整回答"}]) as server:
            proc, out, err = self.run_cli(
                server,
                "/retry\n/exit\n",
                args=("--resume", session_id),
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("重试后的完整回答", out)
            self.assertEqual(len(server.requests), 1)
            request = server.requests[0]["body"]
            self.assertNotIn("半截回复", json.dumps(request["messages"], ensure_ascii=False))
            self.assertEqual(
                user_prompts(request["messages"]),
                [{"role": "user", "content": "旧问题"}],
            )

        record = self.session_store().load(session_id)
        self.assertEqual(
            [
                chunk["content"]
                for chunk in record.chunks
                if chunk["type"] == "assistant"
            ],
            ["重试后的完整回答"],
        )

    def test_resumed_unexecuted_tool_calls_replay_request_without_partial(self):
        manager = ChunkManager(max_tokens=64000)
        manager.add_system_prompt("旧会话系统提示")
        manager.add_user_input("旧问题")
        manager.add_assistant_response(
            "准备调用工具",
            tool_calls=[
                {
                    "id": "call_unexecuted",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        )
        store = self.session_store()
        meta = store.save(
            manager,
            workspace_dir=str(self.work),
            model="fake-model",
        )
        session_id = meta["session_id"]

        with FakeLLMServer([{"content": "重新完成回答"}]) as server:
            proc, out, err = self.run_cli(
                server,
                "/retry\n/exit\n",
                args=("--resume", session_id),
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("重新完成回答", out)
            self.assertEqual(len(server.requests), 1)
            request = server.requests[0]["body"]
            serialized = json.dumps(request["messages"], ensure_ascii=False)
            self.assertNotIn("call_unexecuted", serialized)
            self.assertNotIn("准备调用工具", serialized)
            self.assertEqual(
                user_prompts(request["messages"]),
                [{"role": "user", "content": "旧问题"}],
            )

        record = self.session_store().load(session_id)
        self.assertEqual(
            [
                chunk["content"]
                for chunk in record.chunks
                if chunk["type"] == "assistant"
            ],
            ["重新完成回答"],
        )

    def test_resumed_partial_tool_results_keep_completed_calls(self):
        manager = ChunkManager(max_tokens=64000)
        manager.add_system_prompt("旧会话系统提示")
        manager.add_user_input("旧问题")
        manager.add_assistant_response(
            None,
            tool_calls=[
                {
                    "id": "call_done",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                },
                {
                    "id": "call_missing",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                },
            ],
        )
        manager.add_tool_result(
            "第一步结果", tool_call_id="call_done", tool_name="read_file"
        )
        store = self.session_store()
        meta = store.save(
            manager,
            workspace_dir=str(self.work),
            model="fake-model",
        )
        session_id = meta["session_id"]

        with FakeLLMServer([{"content": "继续完成"}]) as server:
            proc, out, err = self.run_cli(
                server,
                "/retry\n/exit\n",
                args=("--resume", session_id),
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("继续完成", out)
            self.assertEqual(len(server.requests), 1)
            messages = server.requests[0]["body"]["messages"]
            self.assertNotIn("call_missing", json.dumps(messages, ensure_ascii=False))
            assistant_tool_calls = [
                call
                for message in messages
                if message.get("role") == "assistant"
                for call in message.get("tool_calls") or []
            ]
            self.assertEqual(
                [call["id"] for call in assistant_tool_calls], ["call_done"]
            )
            self.assertTrue(
                any(
                    message.get("role") == "tool"
                    and message.get("content") == "第一步结果"
                    for message in messages
                )
            )

        record = self.session_store().load(session_id)
        assistant_messages = [
            chunk
            for chunk in record.chunks
            if chunk["type"] == "assistant"
        ]
        self.assertEqual(len(assistant_messages), 2)
        self.assertEqual(
            [
                call["id"]
                for call in assistant_messages[0].get("metadata", {}).get(
                    "tool_calls", []
                )
            ],
            ["call_done"],
        )

    def test_empty_final_response_is_not_retryable_after_resume(self):
        with FakeLLMServer([{"content": ""}]) as server:
            proc, out, err = self.run_cli(server, "问题\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("LLM 无响应", out)
            store = self.session_store()
            record = store.load(store.list_sessions()[0]["session_id"])
            assistant_chunks = [
                chunk for chunk in record.chunks if chunk["type"] == "assistant"
            ]
            self.assertEqual(
                [chunk["content"] for chunk in assistant_chunks],
                [""],
            )
            self.assertTrue(assistant_chunks[0]["metadata"].get("empty_completion"))

            proc, out, err = self.run_cli(
                server, "/retry\n/exit\n", args=("--resume",)
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("[重试] 没有待重试的模型请求", out)
            self.assertEqual(len(server.requests), 1)

    def test_clear_and_new_are_equivalent_aliases(self):
        turns = [
            {"content": "first answer"},
            {"content": "second answer"},
            {"content": "third answer"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "first question\n/clear\nsecond question\n/new\nthird question\n/exit\n",
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertEqual(out.count("[会话] 已开始新会话"), 2)
            self.assertNotIn("History cleared", out)
            self.assertEqual(len(server.requests), 3)

            chats = [request["body"]["messages"] for request in server.requests]
            for messages, question in zip(
                chats, ["first question", "second question", "third question"]
            ):
                self.assertEqual(
                    user_prompts(messages)[-1],
                    {"role": "user", "content": question},
                )
                self.assertTrue(is_reminder(messages[-1]))
            self.assertNotIn("first answer", str(chats[1]))
            self.assertNotIn("second answer", str(chats[2]))

        store = self.session_store()
        self.assertEqual(len(store.list_sessions()), 3)

    def test_missing_key_env_fails_without_calling_gateway(self):
        with FakeLLMServer([{"content": "should not be called"}]) as server:
            proc, out, err = self.run_cli(
                server, "hello\n/exit\n", key=None, key_env="PAW_E2E_ABSENT"
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("PAW_E2E_ABSENT", err)
            self.assertIn("未设置或为空", err)
            self.assertEqual(server.requests, [])

    def test_eof_exits_cleanly_and_persists(self):
        with FakeLLMServer([{"content": "eof reply"}]) as server:
            proc, out, err = self.run_cli(server, "hello before eof\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("eof reply", out)
            self.assertIn("Session ended", out)
            self.assertNotIn("Error: EOF", out)

        sessions = self.session_store().list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["turn_count"], 1)

    def test_terminal_output_enters_context_only_as_tool_result(self):
        marker = "terminal-output-marker"
        turns = [
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_terminal_1",
                        "type": "function",
                        "function": {
                            "name": "run_command",
                            "arguments": json.dumps(
                                {"command": f"echo {marker}", "yield_time_ms": 10000}
                            ),
                        },
                    }
                ]
            },
            {"content": "终端输出已收到"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(server, "run terminal\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertGreaterEqual(len(server.requests), 2)

            messages = server.requests[1]["body"]["messages"]
            tool_messages = [m for m in messages if m.get("role") == "tool"]
            self.assertTrue(tool_messages)
            self.assertIn(marker, str(tool_messages[-1].get("content", "")))
            self.assertIn("Process exited with code 0", str(tool_messages[-1].get("content", "")))
            self.assertNotIn("[当前终端屏幕]", str(messages))

        store = self.session_store()
        record = store.load(store.list_sessions()[0]["session_id"])
        types = [chunk["type"] for chunk in record.chunks]
        self.assertNotIn("shell", types)
        tool_results = [chunk["content"] for chunk in record.chunks if chunk["type"] == "tool_result"]
        self.assertTrue(any(marker in content for content in tool_results))

    def test_context_usage_and_auto_edit_commands(self):
        def exit_turn(call_id):
            return {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "exit_branch", "arguments": "{}"},
                    }
                ]
            }

        turns = [exit_turn("call_exit_1"), exit_turn("call_exit_2")]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(
                server,
                "/context\n/context stats\n/context auto-edit\n"
                "/context auto-edit\n/context stats\n/exit\n",
            )

            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("上下文用量", out)
            self.assertIn("fake-model ·", out)
            self.assertIn("/ 64k tokens", out)
            for label in ("系统提示词", "工具定义", "技能清单", "对话消息", "工具结果"):
                self.assertIn(label, out)
            self.assertIn("已用总计", out)
            self.assertIn("剩余空间", out)
            self.assertIn("估算口径", out)
            self.assertEqual(out.count("[优化结果]"), 2)
            self.assertIn("手动触发次数: 2", out)
            self.assertNotIn("上下文优化失败", out)
            self.assertEqual(len(server.requests), 2)
            for request in server.requests:
                body = request["body"]
                self.assertFalse(body["stream"])
                names = [tool["function"]["name"] for tool in body["tools"]]
                self.assertIn("compress_chunks", names)
                self.assertIn("exit_branch", names)
                self.assertNotIn("read_file", names)

    def test_context_budget_uses_configured_chunk_size(self):
        with FakeLLMServer([]) as server:
            proc, out, err = self.run_cli(
                server,
                "/context\n/exit\n",
                chunk_size=128000,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("/ 128k tokens", out)

    def test_retry_prompt_and_recovery(self):
        turns = [
            {"status": 500, "content": "temporary outage"},
            {"content": "重试成功"},
        ]
        with FakeLLMServer(turns) as server:
            proc, out, err = self.run_cli(server, "你好\n/exit\n")
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{out}\nSTDERR:\n{err}")
            self.assertIn("正在重试模型请求（1/5） · 1s", out)
            self.assertIn("已重试模型请求（1/5）", out)
            self.assertIn("重试成功", out)
            self.assertEqual(len(server.requests), 2)


if __name__ == "__main__":
    unittest.main()
