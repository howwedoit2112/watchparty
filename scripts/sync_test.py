"""Verify the WatchParty sync + resume protocol headlessly.

Usage: python sync_test.py <session_id> [host:port] [auth_token]
Server must be running (default 127.0.0.1:8090). Requires: pip install websockets
Every state change is broadcast to ALL clients (including the sender), so the
helper below drains messages until the expected type arrives.
"""
import asyncio
import json
import sys

import websockets


async def recv_until(ws, mtype, timeout=5):
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if m.get("type") == mtype:
            return m


async def main(sid: str, hostport: str, token: str | None) -> None:
    host, port = hostport.split(":")
    auth = f"?t={token}" if token else ""
    uri = f"ws://{host}:{port}/ws/{sid}{auth}"
    async with websockets.connect(uri) as ws:
        hello = await recv_until(ws, "hello")
        start = hello["session"]["offset"]
        print("hello ok:", hello["session"]["title"], "| state:", hello["session"]["state"], "| offset:", round(start, 2))

        # play with NO offset = resume from the shared position (never 0)
        await ws.send(json.dumps({"t": "play"}))
        st = (await recv_until(ws, "state"))["session"]
        assert st["state"] == "playing", st
        print("resume ok from", round(st["offset"], 2))

        await asyncio.sleep(2)
        async with websockets.connect(uri) as ws2:
            h2 = await recv_until(ws2, "hello")
            assert h2["session"]["clients"] >= 2, h2
            print("second client ok, clients:", h2["session"]["clients"])

            await ws.send(json.dumps({"t": "pause"}))
            p = (await recv_until(ws, "state"))["session"]
            assert p["state"] == "paused" and p["offset"] >= start, p
            assert 1.5 < p.get("offset", 0) - start < 3.0, p["offset"]
            print("pause ok, captured offset:", round(p["offset"], 2))

            await ws.send(json.dumps({"t": "seek", "offset": 3600}))
            s2 = (await recv_until(ws, "state"))["session"]
            assert s2["offset"] == 3600.0, s2
            print("seek ok")
    print("ALL SYNC TESTS PASSED")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: python sync_test.py <session_id> [host:port] [auth_token]")
    asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1:8090", sys.argv[3] if len(sys.argv) > 3 else None))
