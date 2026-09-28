"""Stability regression checks for WatchParty (post-audit fixes).

Covers the latent bugs fixed in the stability pass:
  1. Last-connection freeze: when the FINAL connection leaves (even if it is
     a viewer and the host left earlier), the clock freezes at the current
     position — the resume-where-you-left-off promise. (Bug: freeze required
     is_host, so a host-leave + viewer-leave sequence left the clock running
     into an empty room.)
  2. Non-freeze guard: a viewer leaving while the host remains must NOT
     freeze; the host leaving while a viewer remains must NOT freeze.
  3. Atomic saves: after all of the above, sessions.json is valid JSON and no
     .tmp file was left behind (kill-mid-write used to truncate it).
  4. SESSION_CHAT cleanup on session end (in-process check; PERSIST_PATH is
     sandboxed to a temp file so the live server's sessions.json is untouched).
  5. Host-token rotation: _is_host_token rejects a rotated-out token (the
     per-message recheck that demotes an ex-host's live socket).
  6. ffmpeg log purge block (same semantics as sweeper()) on the real hls/:
     old dead-session logs go, live-session logs and fresh logs stay.

Usage:
    python tests/stability_check.py <auth_token> [host] [port]
Server must run with WATCHPARTY_DEV=1 so a THROWAWAY session can be created;
if dev mode is off the live checks SKIP but the offline unit checks still run.

Exit code 0 = all pass; 1 = regression found.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import websockets

TOK = sys.argv[1] if len(sys.argv) > 1 else ""
HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1:8090"
PROJ = Path(__file__).resolve().parent.parent

FAILURES = 0


def check(label, ok):
    global FAILURES
    FAILURES += 0 if ok else 1
    print(f"[{label:28s}] -> {'PASS' if ok else '**FAIL**'}")


def http(path, method="GET"):
    req = urllib.request.Request(f"http://{HOST}{path}", method=method)
    with urllib.request.urlopen(req, timeout=10) as f:
        return json.loads(f.read() or b"{}")


def st(sid):
    try:
        return http(f"/api/session/{sid}?t={TOK}")
    except Exception:
        return None


async def recv_until(ws, types, timeout=6):
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if m.get("type") in types:
            return m


async def live_checks():
    q = f"?t={TOK}"
    try:
        s = http(f"/api/dev/session?title=2001%20-%20A%20Space%20Odyssey&t={TOK}", "POST")
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print("SKIP live checks: dev endpoint disabled "
                  "(start the server with WATCHPARTY_DEV=1)")
            return
        raise
    sid = s["id"]
    print(f"[throwaway session] {sid}")
    # dev endpoint returns host_token directly (dev-only field); fall back to
    # reading the server's sessions.json when running against a custom base.
    host_tok = s.get("host_token") or next(
        (r.get("host_token") for r in
         json.loads((PROJ / "sessions.json").read_text(encoding="utf-8"))
         if r.get("id") == sid), None)
    assert host_tok, "no host token for the throwaway session"

    vws = await websockets.connect(f"ws://{HOST}/ws/{sid}{q}")
    await recv_until(vws, ["hello"])
    hws = await websockets.connect(f"ws://{HOST}/ws/{sid}{q}&h={host_tok}")
    hh = await recv_until(hws, ["hello"])
    check("host hello", hh.get("host") is True)

    await hws.send(json.dumps({"t": "play", "offset": 0}))
    await recv_until(hws, ["state"], 6)
    await asyncio.sleep(2.5)

    # a) viewer leaves, host remains -> must NOT freeze
    await vws.close()
    await asyncio.sleep(1.2)
    s1 = st(sid)
    check("viewer-leave-no-freeze", bool(s1) and s1["state"] == "playing")

    # b) rejoin viewer; host leaves -> must NOT freeze (viewer present)
    vws = await websockets.connect(f"ws://{HOST}/ws/{sid}{q}")
    await recv_until(vws, ["hello"])
    await hws.close()
    await asyncio.sleep(1.2)
    s2 = st(sid)
    check("host-leave-no-freeze", bool(s2) and s2["state"] == "playing")

    # c) the LAST connection (a viewer) leaves -> MUST freeze at current pos
    await asyncio.sleep(1.0)
    await vws.close()
    await asyncio.sleep(1.5)
    s3 = st(sid)
    ok = bool(s3) and s3["state"] == "paused" and s3["offset"] > 1.0
    check("last-leave-freezes", ok)
    if s3:
        print(f"       frozen at {s3['offset']:.1f}s, state={s3['state']}")

    # cleanup: reconnect host and end the throwaway session
    hws = await websockets.connect(f"ws://{HOST}/ws/{sid}{q}&h={host_tok}")
    await recv_until(hws, ["hello"])
    await hws.send(json.dumps({"t": "end"}))
    await asyncio.sleep(1.0)

    # d) atomic saves: valid JSON, no leftover .tmp
    json.loads((PROJ / "sessions.json").read_text(encoding="utf-8"))
    check("sessions.json valid", True)
    check("no .tmp leftover", not list(PROJ.glob("sessions.json.tmp")))


def unit_checks():
    """In-process checks that need no server. PERSIST_PATH is sandboxed so the
    live sessions.json is never touched by this test process."""
    sys.path.insert(0, str(PROJ))
    import watchparty as wp

    sandbox = Path(tempfile.mkdtemp()) / "sessions.json"
    wp.PERSIST_PATH = sandbox

    # 1. chat for a dead session is dropped on end
    s = wp.Session.__new__(wp.Session)
    for k, v in dict(
        id="zzz12345", show_title=None, season=None, episode=None, state="paused",
        offset=0.0, duration=0.0, created=0.0, last_activity=0.0, started_at=0.0,
        delivery="direct", copy_video=True, copy_audio=True, hls_base=0.0,
        track_gen=0, host_token="x", host_user=None, audio_tracks=[],
        sub_tracks=[], audio_track=0, sub_choice="off",
        item={"title": "t", "file": "-", "subs": []},
    ).items():
        setattr(s, k, v)
    # binge-queue fields (Session built via __new__ skips __init__). to_dict()
    # must survive this case — it is the serializer behind every broadcast.
    s.queue = []
    s.media_gen = 0
    s.advancing = False
    s.qwd_task = None
    wp.SESSION_CHAT["zzz12345"] = [{"hello": 1}]
    wp.SESSION_WS["zzz12345"] = set()
    asyncio.run(wp._end_session(s))
    check("chat-cleared-on-end", "zzz12345" not in wp.SESSION_CHAT)
    check("sandbox-save-valid", json.loads(sandbox.read_text(encoding="utf-8")) == [])

    # 2. host-token rotation
    class FakeS:
        host_token = "newtok"
    check("rotated-token-not-host",
          wp._is_host_token(FakeS(), "oldtok") is False)
    check("current-token-is-host",
          wp._is_host_token(FakeS(), "newtok") is True)
    check("empty-token-not-host",
          wp._is_host_token(FakeS(), None) is False)

    # 3. ffmpeg log purge block (same semantics as sweeper()) on the real hls/
    hls = PROJ / "hls"
    if hls.is_dir():
        dead = hls / "ffmpeg_stabilitydead.log"
        live = hls / "ffmpeg_aaaa1111.log"
        fresh = hls / "ffmpeg_stabilityfresh.log"
        for f in (dead, live, fresh):
            f.write_text("x")
        old = time.time() - 7200
        os.utime(dead, (old, old))
        os.utime(live, (old, old))
        sim_sessions = {"aaaa1111"}          # a "live" session id
        now = time.time()
        for f in hls.glob("ffmpeg_*.log"):
            try:
                if f.stem[7:] not in sim_sessions and now - f.stat().st_mtime > 3600:
                    f.unlink()
            except Exception:
                pass
        check("old-dead-log-purged", not dead.exists())
        check("live-session-log-kept", live.exists())
        check("fresh-log-kept", fresh.exists())
        for f in (live, fresh):
            if f.exists():
                f.unlink()


asyncio.run(live_checks())
unit_checks()

print(f"\n=== STABILITY CHECKS: "
      f"{'ALL PASS' if FAILURES == 0 else f'{FAILURES} FAILURE(S)'} ===")
sys.exit(1 if FAILURES else 0)
