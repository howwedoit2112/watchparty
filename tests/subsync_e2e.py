"""E2E two-browser test: host dropdown subtitles apply to EVERYONE.

The bug this pins down: the host's subtitle dropdown used to apply only in his
own browser (nothing was ever sent to the server), so "set it for everyone"
silently did nothing. The fix: a host pick is sent as {t:'track', sub_choice}
(server validates, broadcasts, persists) and every client force-follows a
PARTY change — resetting its local override; viewers can still re-pick locally
until the next host change.

Runs against a dev-mode server (WATCHPARTY_DEV=1) so it can create a
THROWAWAY session; if dev mode is off it SKIPS rather than touching a live
party. Use a sandbox instance (separate port + config) to avoid the live
server entirely.

Chrome A = HOST (&h= token), Chrome B = VIEWER. Both real headless Chrome.

Checks:
  S1. host picks ext:0 -> server sub_choice = {kind:ext, idx:0}
  V1. viewer follows -> subSel=ext:0, <track> showing, subTouched=false
  H1. host's own player shows it too
  V2. viewer picks off -> local only (subTouched=true)
  S2. server STILL ext:0 (viewer pick never reaches the server)
  H2. host player unaffected by the viewer's pick
  V3. unrelated broadcasts (play/pause) don't clobber the viewer's pick
  S3. host off -> server off
  V4. viewer follows host off (subTouched reset)
  V5. viewer picks off locally again
  S4. host ext:0 again -> server ext:0
  V6. STRICT: host change overrides the viewer's local pick
  E1. no JS errors / err boxes empty on either page

Usage:
    python tests/subsync_e2e.py <auth_token> [base_url] [cdp_port]
    # base_url default http://127.0.0.1:8090
    # cdp_port default 9241 (viewer runs on cdp_port+1; NEVER 9222 — Obscura)

Exit code 0 = all pass (or skip); 1 = regression found.
"""
import asyncio, json, shutil, subprocess, sys, time, urllib.error, urllib.request

import websockets

