"""Our own MCP client over Streamable HTTP (user's choice, Day 2: build it, don't import the SDK).

What talking to an MCP server takes, step by step:
  1. POST `initialize` -> the server answers with its protocol version, and may send an
     `Mcp-Session-Id` header. We send that id back on every later request.
  2. POST the notification `notifications/initialized` ("handshake done"). No answer expected.
  3. POST `tools/call` for each tool we use.
Every POST says `Accept: application/json, text/event-stream`: the server may answer with plain
JSON, or with a stream of Server-Sent Events (lines like `data: {...}`) where one event carries our answer.

Used for: the Sim Hours relay (relay.py) and, next, the world's tools (view, ask_person, services...).
"""
import itertools
import json
import threading
import urllib.error
import urllib.request

PROTOCOL = "2025-06-18"


class MCPError(Exception):
    pass


class SessionExpired(MCPError):
    pass


def parse_sse(text, want_id):
    """Find the JSON-RPC answer with id == want_id inside a Server-Sent Events body.

    Events are separated by a blank line; each `data:` line carries part of the event's JSON.
    The stream may also carry other messages (progress, logs): we skip anything that isn't our answer.
    """
    for block in text.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(l[5:].lstrip() for l in block.split("\n") if l.startswith("data:"))
        if not data:
            continue
        try:
            msg = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get("id") == want_id and ("result" in msg or "error" in msg):
            return msg
    raise MCPError("no answer with our id in the event stream")


class Client:
    def __init__(self, url, token, name="verified-delivery-harness"):
        self.url, self.token, self.name = url, token, name
        self.session = None
        self._ids = itertools.count(1)
        self._lock = threading.Lock()  # one handshake at a time when several pollers share the client

    # ------------------------------------------------------------------ raw HTTP
    def _post(self, msg, timeout):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": f"Bearer {self.token}", "MCP-Protocol-Version": PROTOCOL}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        req = urllib.request.Request(self.url, data=json.dumps(msg).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:500]
            if e.code == 404:  # the server doesn't know (or no longer knows) our session
                raise SessionExpired(f"session gone (404): {body}")
            if e.code in (401, 403):
                raise MCPError(f"refused ({e.code}): check the key. {body}")
            raise MCPError(f"HTTP {e.code}: {body}")

    def _request(self, method, params=None, timeout=30):
        mid = next(self._ids)
        msg = {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}
        status, headers, body = self._post(msg, timeout)
        if "text/event-stream" in headers.get("content-type", ""):
            answer = parse_sse(body, mid)
        else:
            answer = json.loads(body)
        if "error" in answer:
            raise MCPError(f"{method}: {answer['error']}")
        return answer["result"], headers

    # ------------------------------------------------------------------ MCP
    def connect(self, stale=None):
        """Handshake. With several pollers sharing one client, only the first one to notice an expired
        session (`stale`) shakes hands again; the others just use the new session."""
        with self._lock:
            if stale is not None and self.session != stale:
                return None  # someone else already reconnected
            mid = next(self._ids)
            init = {"jsonrpc": "2.0", "id": mid, "method": "initialize", "params": {
                "protocolVersion": PROTOCOL, "capabilities": {},
                "clientInfo": {"name": self.name, "version": "0.1.0"}}}
            saved, self.session = self.session, None  # the handshake itself is sent without a session
            try:
                status, headers, body = self._post(init, 30)
            except Exception:
                self.session = saved
                raise
            answer = parse_sse(body, mid) if "text/event-stream" in headers.get("content-type", "") else json.loads(body)
            if "error" in answer:
                raise MCPError(f"initialize: {answer['error']}")
            new_session = headers.get("mcp-session-id")
            self.session = new_session  # swapped in only once it exists
            self.server = answer["result"].get("serverInfo", {})
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, 10)
            return answer["result"]

    def list_tools(self):
        return [t["name"] for t in self.tools()]

    def tools(self):
        """Every tool with its description and inputSchema (the field names its arguments must use)."""
        return self._call_with_retry("tools/list", {}, 30)["tools"]

    def call(self, tool, args=None, timeout=60):
        """Call one tool; return its structured result (or the JSON in its text, or the text)."""
        result = self._call_with_retry("tools/call", {"name": tool, "arguments": args or {}}, timeout)
        if result.get("isError"):
            raise MCPError(f"{tool}: {_text(result)}")
        if "structuredContent" in result:
            return result["structuredContent"]
        text = _text(result)
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text

    def _call_with_retry(self, method, params, timeout):
        if not hasattr(self, "server"):
            self.connect()
        used = self.session
        try:
            return self._request(method, params, timeout)[0]
        except SessionExpired:
            self.connect(stale=used)  # the server forgot us: shake hands again (once), then retry once
            return self._request(method, params, timeout)[0]


def _text(result):
    return "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
