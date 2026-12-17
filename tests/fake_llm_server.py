"""本机回环的 OpenAI 兼容流式假服务，供集成测试使用，不访问外部网络。"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self._send_json(200, {"data": [{"id": "fake-model"}]})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid json"})
            return
        if self.path.split("?")[0].endswith("/embeddings"):
            self._send_json(
                200,
                {"data": [{"embedding": [0.1, 0.2, 0.3], "index": 0}]},
            )
            return
        if not self.path.split("?")[0].endswith("/chat/completions"):
            self._send_json(404, {"error": "not found"})
            return

        with self.server.state.lock:
            self.server.state.requests.append(
                {
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                }
            )
            turn = (
                self.server.state.turns.pop(0)
                if self.server.state.turns
                else {"content": "done"}
            )

        status = int(turn.get("status", 200))
        if status != 200:
            self._send_json(
                status,
                turn.get("response", {"error": turn.get("content", "error")}),
            )
            return

        if not body.get("stream"):
            message = {"role": "assistant", "content": turn.get("content", "")}
            if turn.get("reasoning"):
                message["reasoning_content"] = turn["reasoning"]
            if turn.get("tool_calls"):
                message["tool_calls"] = turn["tool_calls"]
            self._send_json(
                200,
                {
                    "id": "fake",
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": turn.get("finish_reason", "stop"),
                        }
                    ],
                    "usage": turn.get("usage")
                    or {"prompt_tokens": 10, "completion_tokens": 5},
                },
            )
            return

        events = []
        reasoning = turn.get("reasoning")
        if reasoning:
            events.append(
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"reasoning_content": reasoning},
                            "finish_reason": None,
                        }
                    ]
                }
            )
        for tool_call in turn.get("tool_calls") or []:
            events.append(
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"tool_calls": [tool_call]},
                            "finish_reason": None,
                        }
                    ]
                }
            )
        content = turn.get("content")
        if content:
            for piece in turn.get("content_pieces") or [content]:
                events.append(
                    {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": piece},
                                "finish_reason": None,
                            }
                        ]
                    }
                )
        events.append(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": turn.get(
                            "finish_reason",
                            "tool_calls" if turn.get("tool_calls") else "stop",
                        ),
                    }
                ],
                "usage": turn.get("usage")
                or {"prompt_tokens": 10, "completion_tokens": 5},
            }
        )

        data = b"".join(
            ("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode(
                "utf-8"
            )
            for event in events
        )
        data += b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()


class _State:
    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        self.lock = threading.Lock()


class FakeLLMServer:
    """启动一个只监听 127.0.0.1 随机端口的脚本化模型服务。"""

    def __init__(self, turns):
        self.state = _State(turns)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.state = self.state
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self):
        host, port = self.httpd.server_address
        return f"http://{host}:{port}/v1"

    @property
    def requests(self):
        return list(self.state.requests)

    def add_turns(self, *turns):
        with self.state.lock:
            self.state.turns.extend(turns)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
