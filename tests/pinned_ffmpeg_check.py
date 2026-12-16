"""End-to-end check that the app now transcodes with the PINNED ffmpeg and that
the resulting HLS carries audio in every segment.

Sandbox on :8097 (dev mode, no bot), one short episode, full encode.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SB = Path(tempfile.gettempdir()) / "wp_pin_sb"
TOK = "sbtok_pin_check"
PORT = 8097
TITLE = "The Lord of the Rings - The Fellowship of the Ring (2001)"  # 4K HEVC -> transcode


def http(path, method="GET", timeout=60):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def main():
    if SB.exists():
        shutil.rmtree(SB, ignore_errors=True)
    SB.mkdir(parents=True)
    shutil.copy2(REPO / "watchparty.py", SB / "watchparty.py")
    shutil.copytree(REPO / "static", SB / "static")
    shutil.copy2(REPO / "library_cache.json", SB / "library_cache.json")
    cfg = json.loads((REPO / "config.json").read_text())
    cfg.update({"port": PORT, "bind": "127.0.0.1", "base_url": f"http://127.0.0.1:{PORT}",
                "bot_token": "", "auth_token": TOK})
    (SB / "config.json").write_text(json.dumps(cfg, indent=2))
    print("pinned ffmpeg:", cfg["ffmpeg"])

    env = dict(os.environ, WATCHPARTY_DEV="1")
    for k in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME"):
        env.pop(k, None)
    out = open(SB / "server.out", "wb")
    srv = subprocess.Popen([str(REPO / ".venv" / "Scripts" / "python.exe"), "watchparty.py"],
                           cwd=str(SB), env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        for _ in range(120):
            try:
                if http("/api/health", timeout=2)[0] == 200:
                    break
            except Exception:
                time.sleep(0.5)
        st, body = http(f"/api/dev/session?title={urllib.parse.quote(TITLE)}&season=1&episode=1&t={TOK}",
                        method="POST")
        s = json.loads(body)
        sid = s["id"]
        print(f"session {sid} delivery={s['delivery']} duration={s['duration']:.0f}s")
        assert s["delivery"] != "direct", "expected transcode"

        start_log = (SB / "logs" / "watchparty.log").read_text(errors="replace")
        assert cfg["ffmpeg"] in start_log, "app did not log the pinned ffmpeg path"
        print("startup log confirms the pinned binary")

        http(f"/api/hls/{sid}/index.m3u8?t={TOK}")
        d = SB / "hls" / sid
        import re
        # let it encode ~2 minutes of media, then verify the writer + its audio
        total = 0.0
        for _ in range(150):
            time.sleep(2)
            pl = d / "index.m3u8"
            if pl.is_file():
                total = sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", pl.read_text()))
                if total >= 120:
                    break
        exe = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
                              "Where-Object { $_.CommandLine -match 'wp_pin_sb' } | "
                              "Select-Object -ExpandProperty ExecutablePath"],
                             capture_output=True, text=True).stdout
        print(f"running ffmpeg: {[x for x in exe.splitlines() if 'ffmpeg' in x]}")
        assert cfg["ffmpeg"].replace("/", "\\") in exe.replace("/", "\\"), "app spawned the WRONG ffmpeg"

        segs = sorted(d.glob("seg*.ts"), key=lambda p: int(p.stem[3:]))
        print(f"encoded {total:.0f}s in {len(segs)} segments")
        bad = []
        for seg in segs:
            r = subprocess.run([cfg["ffprobe"], "-v", "error", "-select_streams", "a",
                                "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(seg)],
                               capture_output=True, text=True)
            n = len([x for x in r.stdout.splitlines() if x.strip()])
            if n == 0:
                bad.append(seg.name)
            print(f"  {seg.name}: audio packets={n}")
        assert total >= 120 and segs and not bad, (
            f"insufficient audio output: duration={total:.0f}s, segments={len(segs)}, bad={bad}")

        ff_log = (SB / "hls" / f"ffmpeg_{sid}.log")
        content = ff_log.read_text(errors="replace") if ff_log.is_file() else ""
        print(f"ffmpeg log ({len(content)} bytes): {content[:300] or '(clean)'}")
        print("\nPASS — pinned ffmpeg, audio present in every segment")
    finally:
        try:
            srv.terminate(); srv.wait(timeout=10)
        except Exception:
            pass
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
                        "Where-Object { $_.CommandLine -match 'wp_pin_sb' } | "
                        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
                       capture_output=True)


if __name__ == "__main__":
    main()
