"""Library drawer UI checks in a REAL Chrome over CDP: opaque panel, three ways out,
phone bottom sheet, and the recently-played strip/rows.

Usage: drawer_ui_check.py <auth_token> <host:port>

Needs a WATCHPARTY_DEV=1 sandbox (mints a browse session for a host link). NEVER uses
CDP port 9222 (Obscura owns it); the port is 9235 and every run gets a fresh profile.
"""
import asyncio, json, os, shutil, subprocess, sys, tempfile, time, urllib.parse, urllib.request
import websockets

TOK = sys.argv[1]
BASE = f"http://{sys.argv[2]}"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
PORT = 9235
UDD = os.path.join(tempfile.gettempdir(), "wp_drawer_ui_%d" % int(time.time()))

out = {"errors": []}


def api(path, method="GET"):
    sep = "&" if "?" in path else "?"
    req = urllib.request.Request(f"{BASE}{path}{sep}t={TOK}", method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


class CDP:
    def __init__(self, ws): self.ws = ws; self.n = 0
    async def call(self, method, **params):
        self.n += 1
        mid = self.n
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=30))
            if msg.get("id") == mid:
                if "error" in msg: raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            if msg.get("method") == "Runtime.exceptionThrown":
                out["errors"].append(str(msg["params"]["exceptionDetails"].get("text")))
            if msg.get("method") == "Log.entryAdded" and msg["params"]["entry"]["level"] == "error":
                out["errors"].append(msg["params"]["entry"]["text"][:200])
    async def js(self, expr):
        r = await self.call("Runtime.evaluate", expression=expr, returnByValue=True,
                            awaitPromise=True)
        return r.get("result", {}).get("value")


