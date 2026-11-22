"""Nickname cookie encoding tests (the '%20 in my name' bug).

The nickname lives in the `wp_nick` COOKIE, and the client writes it with
`encodeURIComponent`, so the server receives `John%20Doe` on the ws handshake.
Starlette hands cookie values back RAW (http.cookies.SimpleCookie does not
percent-decode), so without an explicit unquote the server joined and
broadcast the literal `%20` — and the client then prefilled the "Chatting as"
field from that hello frame, re-saving the broken value.

Pins all three surfaces that read the cookie:
  1. hello.nickname at join time
  2. the 'viewers' roster broadcast
  3. chat attribution when a message carries no nickname
plus a literal '+' and non-ASCII name (encodeURIComponent escaping), a name
that was never encoded, and a malformed percent sequence that must not kill
the connection.

Usage: python tests/nick_cookie_check.py <auth_token> [host:port]
Needs a running server with WATCHPARTY_DEV=1.
"""
import asyncio, json, sys, urllib.parse, urllib.request
import websockets

TOK = sys.argv[1] if len(sys.argv) > 1 else ""
HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1:8090"
FAILURES = 0


def check(label, ok, extra=""):
    global FAILURES
    FAILURES += 0 if ok else 1
    print(f"[{label:38s}] -> {'PASS' if ok else '**FAIL**'} {extra}")


def http(path, method="GET"):
    req = urllib.request.Request(f"http://{HOST}{path}", method=method)
    with urllib.request.urlopen(req, timeout=15) as f:
        return json.loads(f.read() or b"{}")


def new_session():
    return http(f"/api/dev/session?title=x&shelf=movies&t={TOK}", "POST")["id"]


async def recv_until(ws, types, timeout=8):
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if m.get("type") in types:
            return m


async def join(sid, cookie_value):
    """Connect with a raw Cookie header exactly as a browser would send it."""
    url = f"ws://{HOST}/ws/{sid}?t={TOK}"
    return await websockets.connect(
        url, additional_headers={"Cookie": f"wp_nick={cookie_value}"}
    )


async def case(label, cookie_value, expected):
    """Join with `cookie_value`; assert hello + roster + chat attribution."""
    sid = new_session()
    ws = await join(sid, cookie_value)
    try:
        hello = await recv_until(ws, {"hello"})
        check(f"{label}: hello", hello.get("nickname") == expected,
              f"got {hello.get('nickname')!r} want {expected!r}")

        # roster: drain until a viewers frame lists our viewer_id with a name
        vid = hello.get("viewer_id")
        name = None
        for _ in range(12):
            try:
                m = json.loads(await asyncio.wait_for(ws.recv(), 2))
            except asyncio.TimeoutError:
                break
            if m.get("type") == "viewers":
                for v in m.get("viewers") or []:
                    if v.get("id") == vid:
                        name = v.get("nickname")
        check(f"{label}: roster", name == expected, f"got {name!r} want {expected!r}")

        # chat with NO nickname -> server must fall back to the cookie
        await ws.send(json.dumps({"t": "chat", "text": "hi"}))
        msg = await recv_until(ws, {"chat"})
        said = (msg.get("message") or msg).get("nickname")
        check(f"{label}: chat attribution", said == expected, f"got {said!r}")
    finally:
        await ws.close()


async def malformed():
    """A junk percent sequence must not crash the socket."""
    sid = new_session()
    ws = await join(sid, "100%")
    try:
        hello = await recv_until(ws, {"hello"})
        check("malformed %: still joins", hello.get("type") == "hello",
              f"nickname={hello.get('nickname')!r}")
    finally:
        await ws.close()


async def main():
    enc = urllib.parse.quote
    await case("space", enc("John Doe"), "John Doe")
    await case("plus+unicode", enc("Ana+Lú 2"), "Ana+Lú 2")   # %2B %C3%BA %20
    await case("never-encoded", "PlainName", "PlainName")
    await case("multi-space", enc("Big  Bad  Wolf"), "Big  Bad  Wolf")
    await malformed()
    print(f"\n{FAILURES} failure(s)")
    sys.exit(1 if FAILURES else 0)


asyncio.run(main())
