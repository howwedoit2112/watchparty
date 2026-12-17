"""Offline regression: Discord /end and /status on a browse (shelf) session.

A browse session has item=None until the host picks media; these commands must
not index s.item['title'] (the crash fixed from 2026-12-16). Uses fake
interaction objects and never starts the web server or bot.
"""
import asyncio
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import watchparty as wp  # noqa: E402


class FakeResponse:
    def __init__(self):
        self.sent = []

    async def send_message(self, message=None, **kwargs):
        self.sent.append((message, kwargs))


class FakeInteraction:
    def __init__(self, channel_id):
        self.response = FakeResponse()
        self.channel_id = channel_id
        self.user = types.SimpleNamespace(id=1)


async def main():
    # Never touch the live sessions.json from an offline test.
    wp.save_sessions = lambda: None  # type: ignore

    s = wp.Session(None, shelf="movies")
    s.channel_id = 424242
    s.host_user = 1
    wp.SESSIONS[s.id] = s

    status_inter = FakeInteraction(424242)
    await wp.status.callback(status_inter)  # type: ignore
    status_msg = status_inter.response.sent[-1][0]
    assert "Browsing the movies library" in status_msg, status_msg

    end_inter = FakeInteraction(424242)
    await wp.end.callback(end_inter)  # type: ignore
    end_msg = end_inter.response.sent[-1][0]
    assert "movies browse" in end_msg.lower() and "ended" in end_msg.lower(), end_msg
    assert s.id not in wp.SESSIONS, "browse session should be removed from SESSIONS"

    # Defensive fallback: session with no item and no shelf must not crash either.
    s2 = wp.Session(None, shelf="shows")
    s2.shelf = None
    s2.channel_id = 434343
    s2.host_user = 1
    wp.SESSIONS[s2.id] = s2
    end2 = FakeInteraction(434343)
    await wp.end.callback(end2)  # type: ignore
    assert "watch party ended" in end2.response.sent[-1][0].lower()

    print("PASS — /end and /status handle browse sessions without media")


if __name__ == "__main__":
    asyncio.run(main())