async def main():
    # A fresh sandbox has no history: history_touch() skips media-less browse
    # sessions, so seed one real media session (then end it) before the shelf.
    lib = api("/api/library")
    seed = api("/api/dev/session?title=" + urllib.parse.quote(lib["movies"][0]["title"]), "POST")
    async with websockets.connect(
            f"ws://{sys.argv[2]}/ws/{seed['id']}?t={TOK}&h={seed['host_token']}") as ws:
        await ws.recv()
        await ws.send(json.dumps({"t": "end"}))
        await asyncio.sleep(0.3)

    sess = api("/api/dev/session?title=x&shelf=movies", "POST")
    sid, htok = sess["id"], sess["host_token"]
    url = f"{BASE}/?s={sid}&t={TOK}&h={htok}"
    out["url_sid"] = sid

    shutil.rmtree(UDD, ignore_errors=True)
    proc = subprocess.Popen([CHROME, "--headless=new", f"--remote-debugging-port={PORT}",
                             f"--user-data-dir={UDD}", "--autoplay-policy=no-user-gesture-required",
                             "--no-first-run", "--no-default-browser-check", "--disable-gpu",
                             "--mute-audio", "--window-size=1280,900", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        target = None
        for _ in range(40):
            try:
                lst = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=2).read())
                target = next((t for t in lst if t.get("type") == "page"), None)
                if target: break
            except Exception:
                pass
            await asyncio.sleep(0.5)
        assert target, "no page target"
        async with websockets.connect(target["webSocketDebuggerUrl"], max_size=20 * 1024 * 1024) as ws:
            cdp = CDP(ws)
            await cdp.call("Runtime.enable"); await cdp.call("Log.enable"); await cdp.call("Page.enable")
            await cdp.call("Page.navigate", url=url)
            ready = False
            for _ in range(60):
                await asyncio.sleep(0.5)
                try:
                    if await cdp.js("typeof session !== 'undefined' && session && typeof amHost !== 'undefined' && amHost === true"):
                        ready = True; break
                except Exception:
                    pass
            out["booted_and_host"] = ready
            await asyncio.sleep(1.5)   # let loadHistory() land

            # ---------- desktop ----------
            out["desktop"] = await cdp.js("""(() => {
              const d = document.getElementById('libDrawer');
              const probe = document.createElement('span');
              probe.style.color = getComputedStyle(document.documentElement).getPropertyValue('--card');
              document.body.appendChild(probe);
              const cardRgb = getComputedStyle(probe).color; probe.remove();
              return {display:getComputedStyle(d).display,
                      bg:getComputedStyle(d).backgroundColor,
                      cardRgb,
                      border:getComputedStyle(d).borderRightColor,
                      strip:getComputedStyle(document.getElementById('lastPlayed')).display,
                      stripText:document.getElementById('lpText').textContent,
                      hasClose: !!document.getElementById('libClose'),
                      histRows: document.querySelectorAll('#libHistory .libRow').length};
            })()""")
            out["desktop"]["btn_display"] = await cdp.js(
                "getComputedStyle(document.getElementById('libBtn')).display")

            # The host's drawer AUTO-OPENS on a browse session (applyState), so
            # normalise to closed first — otherwise the ☰ click toggles it shut.
            out["auto_opened_for_host"] = out["desktop"]["display"] == "block"
            await cdp.js("toggleLib(false)")
            await asyncio.sleep(0.4)
            out["desktop_closed"] = await cdp.js("""(() => {
              const btn = document.getElementById('libBtn').getBoundingClientRect();
              const el = document.elementFromPoint(btn.left + btn.width/2, btn.top + btn.height/2);
              return {btnHit: !!(el && el.closest('#libBtn')),
                      drawer: getComputedStyle(document.getElementById('libDrawer')).display};
            })()""")
            await cdp.js("if (document.getElementById('libDrawer').style.display !== 'none') toggleLib(false)")
            await asyncio.sleep(0.4)
            # open via the ☰ button
            await cdp.js("document.getElementById('libBtn').click()")
            await asyncio.sleep(0.8)
            out["after_open"] = await cdp.js("""(() => {
              const d = document.getElementById('libDrawer'), b = document.getElementById('libBackdrop');
              const r = d.getBoundingClientRect();
              const btn = document.getElementById('libBtn').getBoundingClientRect();
              const el = document.elementFromPoint(btn.left + btn.width/2, btn.top + btn.height/2);
              return {drawer:getComputedStyle(d).display, bg:getComputedStyle(d).backgroundColor,
                      backdrop:getComputedStyle(b).display,
                      rect:{x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height)},
                      btnHit: !!(el && el.closest('#libBtn')), btnAt: el ? (el.id || el.tagName) : null,
                      histRows: document.querySelectorAll('#libHistory .libRow').length,
                      histFirst: (document.querySelector('#libHistory .libRow span')||{}).textContent,
                      searchFocused: document.activeElement === document.getElementById('libSearch')};
            })()""")

            # ---------- title legibility (user-reported: names truncated) ----------
            out["titles"] = await cdp.js("""(() => {
              const rows = [...document.querySelectorAll('#libList .libRow > span:first-child')];
              let longest = null, clipped = [];
              for (const el of rows) {
                const r = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                const cut = el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1;
                const rec = {text: el.textContent, w: Math.round(r.width), h: Math.round(r.height),
                             sw: el.scrollWidth, sh: el.scrollHeight, wrapped: cs.whiteSpace !== 'nowrap'};
                if (!longest || (rec.text || '').length > (longest.text || '').length) longest = rec;
                if (cut) clipped.push(rec.text);
              }
              const d = document.getElementById('libDrawer').getBoundingClientRect();
              return {count: rows.length, drawerW: Math.round(d.width), longest,
                      clippedCount: clipped.length, clippedSample: clipped.slice(0, 5)};
            })()""")

            # long-title WRAP proof: filter to the library's longest title and
            # require >1 line, unclipped (works for any library, not just one)
            wrap_q = max((m["title"] for m in lib["movies"]), key=len)
            await cdp.js(
                "(() => { const s=document.getElementById('libSearch'); s.value="
                + json.dumps(wrap_q)
                + "; s.dispatchEvent(new Event('input')); })()")
            await asyncio.sleep(0.6)
            out["wrap"] = await cdp.js("""(() => {
              const rows = [...document.querySelectorAll('#libList .libRow > span:first-child')]
                             .map(el => ({t:el.textContent, h:Math.round(el.getBoundingClientRect().height),
                                          sh:el.scrollHeight, lh:parseFloat(getComputedStyle(el).lineHeight)}))
                             .sort((a,b) => b.t.length - a.t.length);
              const m = rows[0] || null;
              return {n:rows.length, longest:m,
                      lines: m ? Math.round(m.h / m.lh) : 0,
                      fullyVisible: m ? m.sh <= m.h + 1 : false};
            })()""")
            await cdp.js("""(() => { const s=document.getElementById('libSearch');
                                      s.value=''; s.dispatchEvent(new Event('input')); })()""")
            await asyncio.sleep(0.3)

            # close with ✕
            await cdp.js("document.getElementById('libClose').click()")
            await asyncio.sleep(0.4)
            out["close_x"] = await cdp.js(
                "getComputedStyle(document.getElementById('libDrawer')).display + '/' + getComputedStyle(document.getElementById('libBackdrop')).display")

            # reopen, close with Escape
            await cdp.js("document.getElementById('libBtn').click()")
            await asyncio.sleep(0.4)
            await cdp.js("document.getElementById('libSearch').focus()")
            for typ in ("keyDown", "keyUp"):
                await cdp.call("Input.dispatchKeyEvent", type=typ, key="Escape", code="Escape",
                               windowsVirtualKeyCode=27, nativeVirtualKeyCode=27)
            await asyncio.sleep(0.4)
            out["close_esc"] = await cdp.js("getComputedStyle(document.getElementById('libDrawer')).display")

            # reopen, close by tapping the backdrop
            await cdp.js("document.getElementById('libBtn').click()")
            await asyncio.sleep(0.4)
            for typ in ("mousePressed", "mouseReleased"):
                await cdp.call("Input.dispatchMouseEvent", type=typ, x=1100, y=600, button="left",
                               clickCount=1)
            await asyncio.sleep(0.4)
            out["close_backdrop"] = await cdp.js("getComputedStyle(document.getElementById('libDrawer')).display")

            # ---------- phone ----------
            await cdp.call("Emulation.setDeviceMetricsOverride", width=390, height=844,
                           deviceScaleFactor=3, mobile=True)
            await asyncio.sleep(0.8)
            out["phone_closed"] = await cdp.js("""(() => {
              const btn = document.getElementById('libBtn').getBoundingClientRect();
              const el = document.elementFromPoint(btn.left + btn.width/2, btn.top + btn.height/2);
              return {btnVisible: btn.width > 0 && getComputedStyle(document.getElementById('libBtn')).display !== 'none',
                      btnHit: !!(el && el.closest('#libBtn')), btnAt: el ? (el.id || el.tagName) : null,
                      label: document.querySelector('#libBtn .lib-btn-label') ? getComputedStyle(document.querySelector('#libBtn .lib-btn-label')).display : 'missing',
                      vw: innerWidth, vh: innerHeight};
            })()""")
            await cdp.js("document.getElementById('libBtn').click()")
            await asyncio.sleep(0.8)
            out["phone_open"] = await cdp.js("""(() => {
              const d = document.getElementById('libDrawer');
              const r = d.getBoundingClientRect();
              const btn = document.getElementById('libBtn').getBoundingClientRect();
              return {rect:{x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),h:Math.round(r.height)},
                      bottomSheet: Math.round(r.bottom) === innerHeight && r.y > 100 && Math.round(r.width) === innerWidth,
                      coversButton: !(r.y > btn.bottom),
                      btnStillHit: (() => { const el = document.elementFromPoint(btn.left+btn.width/2, btn.top+btn.height/2);
                                            return !!(el && el.closest('#libBtn')); })(),
                      grip: (() => {
                        const g = document.querySelector('.lib-grip');
                        return g ? getComputedStyle(g).display : 'missing';
                      })(),
                      sheetMax: getComputedStyle(d).maxHeight,
                      histRows: document.querySelectorAll('#libHistory .libRow').length};
            })()""")
            # replay button reachable on the phone (host)
            out["phone_replay_clickable"] = await cdp.js("""(() => {
              const b = document.querySelector('#libHistory .libRow .libPlay');
              if (!b) return 'no replay button';
              const r = b.getBoundingClientRect();
              const el = document.elementFromPoint(r.left + r.width/2, r.top + r.height/2);
              return !!(el && el.closest('.libPlay'));
            })()""")
    finally:
        proc.terminate()
        try: proc.wait(timeout=10)
        except Exception: proc.kill()
        shutil.rmtree(UDD, ignore_errors=True)

    print(json.dumps(out, indent=2))
    fails = []
    if not out.get("booted_and_host"): fails.append("page never became host")
    if out["desktop"]["bg"] != out["desktop"].get("cardRgb"):
        fails.append("drawer background not opaque card color")
    if not str(out["desktop"].get("cardRgb", "")).startswith("rgb("):
        fails.append("--card is not an opaque rgb color")
    if out["desktop"]["strip"] == "none": fails.append("last-played strip hidden")
    if not out["desktop"]["stripText"].startswith("Last played:"): fails.append("strip text wrong")
    if not out["desktop"]["hasClose"]: fails.append("no close button")
    if out["desktop"]["histRows"] < 1: fails.append("no history rows")
    if out["after_open"]["drawer"] != "block": fails.append("drawer did not open")
    if out["after_open"]["backdrop"] != "block": fails.append("backdrop not shown")
    # While a modal drawer is open its backdrop sits over the ☰ by design; what must
    # hold is that ☰ is clickable whenever the drawer is CLOSED.
    if not out["desktop_closed"]["btnHit"]: fails.append("desktop: ☰ not clickable while closed")
    if out["after_open"]["btnAt"] != "libBackdrop": fails.append("open drawer lacks a backdrop over the page")
    if out["close_x"] != "none/none": fails.append("✕ did not close")
    if out["close_esc"] != "none": fails.append("Esc did not close")
    if out["close_backdrop"] != "none": fails.append("backdrop tap did not close")
    if not out["phone_closed"]["btnHit"]: fails.append("phone: ☰ not clickable while closed")
    if not out["phone_open"]["bottomSheet"]: fails.append("phone: drawer is not a bottom sheet")
    if out["phone_open"]["coversButton"]: fails.append("phone: sheet covers the ☰ button")
    if out["phone_open"]["grip"] == "missing": fails.append("no sheet grip")
    if out["phone_replay_clickable"] is not True: fails.append("phone: replay button not clickable")
    if out["wrap"]["n"] < 1: fails.append("wrap: no title rows matched the long-title filter")
    if out["wrap"]["lines"] < 2: fails.append("wrap: longest title did not wrap to >1 line")
    if not out["wrap"]["fullyVisible"]: fails.append("wrap: longest title is clipped")
    if out["errors"]: fails.append("page errors: %s" % out["errors"][:3])
    print("\nFAILURES:" if fails else "\n=== DRAWER UI: ALL CHECKS PASSED ===")
    for f in fails: print("  -", f)
    return len(fails)


sys.exit(1 if asyncio.run(main()) else 0)
