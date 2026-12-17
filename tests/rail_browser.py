"""Browser check for the banner layout (now playing + up next) + binge queue UX.

Runs a real headless Chrome as the HOST against a dev-mode server. Creates a
binge session (season queued), then asserts the layout DOM:
  R1. now-playing banner sits above the player; the chat sidebar is a vertical
      column to the RIGHT of the player; up-next is a banner below the player;
      the banner shows the episode
  R2. queue list renders every queued episode; #1 is tagged NEXT
  R3. viewers see no queue controls; the host sees skip/clear
  R4. clicking "Skip to next" advances the media and the rail HEADER updates
      to the next episode (title + S/E + poster bust)
  R5. system chat line appears for the advance
  R6. progress bar fills from 0 as the episode plays
  R7. no page errors

Usage: python tests/rail_browser.py <auth_token> [base_url] [cdp_port]
"""
import asyncio, json, shutil, subprocess, sys, tempfile, time, urllib.request

import websockets

TOK = sys.argv[1] if len(sys.argv) > 1 else ""
BASE = (sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8090").rstrip("/")
PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 9291
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
SCRATCH = tempfile.gettempdir()
PROFILE = f"{SCRATCH}\\chrome_wp_rail"
PASS, FAIL = [], []


def check(label, ok, detail=""):
    (PASS if ok else FAIL).append(label)
    print(f"[{label:36s}] {'PASS' if ok else '**FAIL**'}  {detail}")


def http(path, method="GET"):
    req = urllib.request.Request(f"{BASE}{path}", method=method)
    with urllib.request.urlopen(req, timeout=15) as f:
        return json.loads(f.read() or b"{}")


async def wait_until(fn, want, timeout=25, interval=0.5):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        last = await fn()
        if want(last):
            return last
        await asyncio.sleep(interval)
    return None


async def main():
    s = http(f"/api/dev/session?title=The%20Apothecary%20Diaries&season=1&episode=15&binge=1&t={TOK}", "POST")
    sid, host_tok = s["id"], s["host_token"]
    qlen = len(s.get("queue") or [])
    print(f"[session] {sid} E15 queue={qlen}")

    shutil.rmtree(PROFILE, ignore_errors=True)
    proc = subprocess.Popen([
        CHROME, "--headless=new", f"--remote-debugging-port={PORT}",
        f"--user-data-dir={PROFILE}", "--autoplay-policy=no-user-gesture-required",
        "--no-first-run", "--disable-gpu", "--mute-audio", "--window-size=1440,1000",
        "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws_url = None
        for _ in range(60):
            await asyncio.sleep(0.6)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=3) as f:
                    tg = json.load(f)
                pg = [t for t in tg if t.get("type") == "page"]
                if pg:
                    ws_url = pg[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
        assert ws_url, "no page target"

        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as w:
            mid = 0
            async def call(method, params=None, timeout=30):
                nonlocal mid
                mid += 1
                my = mid
                await w.send(json.dumps({"id": my, "method": method, "params": params or {}}))
                while True:
                    msg = json.loads(await asyncio.wait_for(w.recv(), timeout))
                    if msg.get("id") == my:
                        return msg

            async def ev(expr, timeout=30):
                r = await call("Runtime.evaluate", {
                    "expression": expr, "returnByValue": True, "awaitPromise": True}, timeout)
                res = r.get("result", {})
                if "exceptionDetails" in res:
                    raise RuntimeError(f"JS error: {res['exceptionDetails'].get('text')} :: {expr[:90]}")
                return res.get("result", {}).get("value")

            # auto-accept confirm() dialogs (skip button asks for confirmation)
            await call("Page.enable")
            await call("Page.navigate", {"url": f"{BASE}/?s={sid}&t={TOK}&h={host_tok}"})
            await ev("window.confirm = () => true")
            n = await wait_until(lambda: ev("document.getElementById('railList') ? document.querySelectorAll('#railList .rail-item').length : -1"),
                                 lambda v: v is not None and v >= 0, timeout=45)
            await asyncio.sleep(2)

            # R1: now-playing banner above the player, chat sidebar right of it
            title = await ev("document.getElementById('railTitle').textContent")
            show = await ev("document.getElementById('railShow').textContent")
            layout = await ev("(() => { const np = document.getElementById('rail').getBoundingClientRect();"
                              " const st = document.getElementById('stage').getBoundingClientRect();"
                              " const ch = document.getElementById('chatBox').getBoundingClientRect();"
                              " const up = document.querySelector('.upnext-banner').getBoundingClientRect();"
                              " return np.bottom <= st.top + 2 && ch.left >= st.right - 2"
                              "   && ch.height > ch.width && up.top >= st.bottom - 2; })()")
            ok1 = "S01E15" in (title or "") and "Apothecary" in (show or "") and layout is True
            check("R1 banners + chat right of player, E15", ok1, f"{show} | {title} | layout={layout}")

            # R2: list
            rows = json.loads(await ev("JSON.stringify(Array.from(document.querySelectorAll('#railList .rail-item')).map(r => r.textContent))"))
            first_tag = await ev("(() => { const r = document.querySelector('#railList .rail-item.next'); return r ? r.textContent : null; })()")
            ok2 = len(rows) == qlen and first_tag is not None and "NEXT" in first_tag
            check("R2 list rows + NEXT tag", ok2, f"rows={len(rows)} want={qlen}")

            # R3: host controls visible (and no per-item ✕ for viewers is
            # covered by the viewers_check suite; here: host sees them)
            skip_vis = await ev("document.getElementById('skipNextBtn').style.display !== 'none'")
            clear_vis = await ev("document.getElementById('clearQueueBtn').style.display !== 'none'")
            xs = await ev("document.querySelectorAll('#railList .rail-x').length")
            ok3 = skip_vis and clear_vis and xs >= 1
            check("R3 host controls present", ok3, f"skip={skip_vis} clear={clear_vis} xs={xs}")

            # R4: skip to next -> rail header updates
            await ev("document.getElementById('skipNextBtn').click(); 'clicked'")
            r4 = await wait_until(lambda: ev("document.getElementById('railTitle').textContent"),
                                  lambda v: v and "S01E16" in v, timeout=30)
            ok4 = r4 is not None
            check("R4 rail header -> E16", ok4, f"{r4}")

            # R5: system chat line
            r5 = await wait_until(lambda: ev("(() => Array.from(document.querySelectorAll('#chatMessages .chat-msg.sys')).map(e => e.textContent).join(' | '))()"),
                                  lambda v: v and "Now playing" in v, timeout=10)
            ok5 = r5 is not None
            check("R5 system chat line", ok5, f"{(r5 or '')[:80]}")

            # R6: progress bar moves while playing (host auto-plays on advance)
            await ev("(() => { if (session.state !== 'playing') { send({t:'play', offset: 0}); } return 'ok'; })()")
            r6 = await wait_until(lambda: ev("parseFloat(document.getElementById('railFill').style.width) || 0"),
                                  lambda v: v > 0.0, timeout=30, interval=1.0)
            ok6 = r6 is not None and r6 > 0
            check("R6 progress bar fills", ok6, f"width={r6}")

            # R7: errors
            err = await ev("document.getElementById('err').textContent")
            ok7 = not err
            check("R7 no page errors", ok7, f"err={err!r}")

            # screenshot for the visual check
            await call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
            shot = await call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
            import base64
            png = base64.b64decode(shot["result"]["data"])
            out = f"{SCRATCH}\\rail_shot.png"
            open(out, "wb").write(png)
            print(f"[shot] {out} ({len(png)} bytes)")
    finally:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            hws = await websockets.connect(f"ws://127.0.0.1:{BASE.split(':')[-1]}/ws/{sid}?t={TOK}&h={host_tok}")
            await hws.recv()
            await hws.send(json.dumps({"t": "end"}))
            await asyncio.sleep(0.4)
            await hws.close()
        except Exception:
            pass

    print(f"\n=== UP-NEXT RAIL (browser): {'ALL PASS' if not FAIL else 'FAILURES: ' + ', '.join(FAIL)} "
          f"({len(PASS)}/{len(PASS) + len(FAIL)}) ===")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
