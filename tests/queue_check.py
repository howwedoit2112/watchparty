"""Binge-queue protocol tests: season queue + auto-advance + persistence.

The user story: request a whole SEASON once, episodes play back-to-back —
no new session/request per episode while binge-watching.

Checks (throwaway dev session, server needs WATCHPARTY_DEV=1):
  Q1.  dev session with binge=1 -> queue = rest of the season (all eps after
       the one playing, in order), media_gen 0
  Q2.  hello frame carries queue + queue_hint (display payload, no file paths)
  Q3.  re-queueing the same season is idempotent (nothing added twice)
  Q4.  viewer queue_add / queue_remove / queue_clear / queue_next -> denied
       AND inert (queue unchanged)
  Q5.  host queue_remove(idx) removes exactly that entry
  Q6.  host queue_clear empties the queue
  Q7.  host queue_add re-fills the season (from_episode respected)
  Q8.  host queue_next swaps the head IN PLACE: same sid, media_gen bumps,
       episode changes, offset resets, queue pops — and the system chat line
       lands in the session chat
  Q9.  AUTO-advance: seek near the end + play -> the watchdog advances with no
       user action (the binge core)
  Q10. queue + media_gen persist to sessions.json (survive a restart)

Usage:
    python tests/queue_check.py <auth_token> [host] [port] [sessions_json_path]
Exit code 0 = all pass; 1 = regression found.
"""
import asyncio, json, sys, time, urllib.error, urllib.request

import websockets

TOK = sys.argv[1] if len(sys.argv) > 1 else ""
HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1:8090"
SESSIONS_JSON = sys.argv[4] if len(sys.argv) > 4 else None   # override for sandboxes
PASS, FAIL = [], []


def check(label, ok, detail=""):
    (PASS if ok else FAIL).append(label)
    print(f"[{label:38s}] {'PASS' if ok else '**FAIL**'}  {detail}")


def http(path, method="GET"):
    req = urllib.request.Request(f"http://{HOST}{path}", method=method)
    with urllib.request.urlopen(req, timeout=15) as f:
        return json.loads(f.read() or b"{}")


def st(sid):
    try:
        return http(f"/api/session/{sid}?t={TOK}")
    except Exception:
        return None


async def recv_until(ws, types, timeout=8):
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if m.get("type") in types:
            return m


async def wait_until(fn, want, timeout=20, interval=0.5):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        last = await fn()
        if want(last):
            return last
        await asyncio.sleep(interval)
    return None


