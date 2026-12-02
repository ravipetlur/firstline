"""A localhost stand-in for the Anthropic Messages API, for the adapter's canary self-test.

It binds 127.0.0.1 only and answers a fixed script, whatever the model asked for:
- a request that offers the Read tool and holds no tool result yet gets a `tool_use` of Read
  on the planted file;
- a request whose last turn carries that Read's result gets a `tool_use` of the CLI's
  StructuredOutput tool with a fixed answer;
- anything else (side requests, the turn after the answer) gets a short text reply.

Every Messages request body is recorded, so the canary can check exactly what the model
would have been sent. Nothing here reaches the network.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

READ_ID = "toolu_canary_read"
ANSWER_ID = "toolu_canary_answer"
_STRUCTURED_OUTPUT = "StructuredOutput"


class MessagesStub:
    """Context manager: serves the script on 127.0.0.1 and records request bodies."""

    def __init__(self, read_path: str, answer: Mapping[str, object], model: str) -> None:
        self._read_path = read_path
        self._answer = dict(answer)
        self._model = model
        self._lock = threading.Lock()
        self._requests: list[dict[str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("stub not started")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._requests)

    def __enter__(self) -> MessagesStub:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (http.server's naming)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                path = self.path.split("?", 1)[0]
                if path.endswith("/count_tokens"):
                    self._json(200, {"input_tokens": 1})
                    return
                if not path.endswith("/v1/messages"):
                    self._json(404, {"type": "error", "error": {"type": "not_found_error"}})
                    return
                try:
                    body = cast(dict[str, Any], json.loads(raw or b"{}"))
                except ValueError:
                    self._json(400, {"type": "error", "error": {"type": "invalid_request"}})
                    return
                stub.record(body)
                message = stub.reply(body)
                if body.get("stream"):
                    self._stream(message)
                else:
                    self._json(200, message)

            def do_GET(self) -> None:  # noqa: N802
                self._json(404, {"type": "error", "error": {"type": "not_found_error"}})

            def log_message(self, format: str, *args: Any) -> None:  # silence stderr
                return

            def _json(self, status: int, payload: object) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("request-id", "req_canary")
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, message: dict[str, Any]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("request-id", "req_canary")
                self.end_headers()
                for event, data in _events(message):
                    chunk = f"event: {event}\ndata: {json.dumps(data)}\n\n"
                    self.wfile.write(chunk.encode())
                self.wfile.flush()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def record(self, body: dict[str, Any]) -> None:
        with self._lock:
            self._requests.append(body)

    def reply(self, body: Mapping[str, Any]) -> dict[str, Any]:
        tools = {
            str(cast(Mapping[str, object], t).get("name"))
            for t in cast(list[object], body.get("tools") or [])
            if isinstance(t, Mapping)
        }
        results = tool_result_ids(body)
        if READ_ID in results and ANSWER_ID not in results and _STRUCTURED_OUTPUT in tools:
            return self._message(
                {"type": "tool_use", "id": ANSWER_ID, "name": _STRUCTURED_OUTPUT, "input": {}},
                self._answer,
                "tool_use",
            )
        if "Read" in tools and not results:
            return self._message(
                {"type": "tool_use", "id": READ_ID, "name": "Read", "input": {}},
                {"file_path": self._read_path},
                "tool_use",
            )
        return self._message({"type": "text", "text": "Done."}, None, "end_turn")

    def _message(
        self, block: dict[str, Any], tool_input: dict[str, Any] | None, stop: str
    ) -> dict[str, Any]:
        if tool_input is not None:
            block = {**block, "input": tool_input}
        return {
            "id": f"msg_canary_{len(self._requests)}",
            "type": "message",
            "role": "assistant",
            "model": self._model,
            "content": [block],
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        }


def _tool_results(body: Mapping[str, Any]) -> list[Mapping[str, object]]:
    found: list[Mapping[str, object]] = []
    for message in cast(list[object], body.get("messages") or []):
        content = (
            cast(Mapping[str, object], message).get("content")
            if isinstance(message, Mapping)
            else None
        )
        if not isinstance(content, list):
            continue
        for block in cast(list[object], content):
            if isinstance(block, Mapping):
                entry = cast(Mapping[str, object], block)
                if entry.get("type") == "tool_result":
                    found.append(entry)
    return found


def tool_result_ids(body: Mapping[str, Any]) -> set[str]:
    """The tool_use ids whose results a Messages request carries."""
    return {str(entry.get("tool_use_id")) for entry in _tool_results(body)}


def tool_result_texts(body: Mapping[str, Any], tool_use_id: str) -> list[str]:
    """The text the request carries as the result of one tool call (what the model sees)."""
    texts: list[str] = []
    for entry in _tool_results(body):
        if entry.get("tool_use_id") != tool_use_id:
            continue
        content = entry.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for item in cast(list[object], content):
                if isinstance(item, Mapping):
                    text = cast(Mapping[str, object], item).get("text")
                    texts.append(text if isinstance(text, str) else json.dumps(item))
    return texts


def _events(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    start: dict[str, Any] = {**message, "content": [], "stop_reason": None}
    block = dict(cast(dict[str, Any], message["content"][0]))
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": start}),
    ]
    if block["type"] == "tool_use":
        tool_input = block.pop("input")
        events += [
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {**block, "input": {}},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(tool_input)},
                },
            ),
        ]
    else:
        events += [
            (
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {**block, "text": ""}},
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": block["text"]},
                },
            ),
        ]
    events += [
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                "usage": {"output_tokens": 5},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return events
