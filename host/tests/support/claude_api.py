"""A scripted Anthropic Messages API on loopback, for the bundled Claude CLI (plan 0060)."""

from __future__ import annotations

import json
import secrets
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

type ToolUse = tuple[str, dict[str, Any]]


class ScriptedMessages:
    """Answers each agent request with the next tool call of ``script``, then with text.

    ``results`` holds the ``tool_result`` blocks of the newest request: what the CLI let the
    model see.
    """

    def __init__(self, script: Sequence[ToolUse]) -> None:
        self._left = list(script)
        self.results: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> ScriptedMessages:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def respond(self, body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """The server-sent events for one request."""
        use: ToolUse | None = None
        if body.get("tools"):  # the CLI's own side requests have none
            self.results = [
                block
                for message in body["messages"]
                if isinstance(message["content"], list)
                for block in message["content"]
                if block.get("type") == "tool_result"
            ]
            use = self._left.pop(0) if self._left else None
        usage = {"input_tokens": 1, "output_tokens": 1}
        message = {
            "id": "msg_fixture",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }
        if use is None:
            block: dict[str, Any] = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": "done"}
        else:
            name, args = use
            call_id = f"toolu_{secrets.token_hex(8)}"
            block = {"type": "tool_use", "id": call_id, "name": name, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(args)}
        stop = {"stop_reason": "end_turn" if use is None else "tool_use", "stop_sequence": None}
        return [
            ("message_start", {"message": message}),
            ("content_block_start", {"index": 0, "content_block": block}),
            ("content_block_delta", {"index": 0, "delta": delta}),
            ("content_block_stop", {"index": 0}),
            ("message_delta", {"delta": stop, "usage": usage}),
            ("message_stop", {}),
        ]


def _handler(api: ScriptedMessages) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_error(404)

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])) or b"{}")
            if "count_tokens" in self.path:
                self._reply("application/json", b'{"input_tokens": 1}')
                return
            lines = [
                f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n"
                for name, data in api.respond(body)
            ]
            self._reply("text/event-stream", "".join(lines).encode())

        def _reply(self, kind: str, body: bytes) -> None:
            self.send_response(200)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler
