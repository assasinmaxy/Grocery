"""Minimal MCP-over-HTTP JSON-RPC client."""
from __future__ import annotations
import json, re, time, urllib.request, urllib.error
from typing import Any, Dict, Optional

class MCPError(RuntimeError):
    pass

class MCPClient:
    def __init__(self, url: str, headers: Dict[str, str] | None = None, timeout: float = 30.0):
        self.url = url
        self.headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": "2025-06-18"}
        if headers:
            self.headers.update(headers)
        self.timeout = timeout
        self._id = 0
        self._session_id = None
        self._initialized = False

    def _raw(self, payload: dict) -> Dict[str, Any]:
        h = dict(self.headers)
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        data = json.dumps(payload).encode()
        body = ""
        for attempt in range(4):
            req = urllib.request.Request(self.url, data=data, headers=h)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    sid = r.headers.get("Mcp-Session-Id")
                    if sid:
                        self._session_id = sid
                    body = r.read().decode()
                break
            except urllib.error.HTTPError as e:
                err_body = e.read().decode(errors="ignore")
                if e.code == 429 and attempt < 3:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    try:
                        wait = float(ra) if ra else (0.8 * (2 ** attempt))
                    except ValueError:
                        wait = 0.8 * (2 ** attempt)
                    time.sleep(min(wait, 5.0))
                    continue
                raise MCPError(f"HTTP {e.code}: {err_body[:300]}") from e
        # SSE framing
        if body.lstrip().startswith("data:"):
            lines = [re.sub(r"^data:\s*", "", l) for l in body.splitlines() if l.startswith("data:")]
            body = "\n".join(lines)
        try:
            return json.loads(body)
        except Exception as e:
            raise MCPError(f"Bad JSON from MCP: {body[:300]}") from e

    def _request(self, method: str, params: dict | None = None) -> Dict[str, Any]:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            payload["params"] = params
        resp = self._raw(payload)
        if "error" in resp:
            raise MCPError(str(resp["error"]))
        return resp.get("result", {})

    def initialize(self) -> Dict[str, Any]:
        res = self._request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "grocery", "version": "1.0"}})
        self._initialized = True
        # notification
        try:
            self._raw({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            pass
        return res

    def list_tools(self):
        if not self._initialized:
            self.initialize()
        return self._request("tools/list", {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict | None = None) -> Any:
        if not self._initialized:
            self.initialize()
        res = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        # unwrap content[0].text -> JSON if possible
        content = res.get("content") or []
        texts = [c.get("text", "") for c in content if c.get("type") == "text"]
        raw = "\n".join(texts)
        try:
            return json.loads(raw)
        except Exception:
            return {"text": raw, "raw": res}

import re
