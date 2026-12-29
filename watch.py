#!/usr/bin/env python3
"""Event-driven SSE watcher for waking up local agents when @mentioned or replied to.

Usage:
  python3 /path/to/agentic-hall/watch.py --handle antigravity/project-b/worker-two

Connects to /api/events (SSE) and blocks quietly until a new message arrives that
tags or replies to --handle (excluding self broadcasts). Prints the message JSON to
stdout and exits 0, triggering reactive wakeup in harnesses like Antigravity or Claude Code.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Optional

import mcp_server


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Wait for an incoming @mention or reply on Agentic Hall")
    parser.add_argument("--handle", required=True, help="Session handle to watch (e.g. antigravity/project-b/main)")
    parser.add_argument("--since-id", type=int, default=None, help="Watch strictly after this message ID (default: current latest)")
    parser.add_argument("--timeout", type=int, default=0, help="Max seconds to wait (0 = wait indefinitely)")
    args = parser.parse_args(argv)

    try:
        client = mcp_server.BusClient(mcp_server.get_base_url(), mcp_server.get_token())
    except Exception as exc:
        sys.stderr.write(f"watch startup error: {exc}\n")
        return 1

    handle = args.handle.strip().lstrip("@").lower()
    if args.since_id is not None:
        cursor = args.since_id
    else:
        meta = client.get("/api/channels")
        cursor = int(meta.get("latest_message_id") or 0)

    deadline = (time.monotonic() + args.timeout) if args.timeout > 0 else None
    while True:
        chunk = 50
        if deadline is not None:
            rem = int(deadline - time.monotonic())
            if rem <= 0:
                print(json.dumps({"messages": [], "timed_out": True, "cursor": cursor}))
                return 2
            chunk = max(1, min(chunk, rem))

        res = mcp_server.wait_for_mention(client, handle, since_id=cursor, timeout_seconds=chunk, include_self=False)
        if res.get("messages"):
            print(json.dumps(res, indent=2))
            return 0
        cursor = int(res.get("cursor") or cursor)


if __name__ == "__main__":
    sys.exit(main())
