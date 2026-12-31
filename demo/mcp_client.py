"""Tiny synchronous MCP stdio client (JSON-RPC over newline-delimited stdin/stdout)."""

import json
import os
import subprocess
import sys


class ToolError(Exception):
    def __init__(self, payload: dict):
        self.payload = payload or {}
        err = self.payload.get("error", {})
        self.code = err.get("code", "UNKNOWN")
        self.message = err.get("message", "tool failed")
        self.hint = err.get("hint", "")
        super().__init__(f"[{self.code}] {self.message}" + (f" —— {self.hint}" if self.hint else ""))


class McpClient:
    def __init__(self, project_root: str, packs_dir: str, saves_dir: str, env: dict = None):
        merged = dict(os.environ, PYTHONPATH=project_root, PYTHONIOENCODING="utf-8")
        if env:
            merged.update(env)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "werewolf.server", "--packs-dir", packs_dir, "--saves-dir", saves_dir],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            cwd=project_root,
            env=merged,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._id = 0
        self.tool_calls = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "werewolf-demo", "version": "0.1"}})
        self.notify("notifications/initialized", {})

    def _send(self, obj):
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def notify(self, method, params=None):
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method, params=None):
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MCP server closed the connection")
            msg = json.loads(line)
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"RPC error: {msg['error']}")
                return msg["result"]

    def call(self, _tool_name: str, /, **args):
        self.tool_calls += 1
        res = self.request("tools/call", {"name": _tool_name, "arguments": args})
        payload = json.loads(res["content"][0]["text"])
        if res.get("isError"):
            raise ToolError(payload)
        return payload

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            self.proc.kill()
        finally:
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:  # noqa: BLE001
                        pass
