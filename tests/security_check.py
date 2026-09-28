"""Security regression checks for WatchParty.

Proves the viewer-privilege fix: viewers must NOT be able to move the shared
clock (play/pause/seek), switch tracks, or END the party — even though the
server sends them a cosmetically "denied" reply. The pre-fix bug let a viewer
kill everyone's session while only seeing a "denied" toast.

Usage:
    python tests/security_check.py <auth_token> [host] [port]
    # server must run with WATCHPARTY_DEV=1 so a THROWAWAY session can be
    # created. The test never touches a live party: if dev mode is off it
    # SKIPS rather than risk ending a real session.

Checks (all against a throwaway dev session):
  A0. ws auth close codes: no-token 4403, wrong-token 4403, unknown-sid 4004
      (runnable in any mode — no session needed)
  A-E. viewer play/pause/seek/track/end  -> denied + state unchanged + alive
  F.   host pause                        -> actually applies
  G.   oversized frame (9 KB)            -> denied 'too_large'
  H.   chat flood (10 rapid)             -> >=3 rate-denied
  I.   bad JSON shapes ([1,2], "x", 5)   -> no crash, connection stays usable

Exit code 0 = all pass; 1 = regression found.
"""
import asyncio, json, sys, urllib.error, urllib.request

import websockets

TOK = sys.argv[1] if len(sys.argv) > 1 else ""
HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1:8090"


def http(path, method="GET"):
    req = urllib.request.Request(f"http://{HOST}{path}", method=method)
    with urllib.request.urlopen(req, timeout=10) as f:
        return json.loads(f.read() or b"{}")


def state(sid):
    try:
        return http(f"/api/session/{sid}?t={TOK}")
    except Exception:
        return None


async def recv_until(ws, types, timeout=6):
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if m.get("type") in types:
            return m


async def ws_close_code(url):
    """Connect; return the server's close code, or None if it stayed open."""
    try:
        ws = await websockets.connect(url)
    except Exception as e:
        return getattr(getattr(e, "rcvd", None), "code", None)
    try:
        await asyncio.wait_for(ws.recv(), 5)
        await ws.close()
        return None
    except asyncio.TimeoutError:
        await ws.close()
        return None
    except websockets.exceptions.ConnectionClosed as e:
        return e.rcvd.code if e.rcvd else None


