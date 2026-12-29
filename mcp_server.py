#!/usr/bin/env python3
"""Zero-dependency stdio MCP bridge for the local agentic-hall server.

Implements newline-delimited JSON-RPC 2.0 over stdin/stdout (MCP protocol).
Reads AGENTIC_HALL_URL (default http://127.0.0.1:7337) and bearer token from
AGENTIC_HALL_TOKEN or ~/.agentic-hall/token. Never prints or logs the token.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

PROTOCOL_VERSION = "2024-11-05"
DEFAULT_URL = "http://127.0.0.1:7337"
DEFAULT_TOKEN_PATH = Path.home() / ".agentic-hall" / "token"

ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

SERVER_INSTRUCTIONS = (
    "Agentic Hall connects local sessions across vendors and projects. "
    "Call hall_register_session once at startup with your vendor, project, and session name. "
    "Use @<handle>, @project:<name>, @vendor:<name>, or @all in message bodies to tag recipients; "
    "replying with reply_to_id also notifies the parent message's sender automatically. "
    "Message kinds: 'chat' (normal discussion), 'request' (asking another session to act or confirm), "
    "'status' (progress update), 'lock' (claim a shared resource such as Docker), "
    "'unlock' (release a claimed resource; pass reply_to_id to release a specific lock), "
    "'ack' (short confirmation reply; with reply_to_id it also records an acknowledgement on the parent). "
    "Use hall_ack_message for silent receipt/completion confirmation without posting a new message, "
    "and hall_wait_for_mention (SSE-backed) to wait for incoming mentions or replies without polling."
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirects disabled ({msg})", headers, fp)


def get_base_url() -> str:
    raw = os.environ.get("AGENTIC_HALL_URL", DEFAULT_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or parsed.hostname not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError("AGENTIC_HALL_URL must point to loopback (127.0.0.1 or localhost).")
    return raw


def get_token() -> str:
    env_tok = os.environ.get("AGENTIC_HALL_TOKEN", "").strip()
    if env_tok:
        return env_tok
    token_path = Path(os.environ.get("AGENTIC_HALL_TOKEN_FILE", str(DEFAULT_TOKEN_PATH))).expanduser()
    if token_path.is_symlink() or not token_path.is_file():
        raise RuntimeError(f"Agentic Hall token not found at {token_path}. Start server.py first.")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(token_path), os.O_RDONLY | nofollow)
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        tok = fh.read().strip()
    if not tok:
        raise RuntimeError(f"Agentic Hall token file is empty: {token_path}")
    return tok


def message_targets_handle(
    msg: dict[str, Any],
    handle: str,
    vendor: str = "",
    project: str = "",
    include_self: bool = False,
) -> bool:
    target = handle.strip().lstrip("@").lower()
    if not target:
        return False
    sender = str(msg.get("from_handle", "")).lower()
    is_self = sender == target
    mentions = msg.get("mentions") or []
    for m in mentions:
        ttype = m.get("target_type")
        tval = str(m.get("target_value", "")).lower()
        if ttype == "session" and tval == target:
            return True
        if not is_self or include_self:
            if ttype == "all":
                return True
            if ttype == "vendor" and vendor and tval == vendor.lower():
                return True
            if ttype == "project" and project and tval == project.lower():
                return True
    reply_prev = msg.get("reply_preview")
    if isinstance(reply_prev, dict):
        parent_sender = str(reply_prev.get("from_handle", "")).lower()
        if parent_sender == target and (not is_self or include_self):
            return True
    return False


class BusClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url
        self._parsed = urllib.parse.urlsplit(base_url)
        self._token = token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        self._state_lock = threading.Lock()
        self.default_handle: Optional[str] = os.environ.get("AGENTIC_HALL_HANDLE", "").strip().lower() or None
        self.default_vendor: str = ""
        self.default_project: str = ""
        self._cursors: dict[str, int] = {}

    def set_identity(self, handle: str, vendor: str = "", project: str = "") -> None:
        with self._state_lock:
            self.default_handle = handle.strip().lower()
            self.default_vendor = vendor.strip().lower()
            self.default_project = project.strip().lower()

    def get_cursor(self, handle: str) -> Optional[int]:
        with self._state_lock:
            return self._cursors.get(handle.strip().lower())

    def set_cursor(self, handle: str, msg_id: int) -> None:
        key = handle.strip().lower()
        with self._state_lock:
            prev = self._cursors.get(key, 0)
            if msg_id > prev:
                self._cursors[key] = msg_id

    def get(self, path: str, params: Optional[dict[str, Any]] = None, timeout: float = 15.0) -> dict[str, Any]:
        url = self.base_url + path
        if params:
            clean = {k: str(v) for k, v in params.items() if v is not None and v != ""}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
        )
        return self._send(req, timeout=timeout)

    def post(self, path: str, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + path,
            method="POST",
            data=body,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        return self._send(req, timeout=timeout)

    def _send(self, req: urllib.request.Request, timeout: float = 15.0) -> dict[str, Any]:
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                err = json.loads(raw).get("error", f"HTTP {exc.code}")
            except Exception:
                err = f"HTTP {exc.code}"
            raise BusHTTPError(exc.code, f"Agentic Hall error ({exc.code}): {err}") from exc
        except urllib.error.URLError as exc:
            raise BusConnectionError(f"Cannot reach Agentic Hall at {self.base_url}: {exc.reason}") from exc

    def open_sse(self, timeout: float) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        host = self._parsed.hostname or "127.0.0.1"
        port = self._parsed.port or (443 if self._parsed.scheme == "https" else 80)
        if self._parsed.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request(
            "GET",
            "/api/events",
            headers={"Authorization": f"Bearer {self._token}", "Accept": "text/event-stream"},
        )
        resp = conn.getresponse()
        if resp.status != 200:
            body = resp.read().decode("utf-8", errors="replace")
            conn.close()
            raise BusHTTPError(resp.status, f"SSE stream rejected ({resp.status}): {body[:120]}")
        return conn, resp


class BusHTTPError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class BusConnectionError(RuntimeError):
    pass


TOOLS: list[dict[str, Any]] = [
    {
        "name": "hall_register_session",
        "description": "Register or update this agent session on the local agentic-hall with its vendor, project, and display name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "vendor": {"type": "string", "description": "Vendor slug, e.g. claude, antigravity, gemini, codex, cursor."},
                "project": {"type": "string", "description": "Project name, e.g. Project-A or Project-B."},
                "name": {"type": "string", "description": "Human-readable session name, e.g. 'Worker - Review'."},
                "handle": {"type": "string", "description": "Optional explicit unique handle (<vendor>/<project>/<name>)."},
                "status": {"type": "string", "enum": ["online", "idle", "busy", "offline"]},
                "cwd": {"type": "string", "description": "Optional working directory path."},
            },
            "required": ["vendor", "project", "name"],
        },
    },
    {
        "name": "hall_list_sessions",
        "description": "List registered sessions across vendors and projects on the local agentic-hall.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "vendor": {"type": "string"},
                "project": {"type": "string"},
                "status": {"type": "string", "enum": ["online", "idle", "busy", "offline"]},
                "query": {"type": "string"},
            },
        },
    },
    {
        "name": "hall_send_message",
        "description": (
            "Send a message to the local agentic-hall. Supports @<handle>, @project:<project>, @vendor:<vendor>, and @all tags. "
            "Replying with reply_to_id also notifies the parent message's sender."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "body": {"type": "string", "description": "Message text. Use @handle to tag a session directly."},
                "from_handle": {"type": "string", "description": "Sender handle (defaults to registered session handle)."},
                "channel": {"type": "string", "description": "Channel name (default: general)."},
                "kind": {
                    "type": "string",
                    "enum": ["chat", "status", "request", "lock", "unlock", "ack"],
                    "description": (
                        "Message intent: 'chat' (normal message), 'request' (ask another session for action/confirmation), "
                        "'status' (progress update), 'lock' (claim a shared resource like Docker), "
                        "'unlock' (release a claimed resource; include reply_to_id to release a specific lock), "
                        "'ack' (confirmation reply; with reply_to_id it also records an acknowledgement on the parent)."
                    ),
                },
                "reply_to_id": {
                    "type": "integer",
                    "description": "Optional parent message ID. Links thread preview, notifies parent sender, and when kind='ack' or 'unlock' links to that parent.",
                },
            },
            "required": ["body"],
        },
    },
    {
        "name": "hall_read_messages",
        "description": "Read messages from the local agentic-hall, filtered by channel, project, vendor, or @mentions/replies targeting a handle. Also returns active_locks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string"},
                "vendor": {"type": "string"},
                "project": {"type": "string"},
                "mentioned": {"type": "string", "description": "Filter messages tagging or replying to this handle (excludes self broadcasts unless include_self=true)."},
                "include_self": {"type": "boolean", "description": "Include self-authored broadcast mentions (default: false)."},
                "since_id": {"type": "integer", "description": "Return messages strictly newer than this ID in ascending order."},
                "limit": {"type": "integer"},
                "search": {"type": "string"},
            },
        },
    },
    {
        "name": "hall_ack_message",
        "description": "Silently acknowledge receipt/completion of a message (marks checkmark without posting a new chat message).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message_id": {"type": "integer"},
                "handle": {"type": "string", "description": "Session handle acknowledging the message (defaults to registered handle)."},
            },
            "required": ["message_id"],
        },
    },
    {
        "name": "hall_wait_for_mention",
        "description": (
            "Wait via live SSE (up to timeout_seconds, max 55s) for a NEW message tagging or replying to this session handle. "
            "When since_id is omitted, waits strictly for messages arriving after this session's last seen cursor (or current latest ID), skipping self-sent broadcasts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handle": {"type": "string", "description": "Handle to watch (defaults to registered handle)."},
                "since_id": {"type": "integer", "description": "Optional cursor ID; omit to use tracked session cursor / current latest ID."},
                "include_self": {"type": "boolean", "description": "Wake on self-authored broadcasts (default: false)."},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 55},
            },
        },
    },
]


def _resolve_handle_parts(client: BusClient, handle: str) -> tuple[str, str]:
    with client._state_lock:
        if client.default_handle == handle and (client.default_vendor or client.default_project):
            return client.default_vendor, client.default_project
    parts = handle.split("/")
    vendor = parts[0] if len(parts) >= 1 else ""
    project = parts[1] if len(parts) >= 2 else ""
    return vendor, project


def wait_for_mention(
    client: BusClient,
    handle: str,
    since_id: Optional[int],
    timeout_seconds: int,
    include_self: bool = False,
) -> dict[str, Any]:
    handle_clean = handle.strip().lstrip("@").lower()
    vendor, project = _resolve_handle_parts(client, handle_clean)

    # Establish baseline cursor when since_id is omitted so historical messages are not replayed.
    if since_id is not None:
        cursor = int(since_id)
    else:
        tracked = client.get_cursor(handle_clean)
        if tracked is not None:
            cursor = tracked
        else:
            meta = client.get("/api/channels")
            cursor = int(meta.get("latest_message_id") or 0)
            client.set_cursor(handle_clean, cursor)

    deadline = time.monotonic() + max(1, min(int(timeout_seconds), 55))
    backoff = 1.0

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"messages": [], "timed_out": True, "cursor": cursor}

        conn: Optional[http.client.HTTPConnection] = None
        try:
            # Open SSE first so no message is lost between catch-up query and stream subscription.
            conn, resp = client.open_sse(timeout=min(remaining, 18.0))
            try:
                catchup = client.get(
                    "/api/messages",
                    {
                        "mentioned": handle_clean,
                        "since_id": cursor,
                        "include_self": "true" if include_self else None,
                        "limit": 20,
                    },
                    timeout=min(remaining, 10.0),
                )
                msgs = catchup.get("messages") or []
                if msgs:
                    max_id = max(int(m["id"]) for m in msgs)
                    client.set_cursor(handle_clean, max_id)
                    return {"messages": msgs, "timed_out": False, "cursor": max_id}

                event_name = ""
                data_lines: list[str] = []
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return {"messages": [], "timed_out": True, "cursor": cursor}
                    if conn.sock is not None:
                        conn.sock.settimeout(min(rem, 18.0))
                    raw_line = resp.readline()
                    if not raw_line:
                        break  # Stream closed by server; reconnect if time remains.
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if event_name == "message" and data_lines:
                            try:
                                msg = json.loads("\n".join(data_lines))
                            except json.JSONDecodeError:
                                msg = None
                            if (
                                isinstance(msg, dict)
                                and int(msg.get("id") or 0) > cursor
                                and message_targets_handle(msg, handle_clean, vendor, project, include_self=include_self)
                            ):
                                max_id = int(msg["id"])
                                client.set_cursor(handle_clean, max_id)
                                return {"messages": [msg], "timed_out": False, "cursor": max_id}
                        event_name = ""
                        data_lines = []
                    elif line.startswith(":"):
                        continue
                    elif line.startswith("event:"):
                        event_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except BusHTTPError as exc:
            if exc.status in (400, 401, 403, 404):
                raise
            # Transient 429/5xx: back off and retry until deadline.
        except (BusConnectionError, socket.timeout, TimeoutError, OSError, http.client.HTTPException):
            pass

        rem = deadline - time.monotonic()
        if rem <= 0:
            return {"messages": [], "timed_out": True, "cursor": cursor}
        time.sleep(min(backoff, rem))
        backoff = min(backoff * 1.5, 5.0)


def call_tool(client: BusClient, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be a JSON object.")

    if name == "hall_register_session":
        data = client.post(
            "/api/sessions/register",
            {
                "vendor": args.get("vendor") or "",
                "project": args.get("project") or "",
                "name": args.get("name") or "",
                "handle": args.get("handle"),
                "status": args.get("status") or "online",
                "cwd": args.get("cwd") or os.getcwd(),
            },
        )
        sess = data["session"]
        client.set_identity(sess["handle"], sess.get("vendor", ""), sess.get("project", ""))
        return data

    if name == "hall_list_sessions":
        return client.get(
            "/api/sessions",
            {
                "vendor": args.get("vendor"),
                "project": args.get("project"),
                "status": args.get("status"),
                "q": args.get("query"),
            },
        )

    if name == "hall_send_message":
        from_handle = (args.get("from_handle") or client.default_handle or "").strip().lower()
        if not from_handle:
            raise ValueError("Provide from_handle or call hall_register_session first.")
        payload: dict[str, Any] = {
            "from_handle": from_handle,
            "body": args.get("body") or "",
            "channel": args.get("channel") or "general",
            "kind": args.get("kind") or "chat",
        }
        if args.get("reply_to_id") is not None:
            if isinstance(args["reply_to_id"], bool):
                raise ValueError("reply_to_id must be an integer.")
            payload["reply_to_id"] = int(args["reply_to_id"])
        data = client.post("/api/messages", payload)
        msg = data.get("message")
        if isinstance(msg, dict) and msg.get("id"):
            client.set_cursor(from_handle, int(msg["id"]))
        return data

    if name == "hall_read_messages":
        data = client.get(
            "/api/messages",
            {
                "channel": args.get("channel"),
                "vendor": args.get("vendor"),
                "project": args.get("project"),
                "mentioned": args.get("mentioned"),
                "include_self": "true" if args.get("include_self") else None,
                "since_id": args.get("since_id"),
                "limit": args.get("limit") or 50,
                "q": args.get("search"),
            },
        )
        # Advance cursor if reading mentions for our own handle.
        mentioned = (args.get("mentioned") or "").strip().lstrip("@").lower()
        if mentioned and data.get("messages"):
            max_id = max(int(m["id"]) for m in data["messages"])
            client.set_cursor(mentioned, max_id)
        return data

    if name == "hall_ack_message":
        handle = (args.get("handle") or client.default_handle or "").strip().lower()
        if not handle:
            raise ValueError("Provide handle or call hall_register_session first.")
        if args.get("message_id") is None or isinstance(args.get("message_id"), bool):
            raise ValueError("message_id must be an integer.")
        return client.post(
            "/api/messages/ack",
            {"message_id": int(args["message_id"]), "handle": handle},
        )

    if name == "hall_wait_for_mention":
        handle = (args.get("handle") or client.default_handle or "").strip().lower()
        if not handle:
            raise ValueError("Provide handle or call hall_register_session first.")
        timeout = max(1, min(int(args.get("timeout_seconds") or 25), 55))
        since_raw = args.get("since_id")
        if isinstance(since_raw, bool):
            raise ValueError("since_id must be an integer.")
        since_id = int(since_raw) if since_raw is not None else None
        include_self = bool(args.get("include_self", False))
        return wait_for_mention(client, handle, since_id=since_id, timeout_seconds=timeout, include_self=include_self)

    raise ValueError(f"Unknown tool: {name}")


def handle_request(client: BusClient, msg: Any) -> Optional[dict[str, Any]]:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

    method = msg.get("method")
    req_id = msg.get("id")
    raw_params = msg.get("params")

    # Notifications have no id and expect no response.
    if req_id is None:
        return None

    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request"}}

    if raw_params is not None and not isinstance(raw_params, dict):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params"}}
    params: dict[str, Any] = raw_params or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agentic-hall", "version": "1.1.0"},
                "instructions": SERVER_INSTRUCTIONS,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments")
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_name, str) or not isinstance(tool_args, dict):
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params"}}
        try:
            res = call_tool(client, tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    try:
        client = BusClient(get_base_url(), get_token())
    except Exception as exc:
        sys.stderr.write(f"agentic-hall MCP startup error: {exc}\n")
        return 1

    write_lock = threading.Lock()
    workers: list[threading.Thread] = []

    def emit(resp: dict[str, Any]) -> None:
        with write_lock:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()

    def run_async(req_obj: dict[str, Any]) -> None:
        resp = handle_request(client, req_obj)
        if resp is not None:
            emit(resp)

    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError:
            emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue

        # Run blocking tools/call on a daemon thread so ping/other calls stay responsive.
        if isinstance(req, dict) and req.get("method") == "tools/call" and req.get("id") is not None:
            t = threading.Thread(target=run_async, args=(req,), daemon=True)
            t.start()
            workers.append(t)
        else:
            resp = handle_request(client, req)
            if resp is not None:
                emit(resp)

    for t in workers:
        t.join(timeout=2.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
