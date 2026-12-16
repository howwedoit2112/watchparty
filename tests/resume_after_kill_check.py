r"""Prove the HLS resume fix: kill the encoder mid-encode and assert that
ensure_hls_runner() continues from the frontier instead of (a) leaving the
party dead-ended at the frontier, or (b) wiping hours of segments.

Run:  <repo>\.venv\Scripts\python.exe tests/resume_after_kill_check.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CFG = json.loads((REPO / "config.json").read_text(encoding="utf-8"))
FFPROBE = CFG.get("ffprobe") or "ffprobe"
SB = Path(tempfile.gettempdir()) / "wp_resume_sb"
TOK = "sbtok_resume_check"
PORT = 8097
TITLE = "The Lord of the Rings - The Fellowship of the Ring (2001)"


def http(path, method="GET", timeout=30):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def frontier(playlist_text):
    import re
    return sum(float(m) for m in re.findall(r"#EXTINF:([\d.]+)", playlist_text))


def prep():
    if SB.exists():
        shutil.rmtree(SB, ignore_errors=True)
    SB.mkdir(parents=True)
    shutil.copy2(REPO / "watchparty.py", SB / "watchparty.py")
    shutil.copytree(REPO / "static", SB / "static")
    shutil.copy2(REPO / "library_cache.json", SB / "library_cache.json")
    repo_cfg = json.loads((REPO / "config.json").read_text())
    cfg = {
        # pin the transcoder exactly like the app does, or the sandbox silently
        # exercises the PATH build (the known-bad 9.0.1)
        "ffmpeg": repo_cfg.get("ffmpeg"), "ffprobe": repo_cfg.get("ffprobe"),
        "port": PORT, "bind": "127.0.0.1", "base_url": f"http://127.0.0.1:{PORT}",
        "movies_dir": repo_cfg.get("movies_dir"),
        "tv_dir": repo_cfg.get("tv_dir"),
        "bot_token": "", "auth_token": TOK,
    }
    (SB / "config.json").write_text(json.dumps(cfg, indent=2))


def start_server():
    env = dict(os.environ, WATCHPARTY_DEV="1")
    for k in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME"):
        env.pop(k, None)
    log = open(SB / "server.out", "wb")
    p = subprocess.Popen([str(REPO / ".venv" / "Scripts" / "python.exe"), "watchparty.py"],
                         cwd=str(SB), env=env, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(120):
        try:
            if http("/api/health", timeout=2)[0] == 200:
                return p
        except Exception:
            time.sleep(0.5)
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
    raise SystemExit("sandbox server did not come up; see server.out")


def kill_ffmpeg_for(sid):
    """Kill the encoder the way a crash would (process gone, files left)."""
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
                          "Where-Object { $_.CommandLine -match '%s' } | "
                          "Select-Object -ExpandProperty ProcessId" % sid],
                         capture_output=True, text=True).stdout
    pids = [int(x) for x in out.split() if x.strip().isdigit()]
    for pid in pids:
        subprocess.run(["powershell", "-NoProfile", "-Command", f"Stop-Process -Id {pid} -Force"])
    return pids


def main():
    prep()
    srv = start_server()
    try:
        st, body = http(f"/api/dev/session?title={urllib.parse.quote(TITLE)}&t={TOK}", method="POST")
        sess = json.loads(body)
        sid = sess["id"]
        print(f"session {sid} delivery={sess['delivery']} duration={sess['duration']:.0f}s")
        assert sess["delivery"] != "direct", "expected a transcode path for this 4K HEVC file"

        hls = SB / "hls" / sid
        # 1. start the encode and let it produce media (503 = first segment
        # not ready yet on a slow transcode; retry until the playlist serves)
        for _ in range(120):
            try:
                http(f"/api/hls/{sid}/index.m3u8?t={TOK}")
                break
            except urllib.error.HTTPError as e:
                if e.code != 503:
                    raise
                time.sleep(0.5)
        target = 120.0
        for _ in range(120):
            pl = (hls / "index.m3u8").read_text(errors="replace") if (hls / "index.m3u8").is_file() else ""
            f = frontier(pl)
            if f >= target:
                break
            time.sleep(0.5)
        f_before = frontier((hls / "index.m3u8").read_text(errors="replace"))
        segs_before = len(list(hls.glob("seg*.ts")))
        print(f"encode running: frontier={f_before:.0f}s segments={segs_before}")
        assert f_before >= target, f"encoder too slow to test ({f_before:.0f}s)"

        # 2. kill it exactly like a crash / SMB hiccup would
        killed = kill_ffmpeg_for(sid)
        print(f"killed encoder pids={killed}")
        assert killed, "no ffmpeg found to kill"
        time.sleep(1.0)

        # 3. the party is parked AT the frontier (the dead-end case) — ask for
        #    the playlist the way a waiting client does
        http(f"/api/hls/{sid}/index.m3u8?t={TOK}")

        survivors = len(list(hls.glob("seg*.ts")))
        print(f"after playlist request: segments={survivors} (was {segs_before})")
        assert survivors >= segs_before, "REGRESSION: segments were wiped instead of kept"
        assert (hls / "seg000000.ts").is_file(), "REGRESSION: origin segment deleted"

        # 4. and it must actually resume: new segments must appear and the
        #    frontier must pass the kill point for real
        segs_at_kill = survivors
        ok, pl, f_now, fresh = False, "", f_before, []
        for _ in range(240):
            pl = (hls / "index.m3u8").read_text(errors="replace")
            f_now = frontier(pl)
            names = [ln.strip() for ln in pl.splitlines() if ln.strip().endswith(".ts")]
            fresh = [n for n in names if int(n[3:9]) >= segs_at_kill and (hls / n).is_file()]
            if f_now > f_before + 20 and len(fresh) >= 2:
                ok = True
                break
            time.sleep(0.5)
        print(f"frontier now={f_now:.0f}s (kill point {f_before:.0f}s) new_segments={len(fresh)}")
        assert ok, "REGRESSION: encode did not resume from the frontier"

        # 5. the resumed segment must sit where the playlist says it does:
        #    absolute media PTS (the old ones do: seg0 starts at ~1.4s)
        def pts(f):
            return float(subprocess.run(
                [FFPROBE, "-v", "error", "-show_entries", "format=start_time",
                 "-of", "csv=p=0", str(f)], capture_output=True, text=True).stdout.strip() or 0)

        # the first entry that is a NEW file on disk; the playlist tells us where
        # the timeline says it sits, the segment's own PTS tells us where the
        # media says it sits. They must agree or hls.js plays a different
        # position than the party clock.
        pos, dur, first_new, new_pos = 0.0, 0.0, None, 0.0
        for ln in pl.splitlines():
            ln = ln.strip()
            if ln.startswith("#EXTINF:"):
                dur = float(ln.split(":")[1].rstrip(","))
                pos += dur
            elif ln.endswith(".ts") and first_new is None and int(ln[3:9]) >= segs_at_kill:
                first_new, new_pos = ln, pos - dur
        assert first_new and (hls / first_new).is_file(), f"no new segment found ({first_new})"
        p = pts(hls / first_new)
        print(f"{first_new}: playlist_pos={new_pos:.1f}s  pts={p:.1f}s (kill point {f_before:.1f}s)")
        assert abs(new_pos - p) < 4.0, "REGRESSION: resumed segment PTS does not match the playlist timeline"
        assert new_pos >= f_before - 6, "REGRESSION: resumed segment sits far from the kill point"

        # 6. playlist must stay coherent: no duplicate segment URIs, monotonic
        names = [ln.strip() for ln in pl.splitlines() if ln.strip().endswith(".ts")]
        assert len(names) == len(set(names)), "REGRESSION: duplicate segment entries after resume"
        idx = [int(n[3:9]) for n in names]
        assert idx == sorted(idx), "REGRESSION: playlist segment order broke after resume"
        print(f"playlist coherent: {len(names)} entries, last={names[-1]}")
        print("\nPASS — encoder resumes from the frontier, keeps old segments, timeline continuous")
    finally:
        try:
            srv.terminate(); srv.wait(timeout=10)
        except Exception:
            pass
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
                        "Where-Object { $_.CommandLine -match 'wp_resume_sb' } | "
                        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
                       capture_output=True)


if __name__ == "__main__":
    import urllib.parse  # noqa: E402  (used in main)
    main()
