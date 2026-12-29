from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import mcp_server  # noqa: E402
import server  # noqa: E402


class AgenticHallTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.token = "test-master-token-" + "x" * 24
        self.httpd = server.create_server(
            host="127.0.0.1",
            port=0,
            data_dir=self.data_dir,
            token=self.token,
        )
        self.port = self.httpd.actual_port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.store.close()
        self._tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        status = resp.status
        conn.close()
        return status, resp_headers, data

    def _bearer(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def test_refuses_non_loopback_and_ipv6_bind(self) -> None:
        with self.assertRaises(ValueError):
            server.create_server(host="0.0.0.0", port=0, data_dir=self.data_dir, token=self.token)
        with self.assertRaises(ValueError):
            server.create_server(host="::1", port=0, data_dir=self.data_dir, token=self.token)

    def test_dangling_symlink_token_rejected(self) -> None:
        d = self.data_dir / "symtest"
        d.mkdir(mode=0o700)
        os.symlink("/nonexistent/target/token", d / "token")
        with self.assertRaises(RuntimeError):
            server.load_or_create_master_token(d)

    def test_security_headers_and_static_allowlist(self) -> None:
        status, hdrs, body = self._req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("default-src 'self'", hdrs["content-security-policy"])
        self.assertNotIn("unsafe-inline", hdrs["content-security-policy"])
        self.assertEqual(hdrs["x-content-type-options"], "nosniff")
        self.assertEqual(hdrs["x-frame-options"], "DENY")
        self.assertEqual(hdrs["cache-control"], "no-store")
        self.assertIn(b"Agentic Hall", body)

        status, _, _ = self._req("GET", "/../server.py")
        self.assertEqual(status, 404)

    def test_app_js_has_no_unsafe_dom_sinks(self) -> None:
        js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "document.write", "insertAdjacentHTML", "localStorage", "sessionStorage"):
            self.assertNotIn(sink, js, f"Unsafe API found in app.js: {sink}")

    def test_disallowed_methods_and_origin_host_checks(self) -> None:
        for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
            status, hdrs, _ = self._req(method, "/api/messages", headers=self._bearer())
            self.assertEqual(status, 405, f"Expected 405 for {method}")
            self.assertEqual(hdrs.get("connection"), "close")

        status, _, _ = self._req("GET", "/api/sessions", headers={**self._bearer(), "Host": "evil.example"})
        self.assertEqual(status, 403)

        status, _, _ = self._req(
            "POST",
            "/api/messages",
            body={"from_handle": "human/dashboard", "body": "hi"},
            headers={**self._bearer(), "Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)

    def test_cookie_login_keepalive_logout_and_sse_revocation(self) -> None:
        # Unauthenticated API denied.
        status, _, _ = self._req("GET", "/api/sessions")
        self.assertEqual(status, 401)

        # Reuse ONE HTTP/1.1 keep-alive connection across login -> logout({}) -> re-login.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        login_payload = json.dumps({"token": self.token}).encode("utf-8")
        conn.request("POST", "/api/auth/login", body=login_payload, headers={"Content-Type": "application/json"})
        r1 = conn.getresponse()
        r1_body = json.loads(r1.read().decode("utf-8"))
        self.assertEqual(r1.status, 200)
        cookie_hdr = r1.getheader("Set-Cookie") or ""
        self.assertIn("HttpOnly", cookie_hdr)
        self.assertIn("SameSite=Strict", cookie_hdr)
        sid_cookie = cookie_hdr.split(";", 1)[0]
        csrf = r1_body["csrf_token"]

        # Open an SSE stream using this cookie session.
        sse_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        sse_conn.request("GET", "/api/events", headers={"Cookie": sid_cookie})
        sse_resp = sse_conn.getresponse()
        self.assertEqual(sse_resp.status, 200)
        self.assertIn(b"connected", sse_resp.readline())
        sse_resp.readline()

        # POST without CSRF rejected.
        st_no_csrf, _, _ = self._req(
            "POST",
            "/api/messages",
            body={"from_handle": "human/dashboard", "body": "no csrf"},
            headers={"Cookie": sid_cookie},
        )
        self.assertEqual(st_no_csrf, 403)

        # Logout with JSON `{}` body on the SAME keep-alive connection.
        conn.request(
            "POST",
            "/api/auth/logout",
            body=b"{}",
            headers={"Cookie": sid_cookie, "X-Agentic-Hall-CSRF": csrf, "Content-Type": "application/json"},
        )
        r2 = conn.getresponse()
        r2.read()
        self.assertEqual(r2.status, 200)

        # Immediately re-login on the SAME keep-alive connection (must NOT desync with 501).
        conn.request("POST", "/api/auth/login", body=login_payload, headers={"Content-Type": "application/json"})
        r3 = conn.getresponse()
        r3.read()
        self.assertEqual(r3.status, 200)
        conn.close()

        # Post a message now: the logged-out SSE stream must close without delivering it.
        st_post, _, _ = self._req(
            "POST",
            "/api/messages",
            body={"from_handle": "human/dashboard", "body": "secret after logout"},
            headers=self._bearer(),
        )
        self.assertEqual(st_post, 201)
        trailing = sse_resp.read()
        sse_conn.close()
        self.assertNotIn(b"secret after logout", trailing)

    def test_seeded_operator_name_and_null_fields_and_rollback(self) -> None:
        st, _, raw = self._req("GET", "/api/sessions", headers=self._bearer())
        self.assertEqual(st, 200)
        sessions = json.loads(raw)["sessions"]
        human = [s for s in sessions if s["handle"] == "human/dashboard"][0]
        self.assertEqual(human["name"], "Owner (Human)")
        self.assertNotEqual(human["name"], "You (UI)")

        # JSON null optional fields default cleanly (no #none channel or 500).
        st, _, raw = self._req(
            "POST",
            "/api/messages",
            body={"from_handle": "human/dashboard", "channel": None, "kind": None, "body": "defaults ok"},
            headers=self._bearer(),
        )
        self.assertEqual(st, 201)
        msg = json.loads(raw)["message"]
        self.assertEqual(msg["channel"], "general")
        self.assertEqual(msg["kind"], "chat")

        # Invalid reply_to_id returns 400 and leaves NO open SQLite transaction.
        st, _, _ = self._req(
            "POST",
            "/api/messages",
            body={"from_handle": "human/dashboard", "body": "bad parent", "reply_to_id": 99999},
            headers=self._bearer(),
        )
        self.assertEqual(st, 400)
        self.assertFalse(self.httpd.store._conn.in_transaction)

        # Invalid int type returns 400, not 500.
        st, _, _ = self._req(
            "POST",
            "/api/messages/ack",
            body={"message_id": "abc", "handle": "human/dashboard"},
            headers=self._bearer(),
        )
        self.assertEqual(st, 400)

    def test_sessions_mentions_replies_unified_ack_locks_and_since_id(self) -> None:
        _, _, s1_raw = self._req(
            "POST",
            "/api/sessions/register",
            body={"vendor": "claude", "project": "Project-A", "name": "Worker One", "status": "idle"},
            headers=self._bearer(),
        )
        s1 = json.loads(s1_raw)["session"]
        _, _, s2_raw = self._req(
            "POST",
            "/api/sessions/register",
            body={"vendor": "antigravity", "project": "Project-B", "name": "Main", "status": "online"},
            headers=self._bearer(),
        )
        s2 = json.loads(s2_raw)["session"]

        # Direct @handle message from s2 -> s1.
        st, _, raw = self._req(
            "POST",
            "/api/messages",
            body={
                "from_handle": s2["handle"],
                "channel": "docker",
                "kind": "request",
                "body": f"@{s1['handle']} is Docker free?",
            },
            headers=self._bearer(),
        )
        self.assertEqual(st, 201)
        req_msg = json.loads(raw)["message"]

        # Direct reply_to_id WITHOUT @tag in body still notifies s2 AND kind='ack' records message_acks!
        st, _, raw = self._req(
            "POST",
            "/api/messages",
            body={
                "from_handle": s1["handle"],
                "channel": "docker",
                "kind": "ack",
                "reply_to_id": req_msg["id"],
                "body": "Yes, Docker is free.",
            },
            headers=self._bearer(),
        )
        self.assertEqual(st, 201)
        reply_msg = json.loads(raw)["message"]

        # s2 sees the reply via ?mentioned=s2 even without an @handle in reply body.
        st, _, raw = self._req("GET", f"/api/messages?mentioned={s2['handle']}", headers=self._bearer())
        msgs_for_s2 = json.loads(raw)["messages"]
        self.assertEqual([m["id"] for m in msgs_for_s2], [reply_msg["id"]])

        # Parent req_msg now has s1 recorded in acks automatically from kind='ack'.
        st, _, raw = self._req("GET", "/api/messages?channel=docker", headers=self._bearer())
        docker_msgs = json.loads(raw)["messages"]
        parent_hydrated = [m for m in docker_msgs if m["id"] == req_msg["id"]][0]
        self.assertEqual(parent_hydrated["acks"][0]["handle"], s1["handle"])

        # Server-computed locks & reply_to_id unlock.
        _, _, lock_raw = self._req(
            "POST",
            "/api/messages",
            body={"from_handle": s2["handle"], "channel": "docker", "kind": "lock", "body": "Holding Docker for Project-B"},
            headers=self._bearer(),
        )
        lock_msg = json.loads(lock_raw)["message"]
        _, _, ch_raw = self._req("GET", "/api/channels", headers=self._bearer())
        self.assertEqual(len(json.loads(ch_raw)["active_locks"]), 1)

        self._req(
            "POST",
            "/api/messages",
            body={"from_handle": s2["handle"], "channel": "docker", "kind": "unlock", "reply_to_id": lock_msg["id"], "body": "Done"},
            headers=self._bearer(),
        )
        _, _, ch_raw2 = self._req("GET", "/api/channels", headers=self._bearer())
        self.assertEqual(len(json.loads(ch_raw2)["active_locks"]), 0)

        # Forward pagination with since_id returns oldest messages AFTER since_id in ASC order (no drops).
        ids = []
        for i in range(6):
            _, _, r = self._req(
                "POST",
                "/api/messages",
                body={"from_handle": s2["handle"], "channel": "general", "body": f"seq {i}"},
                headers=self._bearer(),
            )
            ids.append(json.loads(r)["message"]["id"])
        _, _, page_raw = self._req("GET", f"/api/messages?channel=general&since_id={ids[0]}&limit=2", headers=self._bearer())
        page_ids = [m["id"] for m in json.loads(page_raw)["messages"]]
        self.assertEqual(page_ids, [ids[1], ids[2]])

    def test_mcp_bridge_validation_and_sse_wait_for_mention(self) -> None:
        client = mcp_server.BusClient(f"http://127.0.0.1:{self.port}", self.token)

        # Non-object request and invalid params return proper JSON-RPC errors without crashing.
        bad_req = mcp_server.handle_request(client, ["not", "an", "object"])
        self.assertEqual(bad_req["error"]["code"], -32600)
        bad_params = mcp_server.handle_request(client, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": "bad"})
        self.assertEqual(bad_params["error"]["code"], -32602)

        init_resp = mcp_server.handle_request(client, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertIn("instructions", init_resp["result"])

        reg = mcp_server.handle_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "hall_register_session",
                    "arguments": {"vendor": "claude", "project": "Project-B", "name": "Test MCP"},
                },
            },
        )
        self.assertFalse(reg["result"]["isError"])

        # Self-sent @all broadcast must NOT wake hall_wait_for_mention by default.
        mcp_server.handle_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "hall_send_message", "arguments": {"body": "@all self broadcast"}},
            },
        )
        wait_self = mcp_server.handle_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "hall_wait_for_mention", "arguments": {"timeout_seconds": 1}},
            },
        )
        parsed_self = json.loads(wait_self["result"]["content"][0]["text"])
        self.assertTrue(parsed_self["timed_out"])
        self.assertEqual(parsed_self["messages"], [])

        # Incoming mention from another sender wakes hall_wait_for_mention immediately via SSE.
        def send_later() -> None:
            time.sleep(0.25)
            self._req(
                "POST",
                "/api/messages",
                body={"from_handle": "human/dashboard", "body": "@claude/project-b/test-mcp wake up!"},
                headers=self._bearer(),
            )

        t = threading.Thread(target=send_later, daemon=True)
        t.start()
        wait_live = mcp_server.handle_request(
            client,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "hall_wait_for_mention", "arguments": {"timeout_seconds": 5}},
            },
        )
        t.join(timeout=2)
        parsed_live = json.loads(wait_live["result"]["content"][0]["text"])
        self.assertFalse(parsed_live["timed_out"])
        self.assertEqual(len(parsed_live["messages"]), 1)
        self.assertIn("wake up!", parsed_live["messages"][0]["body"])

    def test_watch_cli_wakes_on_mention(self) -> None:
        self._req(
            "POST",
            "/api/sessions/register",
            body={"vendor": "antigravity", "project": "Project-B", "name": "Watcher"},
            headers=self._bearer(),
        )
        env = dict(os.environ)
        env["AGENTIC_HALL_URL"] = f"http://127.0.0.1:{self.port}"
        env["AGENTIC_HALL_TOKEN"] = self.token
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "watch.py"), "--handle", "antigravity/project-b/watcher", "--timeout", "5"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
        )
        time.sleep(0.35)
        self._req(
            "POST",
            "/api/messages",
            body={"from_handle": "human/dashboard", "body": "@antigravity/project-b/watcher ping from watch test"},
            headers=self._bearer(),
        )
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, msg=stderr)
        data = json.loads(stdout)
        self.assertEqual(len(data["messages"]), 1)
        self.assertIn("ping from watch test", data["messages"][0]["body"])


if __name__ == "__main__":
    unittest.main()
