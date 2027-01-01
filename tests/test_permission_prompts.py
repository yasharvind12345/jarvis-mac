"""Jarvis never touches a macOS permission or password prompt.

In a live run it clicked "Allow" on a "would like to access files in your
Documents folder" prompt a dozen times. macOS ignored the clicks; nothing here did.
"""

import asyncio
import json

import pytest

from brain_host import as_brain_host
from freefall.act import alerts
from test_background_recovery import planner
from test_server import ack, client, send, until


def w(owner, layer=0):
    return {"kCGWindowOwnerName": owner, "kCGWindowLayer": layer}


def test_which_windows_block():
    assert alerts.blocking([w("Jarvis", 1000), w("UserNotificationCenter", 8), w("Safari")])
    assert alerts.blocking([w("Control Center", 25), w("universalAccessAuthWarn"), w("Finder")])  # in front
    assert not alerts.blocking([w("Finder"), w("universalAccessAuthWarn")])  # left behind other windows
    assert not alerts.blocking([w("Control Center", 25), w("Finder")])
    assert not alerts.blocking([])


@pytest.mark.parametrize("mode", ["drive", "background"])
@pytest.mark.parametrize("line", ["click 5 5", "press tab", 'type "x"', 'open "Finder"', "system mute"])
def test_nothing_is_sent_while_a_prompt_is_up(monkeypatch, mode, line):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [[line, 'done "ok"']], seen)
    monkeypatch.setattr(alerts, "prompt_up", lambda: True)

    async def run():
        async with client(mode, platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="count the files in my lab folder please")
            # until() fails if any command reaches the app on the way.
            return await until(ws, "task.updated", state="stopped")

    data = asyncio.run(asyncio.wait_for(run(), 20))
    assert len(seen) == 1  # stopped at once, not turn after turn
    assert "never answer those" in str(data["notes"])


@pytest.mark.parametrize("line", ["press cmd+w", "press cmd+shift+3"])
def test_a_line_jarvis_skips_does_not_end_the_task(monkeypatch, line):
    """Live: refusing to close the page to keep, or a second screenshot, stopped the whole task."""
    as_brain_host(monkeypatch, "macos")
    monkeypatch.setattr(alerts, "front_title", lambda: "Earth - Wikipedia")
    seen = []
    first = [line, line] if "shift" in line else [line]
    planner(monkeypatch, [first, ['done "ok"']], seen)

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="grab a screenshot then close all tabs except Earth please")
            while True:
                event = json.loads(await ws.recv())
                if event["type"] == "computer.commands":
                    for c in event["data"]["cmds"]:
                        await ack(ws, c)
                if event["type"] == "task.updated" and event["data"].get("state") in ("done", "stopped"):
                    return event["data"]["state"]

    assert asyncio.run(asyncio.wait_for(run(), 20)) == "done"
    assert len(seen) == 2


def test_the_front_title_is_read_behind_an_untitled_card_of_the_same_app():
    def w(pid, name, layer=0):
        return {"kCGWindowOwnerPID": pid, "kCGWindowLayer": layer, "kCGWindowName": name}

    page, card, other = w(1, "Earth - Wikipedia"), w(1, ""), w(2, "Downloads")
    assert alerts.title_of([w(9, "Menu", 25), card, page, other]) == "Earth - Wikipedia"
    assert alerts.title_of([card, other]) == ""  # never another app's title
    assert alerts.title_of([]) == ""