async def main():
    q = f"?t={TOK}" if TOK else ""
    failures = 0

    # --- A. auth close codes: no session needed, runnable in ANY mode ---
    # (assumes the production config — an auth token IS set on the server)
    checks = [
        ("no-token", f"ws://{HOST}/ws/zzz", 4403),
        ("wrong-token", f"ws://{HOST}/ws/zzz?t=wrong-{TOK or 'x'}", 4403),
    ]
    if TOK:
        # a valid token must get PAST auth, then fail on the unknown sid
        checks.append(("unknown-sid", f"ws://{HOST}/ws/zzz{q}", 4004))
    for label, url, want in checks:
        got = await ws_close_code(url)
        ok = got == want
        failures += 0 if ok else 1
        print(f"[{label:11s}] close code {got} (want {want}) -> {'PASS' if ok else '**FAIL**'}")

    try:
        s = http(f"/api/dev/session?title=2001%20-%20A%20Space%20Odyssey{q.replace('?', '&') if q else ''}", "POST")
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print("SKIP: dev endpoint disabled — start the server with "
                  "WATCHPARTY_DEV=1 to run the remaining checks")
            print(f"\n=== SECURITY REGRESSION: {'close-code checks only — ALL PASS' if failures == 0 else f'{failures} FAILURE(S)'} ===")
            return 1 if failures else 0
        raise
    sid = s["id"]
    print(f"[throwaway session] {sid}")

    try:
        async with websockets.connect(f"ws://{HOST}/ws/{sid}{q or '?t='}") as vws:
            h = await recv_until(vws, ["hello"])
            assert h["host"] is False
            before = state(sid)

            for name, msg in [
                ("end",   {"t": "end"}),
                ("pause", {"t": "pause"}),
                ("seek",  {"t": "seek", "offset": 9999}),
                ("play",  {"t": "play"}),
                ("track", {"t": "track", "audio_track": 0}),
            ]:
                await vws.send(json.dumps(msg))
                try:
                    d = await recv_until(vws, ["denied"], timeout=5)
                    denied = d.get("why") == "viewer"
                except asyncio.TimeoutError:
                    denied = False
                after = state(sid)
                alive = after is not None
                same = alive and after["state"] == before["state"] \
                    and abs(after["offset"] - before["offset"]) < 0.51 \
                    and after["track_gen"] == before["track_gen"]
                ok = denied and alive and same
                failures += 0 if ok else 1
                print(f"[{name:5s}] denied={denied} alive={alive} unchanged={same} "
                      f"-> {'PASS' if ok else '**FAIL**'}")

            # G. oversized
            await vws.send("x" * 9000)
            try:
                d = await recv_until(vws, ["denied"], timeout=5)
                ok = d.get("why") == "too_large"
            except asyncio.TimeoutError:
                ok = False
            failures += 0 if ok else 1
            print(f"[oversize] -> {'PASS' if ok else '**FAIL**'}")

            # H. chat flood
            for i in range(10):
                await vws.send(json.dumps({"t": "chat", "text": f"flood {i}"}))
            await asyncio.sleep(2)
            denied = 0
            try:
                for _ in range(15):
                    m = json.loads(await asyncio.wait_for(vws.recv(), timeout=2))
                    if m.get("type") == "denied" and m.get("why") == "rate":
                        denied += 1
            except asyncio.TimeoutError:
                pass
            ok = denied >= 3
            failures += 0 if ok else 1
            print(f"[flood] rate-denied {denied}/10 -> {'PASS' if ok else '**FAIL**'}")

            # I. bad JSON shapes must not kill the connection
            for bad in ("[1,2]", '"x"', "5", "not json at all"):
                await vws.send(bad)
            await asyncio.sleep(0.5)
            await vws.send(json.dumps({"t": "ping"}))
            try:
                await recv_until(vws, ["pong"], timeout=5)
                ok = True
            except asyncio.TimeoutError:
                ok = False
            failures += 0 if ok else 1
            print(f"[badjson] connection survives -> {'PASS' if ok else '**FAIL**'}")

        # F. host control still works
        rows = json.loads((__import__("pathlib").Path(__file__).parent.parent
                           / "sessions.json").read_text())
        host_tok = next((r.get("host_token") for r in rows if r.get("id") == sid), None)
        if host_tok:
            async with websockets.connect(f"ws://{HOST}/ws/{sid}?t={TOK}&h={host_tok}") as hws:
                hh = await recv_until(hws, ["hello"])
                await hws.send(json.dumps({"t": "pause"}))
                m = await recv_until(hws, ["state"], timeout=6)
                ok = hh["host"] and m["session"]["state"] == "paused"
                failures += 0 if ok else 1
                print(f"[host]  pause applied -> {'PASS' if ok else '**FAIL**'}")
    finally:
        # clean up the throwaway session (host-side)
        try:
            rows = json.loads((__import__("pathlib").Path(__file__).parent.parent
                               / "sessions.json").read_text())
            host_tok = next((r.get("host_token") for r in rows if r.get("id") == sid), None)
            if host_tok:
                async with websockets.connect(f"ws://{HOST}/ws/{sid}?t={TOK}&h={host_tok}") as ws:
                    await recv_until(ws, ["hello"])
                    await ws.send(json.dumps({"t": "end"}))
                    await asyncio.sleep(0.5)
                print(f"[cleanup] throwaway {sid} ended")
        except Exception as e:
            print(f"[cleanup] WARNING: could not end {sid}: {e}")

    print(f"\n=== SECURITY REGRESSION: {'ALL PASS' if failures == 0 else f'{failures} FAILURE(S)'} ===")
    return 1 if failures else 0


sys.exit(asyncio.run(main()))
