#!/usr/bin/env python3
"""Regression for WebSocket body-limit errors reaching the actual endpoint."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class FakeWebSocket:
    def __init__(self, error: Exception):
        self.error = error
        self.scope = {"sparkos.ws_protocol": "sparkos.synthetic"}
        self.accepted = []
        self.sent = []
        self.closed = []

    async def accept(self, subprotocol=None) -> None:
        self.accepted.append(subprotocol)

    async def receive_text(self) -> str:
        raise self.error

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed.append({"code": code, "reason": reason})


async def check_endpoint(server, security) -> None:
    limited = FakeWebSocket(security.BodyTooLarge(
        "превышен лимит тела/frame: 65536 байт"))
    await server.ws_chat(limited)
    assert limited.accepted == ["sparkos.synthetic"], limited.accepted
    assert limited.sent == [], limited.sent
    assert len(limited.closed) == 1, limited.closed
    assert limited.closed[0]["code"] == 4409, limited.closed
    assert "65536" in (limited.closed[0]["reason"] or ""), limited.closed
    print("PASS endpoint BodyTooLarge closes 4409 without misleading model error/done")

    # The established last-resort UI fallback must remain for ordinary faults.
    ordinary = FakeWebSocket(RuntimeError("synthetic receive failure"))
    await server.ws_chat(ordinary)
    kinds = [row.get("type") for row in ordinary.sent]
    assert kinds == ["error", "done"], ordinary.sent
    print("PASS ordinary endpoint exception keeps error + done UI fallback")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="sparkos-server-ws-test-") as home:
        os.environ["SPARKOS_HOME"] = home
        from sparkos import security, server
        asyncio.run(check_endpoint(server, security))
    print("SERVER WS BODY LIMIT PASS — synthetic endpoint, not a socket/runtime certification")


if __name__ == "__main__":
    main()
