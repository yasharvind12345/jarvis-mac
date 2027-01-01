"""A task closes at most MAX_CLOSES tabs, windows or apps, and a failed run
that closed some is not retried on its own.

Found in the 100-task run: "close this tab" was misread, and the planner pressed
cmd+w about 40 times across turns. Every press changed the screen, so the repeat
guard saw progress, and the automatic retry started the same loop again. The
user's own Chrome window was closed.
"""

import asyncio
import json

from freefall.brain.loop import MAX_CLOSES, closes_something
from freefall.commands import parse_line
from freefall.experience import CLOSES
from brain_host import as_brain_host
from test_background_recovery import planner
from test_server import ack, client, frame, send


def test_which_presses_close_something():
    for line in ("press cmd+w", "press cmd+shift+w", "press cmd+alt+w", "press cmd+q", "press ctrl+w", "press alt+f4"):
        assert closes_something(parse_line(line)), line
    for line in ("press cmd+t", "press cmd+l", "press w", "click 10 10"):
        assert not closes_something(parse_line(line, width=100, height=100)), line


def test_a_run_that_closed_things_is_not_retried():
    assert CLOSES.search("open \"Google Chrome\" (ok) → press cmd+w (ok)")
    assert not CLOSES.search("press cmd+t (ok) → type text (ok)")


def test_the_seventh_close_in_a_task_is_refused_and_stops_it(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    seen = []
    planner(monkeypatch, [["press cmd+w"]] * 12, seen)
    sent = []

    async def run():
        async with client("drive", platform="macos", drive_consent=True) as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await send(ws, "input.text.append", text="close this tab")
            async with asyncio.timeout(20):
                while True:
                    ev = json.loads(await ws.recv())
                    if ev["type"] == "computer.commands":
                        for c in ev["data"]["cmds"]:
                            sent.append(c["line"])
                            await ack(ws, c)
                            # Each close shows another tab: the screen changes, so the repeat guard sees progress.
                            await ws.send(frame(18 + len(sent), ("black", "white")[len(sent) % 2]))
                    elif ev["type"] == "task.updated" and ev["data"].get("state") in ("stopped", "done", "failed"):
                        return

    asyncio.run(run())
    assert sent.count("press cmd+w") == MAX_CLOSES