TOK = sys.argv[1] if len(sys.argv) > 1 else ""
BASE = (sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8090").rstrip("/")
CDP_PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 9241
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
SCRATCH = r"C:\Users\Derek\AppData\Local\hermes\cache\scratch"

PASS, FAIL = [], []


def check(label, ok, detail=""):
    (PASS if ok else FAIL).append(label)
    print(f"[{label:34s}] {'PASS' if ok else '**FAIL**'}  {detail}")


def sess(sid):
    with urllib.request.urlopen(f"{BASE}/api/session/{sid}?t={TOK}", timeout=10) as f:
        return json.loads(f.read())


class CDP:
    """Minimal client for one headless Chrome over CDP."""
    def __init__(self, name, port, profile):
        self.name, self.port, self.profile = name, port, profile
        self.proc = self.w = None
        self.mid = 0

    async def start(self):
        shutil.rmtree(self.profile, ignore_errors=True)
        self.proc = subprocess.Popen([
            CHROME, "--headless=new", f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile}", "--autoplay-policy=no-user-gesture-required",
            "--no-first-run", "--disable-gpu", "--mute-audio", "--window-size=1280,900",
            "about:blank",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        for _ in range(60):
            await asyncio.sleep(0.6)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=3) as f:
                    tg = json.load(f)
                pg = [t for t in tg if t.get("type") == "page"]
                if pg:
                    ws_url = pg[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
        assert ws_url, f"{self.name}: no page target"
        self.w = await websockets.connect(ws_url, max_size=32 * 1024 * 1024)

    async def call(self, method, params=None, timeout=30):
        self.mid += 1
        my = self.mid
        await self.w.send(json.dumps({"id": my, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.w.recv(), timeout))
            if msg.get("id") == my:
                return msg

    async def ev(self, expr, timeout=30):
        r = await self.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True}, timeout)
        res = r.get("result", {})
        if "exceptionDetails" in res:
            raise RuntimeError(f"{self.name} JS error: {res['exceptionDetails'].get('text')} :: {expr[:100]}")
        return res.get("result", {}).get("value")

    def kill(self):
        try:
            self.proc.kill()
        except Exception:
            pass


VIEW = ("JSON.stringify({v: subSel.value, m: (() => { const t=video.textTracks[0];"
        " return t ? t.mode : 'none'; })(), touched: subTouched})")


async def wait_until(fn, want, timeout=14, interval=0.4):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        last = await fn()
        if want(last):
            return last
        await asyncio.sleep(interval)
    return None


async def main():
    # ---- create a throwaway dev session (SKIP when dev mode is off) --------
    try:
        req = urllib.request.Request(
            f"{BASE}/api/dev/session?title=The%20Apothecary%20Diaries&season=1&episode=15&t={TOK}",
            method="POST")
        with urllib.request.urlopen(req, timeout=30) as f:
            s = json.loads(f.read())
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print("SKIP: dev endpoint disabled (start the server with WATCHPARTY_DEV=1)")
            return
        raise
    sid, host_tok = s["id"], s["host_token"]
    print(f"[session] {sid}  (delivery={s['delivery']}, subs={len(s.get('subs') or [])} sidecar)")

    host = CDP("host", CDP_PORT, f"{SCRATCH}\\chrome_wp_sub_host")
    view = CDP("viewer", CDP_PORT + 1, f"{SCRATCH}\\chrome_wp_sub_view")
    try:
        await host.start()
        await view.start()

        # ---- boot both players ------------------------------------------
        await host.call("Page.navigate", {"url": f"{BASE}/?s={sid}&t={TOK}&h={host_tok}"})
        await view.call("Page.navigate", {"url": f"{BASE}/?s={sid}&t={TOK}"})
        for c in (host, view):
            n = await wait_until(
                (lambda cc: lambda: cc.ev("document.getElementById('subSel') ? document.getElementById('subSel').options.length : 0"))(c),
                lambda v: v and v > 1, timeout=40)
            check(f"boot {c.name} (options>1)", n is not None, f"opts={n}")

        async def pick(c, key):
            return await c.ev(f"(() => {{ const s=document.getElementById('subSel');"
                              f" s.value={json.dumps(key)}; s.dispatchEvent(new Event('change'));"
                              f" return s.value; }})()")

        async def see(c):
            return json.loads(await c.ev(VIEW))

        # ---- S1: host picks ext:0 -> server updated ----------------------
        await pick(host, "ext:0")
        v = await wait_until(lambda: asyncio.to_thread(lambda: sess(sid)["tracks"]["sub_choice"]),
                             lambda x: x == {"kind": "ext", "idx": 0})
        check("S1 server got host pick", v is not None, f"sub_choice={v}")

        # ---- V1/H1: everyone follows -------------------------------------
        r = await wait_until(lambda: see(view),
                             lambda x: x["v"] == "ext:0" and x["m"] == "showing" and x["touched"] is False)
        check("V1 viewer follows host pick", r is not None, f"{r}")
        r = await wait_until(lambda: see(host),
                             lambda x: x["v"] == "ext:0" and x["m"] == "showing")
        check("H1 host player shows it too", r is not None, f"{r}")

        # ---- V2: viewer local override -----------------------------------
        await pick(view, "off")
        r = await wait_until(lambda: see(view),
                             lambda x: x["v"] == "off" and x["touched"] is True and x["m"] != "showing")
        check("V2 viewer local pick sticks", r is not None, f"{r}")
        await asyncio.sleep(2.5)
        ch = await asyncio.to_thread(lambda: sess(sid)["tracks"]["sub_choice"])
        check("S2 server unchanged by viewer", ch == {"kind": "ext", "idx": 0}, f"sub_choice={ch}")
        r = await see(host)
        check("H2 host unaffected by viewer", r["v"] == "ext:0" and r["m"] == "showing", f"{r}")

        # ---- V3: unrelated broadcasts don't clobber the viewer pick ------
        await host.ev("send({t:'play'})")
        await asyncio.sleep(1.2)
        await host.ev("send({t:'pause'})")
        await asyncio.sleep(1.2)
        r = await see(view)
        check("V3 broadcasts keep viewer pick", r["v"] == "off" and r["touched"] is True, f"{r}")

        # ---- S3/V4: host off -> viewer follows ---------------------------
        await pick(host, "off")
        v = await wait_until(lambda: asyncio.to_thread(lambda: sess(sid)["tracks"]["sub_choice"]),
                             lambda x: x == "off")
        check("S3 server went off", v is not None, f"sub_choice={v}")
        r = await wait_until(lambda: see(view),
                             lambda x: x["v"] == "off" and x["touched"] is False)
        check("V4 viewer follows host off", r is not None, f"{r}")

        # ---- V5: viewer picks off locally again (touched=true) -----------
        await pick(view, "off")
        r = await wait_until(lambda: see(view), lambda x: x["touched"] is True)
        check("V5 viewer touched again", r is not None, f"{r}")

        # ---- S4/V6: STRICT PROOF — host change overrides local pick ------
        await pick(host, "ext:0")
        v = await wait_until(lambda: asyncio.to_thread(lambda: sess(sid)["tracks"]["sub_choice"]),
                             lambda x: x == {"kind": "ext", "idx": 0})
        check("S4 server got ext:0 again", v is not None, f"sub_choice={v}")
        r = await wait_until(lambda: see(view),
                             lambda x: x["v"] == "ext:0" and x["m"] == "showing" and x["touched"] is False)
        check("V6 host change overrides local", r is not None, f"{r}")

        # ---- V7: viewer picks off locally, then RELOADS (fresh join) -----
        # The host-set party choice leads on join: neither the local pick nor
        # the saved pref survives the rejoin (party subs are ON again).
        await pick(view, "off")
        await wait_until(lambda: see(view), lambda x: x["touched"] is True)
        await view.call("Page.navigate", {"url": f"{BASE}/?s={sid}&t={TOK}"})
        n = await wait_until(
            lambda: view.ev("document.getElementById('subSel') ? document.getElementById('subSel').options.length : 0"),
            lambda v: v and v > 1, timeout=40)
        r = await wait_until(lambda: see(view),
                             lambda x: x["v"] == "ext:0" and x["m"] == "showing" and x["touched"] is False)
        check("V7 rejoin follows party choice", r is not None, f"{r}")

        # ---- V8: ws blip (no page reload) keeps the viewer's local override
        # Close the viewer's socket from the page; the client auto-reconnects
        # (~1s). The party choice is UNCHANGED across the blip, so the local
        # pick must survive (a reconnect is not a fresh join).
        await pick(view, "off")
        await wait_until(lambda: see(view), lambda x: x["touched"] is True)
        await view.ev("ws.close(); 'closed'")
        await asyncio.sleep(5)                    # client reconnects ~1-3s
        rs = await view.ev("ws.readyState")
        r = await see(view)
        check("V8 blip keeps local override", rs == 1 and r["touched"] is True and r["v"] == "off",
              f"ws={rs} {r}")

        # ---- V9: host still wins after the blip ---------------------------
        await pick(host, "off")
        v = await wait_until(lambda: asyncio.to_thread(lambda: sess(sid)["tracks"]["sub_choice"]),
                             lambda x: x == "off")
        check("S5 server off after blip", v is not None, f"sub_choice={v}")
        r = await wait_until(lambda: see(view), lambda x: x["touched"] is False)
        check("V9 viewer follows after blip", r is not None, f"{r}")

        # ---- E1: no errors -------------------------------------------------
        errs = [await c.ev("document.getElementById('err').textContent") for c in (host, view)]
        check("E1 no page errors", all(not e for e in errs), f"err boxes={errs}")
    finally:
        # end the throwaway session via the host page, then clean up
        try:
            await host.ev("send({t:'end'})")
            await asyncio.sleep(0.6)
        except Exception:
            pass
        host.kill()
        view.kill()

    print(f"\n=== HOST SUBTITLE SYNC E2E: {'ALL PASS' if not FAIL else 'FAILURES: ' + ', '.join(FAIL)} "
          f"({len(PASS)}/{len(PASS) + len(FAIL)}) ===")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