async def main():
    try:
        s = http(f"/api/dev/session?title=The%20Apothecary%20Diaries&season=1&episode=15&binge=1&t={TOK}", "POST")
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print("SKIP: dev endpoint disabled (need WATCHPARTY_DEV=1)")
            sys.exit(0)
        raise
    sid, host_tok = s["id"], s["host_token"]
    print(f"[session] {sid}  E{s['episode']}  queue={len(s.get('queue') or [])}")

    # Q1: season queued, in order, current episode excluded
    q = s.get("queue") or []
    eps = [x.get("episode") for x in q]
    ok1 = len(q) > 0 and eps == sorted(eps) and min(eps) > 15 and all(x.get("id") != s.get("id") for x in q)
    check("Q1 season queued in order", ok1, f"count={len(q)} first={eps[:3]} last={eps[-1:]}")

    hws = await websockets.connect(f"ws://{HOST}/ws/{sid}?t={TOK}&h={host_tok}")
    h = await recv_until(hws, ["hello"])
    hello_sess = h["session"]
    # Q2: hello carries the queue + hint; payload is display-only
    qq = hello_sess.get("queue") or []
    leak = any(("file" in x) or ("subs" in x) for x in qq)
    check("Q2 hello carries queue/hint", "queue" in hello_sess and "queue_hint" in hello_sess and not leak,
          f"q={len(qq)} hint={hello_sess.get('queue_hint')} leak={leak}")

    # Q3: idempotent re-queue
    before = len(st(sid)["queue"])
    await hws.send(json.dumps({"t": "queue_add", "show": "The Apothecary Diaries", "season": 1, "from_episode": 15}))
    await asyncio.sleep(1.2)
    after = st(sid)["queue"]
    check("Q3 re-queue idempotent", len(after) == before, f"{before} -> {len(after)}")

    # Q4: viewers cannot touch the queue
    vws = await websockets.connect(f"ws://{HOST}/ws/{sid}?t={TOK}")
    await recv_until(vws, ["hello"])
    denials = 0
    for msg in ({"t": "queue_add", "show": "The Apothecary Diaries", "season": 1},
                {"t": "queue_remove", "idx": 0}, {"t": "queue_clear"}, {"t": "queue_next"}):
        await vws.send(json.dumps(msg))
        try:
            d = await recv_until(vws, ["denied"], timeout=4)
            denials += 1 if d.get("why") == "viewer" else 0
        except asyncio.TimeoutError:
            pass
    q_after = st(sid)["queue"]
    check("Q4 viewer queue ops denied+inert", denials == 4 and len(q_after) == before,
          f"denied={denials}/4 q={len(q_after)}")
    await vws.close()

    # Q5: host removes one specific entry
    victim = st(sid)["queue"][2]
    await hws.send(json.dumps({"t": "queue_remove", "idx": 2}))
    await asyncio.sleep(1.0)
    q5 = st(sid)["queue"]
    ok5 = len(q5) == len(q_after) - 1 and all(x["episode"] != victim["episode"] for x in q5)
    check("Q5 host remove-1 works", ok5, f"{len(q_after)} -> {len(q5)} removed E{victim['episode']}")

    # Q6: clear
    await hws.send(json.dumps({"t": "queue_clear"}))
    await asyncio.sleep(1.0)
    check("Q6 clear empties queue", st(sid)["queue"] == [], f"{st(sid)['queue']}")

    # Q7: re-fill from scratch
    await hws.send(json.dumps({"t": "queue_add", "show": "The Apothecary Diaries", "season": 1, "from_episode": 15}))
    q7 = await wait_until(lambda: asyncio.to_thread(lambda: st(sid)["queue"]), lambda x: len(x) == before)
    check("Q7 re-fill season", q7 is not None, f"count={len(q7) if q7 else None}")

    # Q8: explicit skip -> in-place swap
    gen_before, ep_before = st(sid)["media_gen"], st(sid)["episode"]
    nxt_ep = st(sid)["queue"][0]["episode"]
    await hws.send(json.dumps({"t": "queue_next"}))
    r8 = await wait_until(lambda: asyncio.to_thread(lambda: st(sid)),
                          lambda x: x and x.get("media_gen") == gen_before + 1)
    chat = http(f"/api/chat/{sid}?t={TOK}")["messages"]
    sys_line = any(m.get("from") == "system" and "Now playing" in (m.get("text") or "") for m in chat)
    ok8 = (r8 and r8["id"] == sid and r8["episode"] == nxt_ep and r8["offset"] < 1.0
           and len(r8["queue"]) == before - 1 and sys_line)
    check("Q8 skip swaps in place", bool(ok8),
          f"gen={r8 and r8['media_gen']} E{ep_before}->E{r8 and r8['episode']} q={r8 and len(r8['queue'])} sysmsg={sys_line}")

    # Q9: AUTO-advance (the binge core): seek near the end, play, wait
    gen2 = st(sid)["media_gen"]
    dur = st(sid)["duration"]
    await hws.send(json.dumps({"t": "seek", "offset": max(0, dur - 1.2)}))
    await asyncio.sleep(0.5)
    await hws.send(json.dumps({"t": "play"}))
    r9 = await wait_until(lambda: asyncio.to_thread(lambda: st(sid)),
                          lambda x: x and x.get("media_gen") == gen2 + 1 and x.get("state") == "playing",
                          timeout=25, interval=1.0)
    ok9 = r9 is not None and r9.get("episode") != (r8 and r8.get("episode"))
    check("Q9 auto-advance at end", bool(ok9),
          f"gen={r9 and r9.get('media_gen')} E{r9 and r9.get('episode')} state={r9 and r9.get('state')}")
    # stop the party so nothing else advances while we finish
    await hws.send(json.dumps({"t": "pause"}))
    await asyncio.sleep(0.6)

    # Q10: persistence — the queue + media_gen are written to the server's
    # sessions.json (a restart resumes the binge from that file)
    disk = None
    try:
        import pathlib
        p = pathlib.Path(SESSIONS_JSON) if SESSIONS_JSON \
            else pathlib.Path(__file__).resolve().parent.parent / "sessions.json"
        disk = [x for x in json.loads(p.read_text(encoding="utf-8")) if x.get("id") == sid]
    except Exception as e:
        print(f"       (disk read: {e})")
    if disk:
        ok10 = "queue" in disk[0] and disk[0]["queue"] and disk[0].get("media_gen") == st(sid)["media_gen"]
        check("Q10 queue persists to disk", ok10, f"disk q={len(disk[0].get('queue') or [])} gen={disk[0].get('media_gen')}")
    else:
        check("Q10 queue persists to disk", False, "sessions.json not readable for this server dir")

    await hws.send(json.dumps({"t": "end"}))
    await asyncio.sleep(0.5)
    await hws.close()

    print(f"\n=== BINGE QUEUE: {'ALL PASS' if not FAIL else 'FAILURES: ' + ', '.join(FAIL)} "
          f"({len(PASS)}/{len(PASS) + len(FAIL)}) ===")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
