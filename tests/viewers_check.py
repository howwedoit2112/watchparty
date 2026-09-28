"""Viewer-roster protocol tests (the 'Watching now' box).

1. Host + anonymous viewer + named viewer connect:
   - hello carries viewer_id
   - each receives a 'viewers' broadcast with ALL connected entries
   - anonymous shows nickname=None, named shows their name, host flag correct
2. A 'nick' message renames a viewer live -> others get the updated roster.
3. Disconnect -> remaining clients get the smaller roster.
4. Empty nick clears back to None.

Usage: python tests/viewers_check.py <auth_token>
Needs a running server with WATCHPARTY_DEV=1.
"""
import asyncio, json, sys, urllib.error, urllib.request
import websockets

TOK = sys.argv[1] if len(sys.argv) > 1 else ""
HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1:8090"
FAILURES = 0


def check(label, ok):
    global FAILURES
    FAILURES += 0 if ok else 1
    print(f"[{label:32s}] -> {'PASS' if ok else '**FAIL**'}")


def http(path, method="GET"):
    req = urllib.request.Request(f"http://{HOST}{path}", method=method)
    with urllib.request.urlopen(req, timeout=10) as f:
        return json.loads(f.read() or b"{}")


async def recv_until(ws, types, timeout=8):
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if m.get("type") in types:
            return m


async def latest_viewers(ws, timeout=5, quiet=0.4):
    """Drain queued frames until quiet; return the LAST viewers frame seen.

    The roster broadcasts on every join/leave/rename, so a client that hasn't
    been read for a while has a backlog — reading one frame gives a stale view.
    """
    last = None
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        try:
            m = json.loads(await asyncio.wait_for(ws.recv(), quiet))
            if m.get("type") == "viewers":
                last = m
        except asyncio.TimeoutError:
            if last is not None:
                return last
            # nothing yet: keep waiting for the first frame
            continue
    if last is None:
        raise asyncio.TimeoutError("no viewers frame")
    return last


async def main():
    q = f"?t={TOK}"
    try:
        s = http(f"/api/dev/session?title=2001%20-%20A%20Space%20Odyssey&t={TOK}", "POST")
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print("SKIP: dev endpoint disabled (need WATCHPARTY_DEV=1)")
            sys.exit(0)
        raise
    sid = s["id"]
    # dev endpoint returns host_token directly (dev-only); fall back to the
    # repo sessions.json only when the server runs from this project dir.
    host_tok = s.get("host_token")
    if not host_tok:
        rows = json.loads(open("sessions.json", encoding="utf-8").read())
        host_tok = next(r["host_token"] for r in rows if r["id"] == sid)
    print(f"[throwaway] {sid}")

    hws = await websockets.connect(f"ws://{HOST}/ws/{sid}{q}&h={host_tok}")
    hh = await recv_until(hws, ["hello"])
    check("host hello has viewer_id", bool(hh.get("viewer_id")))
    host_vid = hh["viewer_id"]
    hv = await latest_viewers(hws)
    check("host alone: 1 entry", hv["count"] == 1)
    check("host flagged", hv["viewers"][0]["host"] is True and hv["viewers"][0]["id"] == host_vid)

    # anonymous viewer (no cookie)
    v1 = await websockets.connect(f"ws://{HOST}/ws/{sid}{q}")
    h1 = await recv_until(v1, ["hello"])
    v1_vid = h1["viewer_id"]
    # both should see 2 entries; the anon one has nickname None
    hv = await latest_viewers(hws)
    check("2 entries after anon join", hv["count"] == 2)
    anon = next((x for x in hv["viewers"] if x["id"] == v1_vid), None)
    check("anon nickname None", anon is not None and anon["nickname"] is None)
    check("host sorts first", hv["viewers"][0]["host"] is True)

    # named viewer announces itself via 'nick'
    await v1.send(json.dumps({"t": "nick", "nickname": "Dana"}))
    hv = await latest_viewers(hws)
    dana = next((x for x in hv["viewers"] if x["id"] == v1_vid), None)
    check("nick message renames", dana is not None and dana["nickname"] == "Dana")
    # v1 may have queued older roster frames; drain until Dana shows up
    got = False
    for _ in range(5):
        try:
            v1v = await latest_viewers(v1, timeout=3)
        except asyncio.TimeoutError:
            break
        if any(x["nickname"] == "Dana" for x in v1v["viewers"]):
            got = True
            break
    check("viewer receives own roster", got)

    # second viewer, named via chat message (no explicit nick message)
    v2 = await websockets.connect(f"ws://{HOST}/ws/{sid}{q}")
    h2 = await recv_until(v2, ["hello"])
    v2_vid = h2["viewer_id"]
    await v2.send(json.dumps({"t": "chat", "text": "hi all", "nickname": "Kai"}))
    await asyncio.sleep(1.0)
    hv = await latest_viewers(hws)
    kai = next((x for x in hv["viewers"] if x["id"] == v2_vid), None)
    check("chat name joins roster", kai is not None and kai["nickname"] == "Kai")
    check("3 entries now", hv["count"] == 3)

    # empty nick clears back to anonymous
    await v1.send(json.dumps({"t": "nick", "nickname": ""}))
    hv = await latest_viewers(hws)
    dana2 = next((x for x in hv["viewers"] if x["id"] == v1_vid), None)
    check("empty nick clears", dana2 is not None and dana2["nickname"] is None)

    # disconnect v2 -> roster shrinks
    await v2.close()
    hv = await latest_viewers(hws)
    check("leave removes entry", hv["count"] == 2 and all(x["id"] != v2_vid for x in hv["viewers"]))

    # cleanup
    await hws.send(json.dumps({"t": "end"}))
    await asyncio.sleep(0.6)
    await v1.close()
    left = http(f"/api/sessions?t={TOK}")
    check("session cleaned up", all(x["id"] != sid for x in left))

    print(f"\n=== VIEWERS ROSTER: {'ALL PASS' if FAILURES == 0 else f'{FAILURES} FAILURE(S)'} ===")
    sys.exit(1 if FAILURES else 0)

asyncio.run(main())
