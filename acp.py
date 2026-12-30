"""Persistent Agent Client Protocol (ACP) client for Antigravity CLI.

Maintains a live `agy acp --stdio` session across turns so Telegram chats
preserve conversation context until explicitly reset with /new.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from typing import Any


class AcpError(RuntimeError):
    pass


class AcpSession:
    def __init__(self, cwd: str, timeout: float = 300.0) -> None:
        self.cwd = cwd
        self.timeout = timeout
        self.session_id: str | None = None
        self.turn_count = 0

        env = dict(os.environ)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
        exe = shutil.which("agy") or "agy"
        self.proc = subprocess.Popen(
            [exe, "acp", "--stdio", "--dangerously-skip-permissions"],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            bufsize=1,
        )
        self._q: queue.Queue[Any] = queue.Queue()
        self._next_id = 0
        threading.Thread(target=self._reader, daemon=True).start()

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def _reader(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._q.put(json.loads(line))
            except json.JSONDecodeError:
                continue
        self._q.put(None)

    def _send(self, message: dict[str, Any]) -> None:
        if not self.alive or self.proc.stdin is None:
            raise AcpError("agy acp process is not running")
        try:
            self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except BrokenPipeError as exc:
            raise AcpError("agy acp pipe closed") from exc

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.time() + self.timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AcpError(f"timeout waiting for {method}")
            try:
                msg = self._q.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if not self.alive:
                    raise AcpError("agy acp exited unexpectedly")
                continue
            if msg is None:
                raise AcpError("agy acp exited unexpectedly")
            if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                if "error" in msg:
                    err = msg["error"]
                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise AcpError(text)
                return msg.get("result") or {}
            if "method" in msg and "id" in msg:
                self._handle_agent_request(msg)

    def _handle_agent_request(self, msg: dict[str, Any]) -> None:
        method = msg.get("method", "")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if method == "session/request_permission":
            options = params.get("options") or []
            pick = next((o.get("optionId") for o in options if o.get("kind") == "allow_always"), None)
            if not pick:
                pick = next((o.get("optionId") for o in options if o.get("kind") == "allow_once"), None)
            if not pick and options:
                pick = options[0].get("optionId")
            if pick:
                self._send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": {"outcome": "selected", "optionId": pick}},
                })
            else:
                self._send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": {"outcome": "cancelled"}},
                })
        else:
            self._send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })

    def ensure_initialized(self) -> str:
        if self.session_id:
            return self.session_id
        self._request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        session = self._request("session/new", {"cwd": self.cwd, "mcpServers": []})
        session_id = session.get("sessionId")
        if not session_id:
            raise AcpError("session/new returned no sessionId")
        self.session_id = session_id
        return session_id

    def prompt(self, text: str) -> str:
        session_id = self.ensure_initialized()
        self._next_id += 1
        req_id = self._next_id
        self._send({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "session/prompt",
            "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
        })
        deadline = time.time() + self.timeout
        chunks: list[str] = []
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AcpError("timeout waiting for session/prompt")
            try:
                msg = self._q.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if not self.alive:
                    raise AcpError("agy acp exited unexpectedly")
                continue
            if msg is None:
                raise AcpError("agy acp exited unexpectedly")
            if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                if "error" in msg:
                    err = msg["error"]
                    template = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise AcpError(template)
                break
            if msg.get("method") == "session/update":
                update = (msg.get("params") or {}).get("update") or {}
                if update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content") or {}
                    if content.get("type") == "text":
                        chunks.append(content.get("text") or "")
            elif "method" in msg and "id" in msg:
                self._handle_agent_request(msg)
        self.turn_count += 1
        return "".join(chunks).strip()

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


class PersistentAcpClient:
    """Thread-safe persistent ACP session manager with automatic recovery."""

    def __init__(self, cwd: str, timeout: float = 300.0) -> None:
        self.cwd = cwd
        self.timeout = timeout
        self._lock = threading.Lock()
        self._session: AcpSession | None = None

    @property
    def is_active(self) -> bool:
        return bool(self._session and self._session.alive and self._session.session_id)

    @property
    def turn_count(self) -> int:
        return self._session.turn_count if self.is_active and self._session else 0

    def reset(self) -> None:
        with self._lock:
            if self._session:
                self._session.close()
                self._session = None

    def ask(self, text: str, first_turn_prefix: str = "", retries: int = 1) -> str:
        with self._lock:
            last: Exception | None = None
            for attempt in range(retries + 1):
                if not self._session or not self._session.alive:
                    if self._session:
                        self._session.close()
                    self._session = AcpSession(cwd=self.cwd, timeout=self.timeout)
                payload = (first_turn_prefix + text) if (self._session.turn_count == 0 and first_turn_prefix) else text
                try:
                    answer = self._session.prompt(payload)
                    if answer:
                        return answer
                    last = AcpError("empty response")
                except Exception as exc:  # noqa: BLE001
                    last = exc
                # Drop broken session before retrying cleanly.
                if self._session:
                    self._session.close()
                    self._session = None
                if attempt < retries:
                    time.sleep(2 * (attempt + 1))
            raise AcpError(str(last) if last else "unknown error")


def ask_antigravity(text: str, cwd: str, timeout: float = 240.0, retries: int = 1) -> str:
    """One-shot helper for standalone tests."""
    client = PersistentAcpClient(cwd=cwd, timeout=timeout)
    try:
        return client.ask(text, retries=retries)
    finally:
        client.reset()
