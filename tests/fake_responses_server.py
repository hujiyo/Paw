"""本机回环的 Responses 协议假服务，支持按 previous_response_id 续链。"""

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

    def _send_sse(self, events):
        data = b"".join(
            (
                f"event: {event['type']}\n"
                + "data: "
                + json.dumps(event, ensure_ascii=False)
                + "\n\n"
            ).encode("utf-8")
            for event in events
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json(400, {"error": {"message": "invalid json"}})
            return
        if not self.path.split("?")[0].endswith("/responses"):
            self._send_json(404, {"error": {"message": "not found"}})
            return

        state = self.server.state
        with state.lock:
            state.requests.append({
                "path": self.path,
                "headers": dict(self.headers),
                "body": body,
            })
            previous_id = body.get("previous_response_id")
            if previous_id and previous_id not in state.response_ids:
                self._send_json(404, {
                    "error": {
                        "message": f"Previous response not found: {previous_id}",
                        "type": "invalid_request_error",
                    }
                })
                return
            turn = (
                state.turns.pop(0)
                if state.turns
                else {"content": "done"}
            )

        status = int(turn.get("status", 200))
        if status != 200:
            self._send_json(
                status,
                turn.get("response", {"error": {"message": "server error"}}),
            )
            return

        response_id = turn.get("id") or f"resp_fake_{state.next_id}"
        with state.lock:
            state.next_id += 1
            if body.get("store", True):
                state.response_ids.add(response_id)
            if turn.get("forget_response"):
                state.response_ids.discard(response_id)

        output = []
        if turn.get("reasoning"):
            output.append({
                "id": f"rs_{response_id}",
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": turn["reasoning"]}],
            })
        tool_calls = turn.get("tool_calls") or []
        if turn.get("content") or not tool_calls:
            output.append({
                "id": f"msg_{response_id}",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{
                    "type": "output_text",
                    "text": turn.get("content", ""),
                }],
            })
        for index, call in enumerate(tool_calls):
            output.append({
                "id": f"fc_{response_id}_{index}",
                "type": "function_call",
                "call_id": call["call_id"],
                "name": call["name"],
                "arguments": call.get("arguments", "{}"),
                "status": "completed",
            })
        response_data = {
            "id": response_id,
            "object": "response",
            "status": "completed",
            "output": output,
            "usage": turn.get("usage") or {
                "input_tokens": 10,
                "output_tokens": 5,
            },
        }
        if not body.get("stream"):
            self._send_json(200, response_data)
            return

        events = []
        if turn.get("reasoning"):
            events.append({
                "type": "response.reasoning_summary_text.delta",
                "delta": turn["reasoning"],
            })
        if turn.get("content"):
            events.append({
                "type": "response.output_text.delta",
                "delta": turn["content"],
            })
        events.append({"type": "response.completed", "response": response_data})
        self._send_sse(events)


class _State:
    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        self.response_ids = set()
        self.next_id = 1
        self.lock = threading.Lock()


class FakeResponsesServer:
    """启动一个只监听 127.0.0.1 随机端口的脚本化 Responses 服务。"""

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
