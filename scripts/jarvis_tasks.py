"""100 everyday Jarvis tasks (scripts/JARVIS_100_TASKS.md), run for real through the running app
and checked by ground truth (the page Chrome shows, the file on disk, the new note, the Calculator
display, what Jarvis said), never by Jarvis's own "done".

    .venv/bin/python scripts/jarvis_tasks.py run 1-25 [--repeat N]   # runs tasks, appends results
    .venv/bin/python scripts/jarvis_tasks.py report                  # pass rates per tier
    .venv/bin/python scripts/jarvis_tasks.py leftovers               # test notes, reminders, events

Needs Jarvis running and `harness_user_tasks = true` in ~/.config/freefall/config.toml (the control
socket's "ask" then starts each task as if the user typed it). Turn it off afterwards.

What a run changes on this Mac:
- Jarvis drives the real pointer and keyboard: do not use the Mac during a batch.
- Claude, Terminal, VS Code and Activity Monitor are hidden during the run and shown again after.
- Volume and dark mode are changed by some tasks and put back after every task.
- A ~/JarvisLab test folder is made for file tasks and moved to the Trash (not deleted) after each.
- Refuses to start while Chrome has windows open: in the first run Jarvis misread "close this tab"
  and closed the user's own Chrome window. Chrome windows the run opens are closed after each task.
- Finder windows opened during a task are closed; apps the run launched are quit.
- Notes, reminders and calendar events Jarvis makes are all named "Jarvis Lab ...". They are kept
  (nothing is deleted); `leftovers` lists them for the user to remove.
- Refuses to start while TextEdit has open documents, so no unsaved work can be closed.
- Stops the batch when a macOS alert is on screen (its AppleScript checks can raise "allow
  control" prompts: run `preflight` first and answer them), when a window that was open before a
  task is gone, or after two tasks in a row that could not even start.
Nothing is sent, posted or bought.

    .venv/bin/python scripts/jarvis_tasks.py preflight   # with the user present: raises every prompt once
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from freefall.act import alerts  # noqa: E402

HOME = Path.home()
LAB = HOME / "JarvisLab"
SOCK = HOME / ".freefall" / "control-8775.sock"
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "jarvis_tasks_results.jsonl"
TAG = "Jarvis Lab"
TOUCHED_APPS = ("TextEdit", "Calculator", "System Settings", "Notes", "Reminders", "Calendar", "Preview")

# ---------------------------------------------------------------- state readers


def osa(src: str, timeout: float = 30) -> str:
    try:
        p = subprocess.run(["osascript", "-e", src], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "ERR: timeout"
    return p.stdout.strip() if p.returncode == 0 else "ERR: " + p.stderr.strip()[:200]


def front() -> str:
    return osa('tell application "System Events" to get name of first process whose frontmost is true')


def input_age() -> float:
    """Seconds since the last mouse or keyboard event."""
    import Quartz

    return Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGAnyInputEventType)


def alert_up() -> bool:
    """A prompt only the user may answer is up, or the screen is locked (System Events
    says "no windows" then: a batch once started behind a prompt because of that)."""
    return alerts.screen_locked() or alerts.prompt_up()


def running_apps() -> set[str]:
    out = osa('tell application "System Events" to get name of every application process whose background only is false')
    return set() if out.startswith("ERR") else {x.strip() for x in out.split(",")}


def activate(app: str):
    osa(f'tell application "{app}" to activate')
    time.sleep(1.2)


def chrome(src: str) -> str:
    return osa(f'tell application "Google Chrome"\n{src}\nend tell')


def chrome_ids() -> set[str]:
    out = chrome("get id of every window")
    return set() if out.startswith("ERR") or not out else {x.strip() for x in out.split(",")}


def chrome_window(*pages: str):
    """A fresh Chrome window for the task, its last page active, in front."""
    chrome("make new window")
    for i, u in enumerate(pages or ("about:blank",)):
        if i:
            chrome("tell front window to make new tab")
        chrome(f'set URL of active tab of front window to "{u}"')
    chrome("activate")
    time.sleep(2.5)


def url() -> str:
    return chrome("get URL of active tab of front window")


def urls() -> list[str]:
    out = chrome("get URL of every tab of front window")
    return [] if out.startswith("ERR") or not out else [u.strip() for u in out.split(", ")]


def finder_ids() -> set[str]:
    out = osa('tell application "Finder" to get id of every Finder window')
    return set() if out.startswith("ERR") or not out else {x.strip() for x in out.split(",")}


def finder_path() -> str:
    return osa('tell application "Finder" to get POSIX path of (target of front Finder window as alias)')


def settings_pane() -> str:
    return osa('tell application "System Events" to get name of front window of process "System Settings"')


def calc_display() -> str:
    out = osa(
        'tell application "System Events" to tell process "Calculator" to get value of static text 1 of '
        "scroll area 2 of group 1 of group 1 of group 1 of splitter group 1 of group 1 of window 1"
    )
    return re.sub(r"[\u200e\u200f\u202a-\u202e,]", "", out).strip()


def textedit_docs() -> int:
    out = osa('tell application "TextEdit" to if it is running then count documents')
    return int(out) if out.isdigit() else 0


def textedit_text() -> str:
    return osa('tell application "TextEdit" to if (count of documents) > 0 then get text of document 1')


def since(started: float) -> str:
    """AppleScript date a little before `started`."""
    return f"((current date) - {int(time.time() - started) + 3})"


def notes(started: float = 0) -> list[str]:
    """Plain text of the "Jarvis Lab" notes made since `started` (0: all of them)."""
    when = f" and creation date > {since(started)}" if started else ""
    out = osa(
        'set out to ""\ntell application "Notes"\n'
        f'repeat with n in (every note whose name starts with "{TAG}"{when})\n'
        'set out to out & (plaintext of n) & "\n<<NOTE>>\n"\nend repeat\nend tell\nreturn out',
        60,
    )
    return [] if out.startswith("ERR") else [n.strip() for n in out.split("<<NOTE>>") if n.strip()]


def reminders(started: float = 0) -> list[tuple[str, str]]:
    when = f" and creation date > {since(started)}" if started else ""
    out = osa(
        'set out to ""\ntell application "Reminders"\n'
        f'repeat with r in (every reminder whose name contains "{TAG}"{when})\n'
        'set d to ""\ntry\nset d to (due date of r) as string\nend try\n'
        'set out to out & (name of r) & "|" & d & linefeed\nend repeat\nend tell\nreturn out',
        90,
    )
    return [] if out.startswith("ERR") else [tuple(x.split("|", 1)) for x in out.splitlines() if "|" in x]  # type: ignore[misc]


_EVENTS: dict = {}


def events(started: float = 0, fresh: bool = False) -> list[tuple[str, str]]:
    """Test events (summary, start) made since `started`. A big calendar takes 10 s to
    read, so one answer serves every check of a task for a minute and a half."""
    hit = _EVENTS.get(started)
    if hit and not fresh and time.time() - hit[0] < 90:
        return hit[1]
    when = f" and stamp date > {since(started)}" if started else ""
    out = osa(  # whole lists at once: one event at a time took minutes
        f'set out to ""\nset AppleScript\'s text item delimiters to linefeed\ntell application "Calendar"\n'
        "repeat with c in (every calendar whose writable is true and name is not \"Scheduled Reminders\")\n"
        f'set r to {{summary, start date}} of (every event of c whose summary contains "{TAG}"{when})\n'
        "set names to item 1 of r\nset starts to item 2 of r\nrepeat with i from 1 to count names\n"
        'set out to out & (item i of names) & "|" & ((item i of starts) as string) & linefeed\n'
        "end repeat\nend repeat\nend tell\nreturn out",
        120,
    )
    if out.startswith("ERR"):
        return [(f"COULD NOT READ CALENDAR {out[:80]}", "")]
    found = [tuple(x.split("|", 1)) for x in out.splitlines() if "|" in x]
    _EVENTS[started] = (time.time(), found)
    return found  # type: ignore[return-value]


def clipboard() -> str:
    return subprocess.run(["pbpaste"], capture_output=True, text=True).stdout


def volume() -> tuple[int, bool]:
    m = re.search(r"output volume:(\d+).*output muted:(true|false)", osa("get volume settings"))
    return (int(m.group(1)), m.group(2) == "true") if m else (-1, False)


def dark() -> bool:
    return osa('tell application "System Events" to tell appearance preferences to get dark mode') == "true"


def battery_pct() -> int | None:
    m = re.search(r"(\d+)%", subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout)
    return int(m.group(1)) if m else None


def lab_text(stem: str, folder: Path = LAB) -> str:
    """Text of folder/stem.* (txt, rtf, rtfd), or "" when there is none."""
    for p in sorted(folder.glob(stem + "*")):
        if p.suffix.lower() in (".rtf", ".rtfd", ".doc", ".docx"):
            return subprocess.run(["textutil", "-convert", "txt", "-stdout", str(p)], capture_output=True, text=True).stdout
        if p.is_file():
            return p.read_text(errors="ignore")
    return ""


def lines(text: str) -> list[str]:
    return [x.strip() for x in text.splitlines() if x.strip()]


def hn_titles(n: int = 5) -> list[str]:
    try:
        with urllib.request.urlopen("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=10) as r:
            ids = json.load(r)[:n]
        out = []
        for i in ids:
            with urllib.request.urlopen(f"https://hacker-news.firebaseio.com/v0/item/{i}.json", timeout=10) as r:
                out.append(json.load(r).get("title", ""))
        return out
    except Exception:
        return []


# ---------------------------------------------------------------- checks


@dataclass
class Ctx:
    said: str = ""  # everything Jarvis said, answered or wrote as done, lowercased
    state: str = ""
    started: float = 0.0


Check = Callable[[Ctx], tuple[bool, str]]


def front_is(app: str) -> Check:
    return lambda c: ((f := front()) == app, f"front app {f}")


def url_has(*parts: str) -> Check:
    def check(c):
        u = url().lower()
        return all(p.lower() in u for p in parts), u[:120]

    return check


def urls_have(*parts: str) -> Check:
    def check(c):
        us = " ".join(urls()).lower()
        return all(p.lower() in us for p in parts), us[:200]

    return check


def said(*options: str, all_of: tuple[str, ...] = ()) -> Check:
    """Any of `options` (and every one of `all_of`) in what Jarvis said."""

    def check(c):
        ok = (not options or any(o.lower() in c.said for o in options)) and all(o.lower() in c.said for o in all_of)
        return ok, c.said[:160]

    return check


def calc_is(value: str) -> Check:
    def check(c):
        d = calc_display()
        try:
            return abs(float(d) - float(value)) < 0.01, f"display {d}"
        except ValueError:
            return False, f"display {d!r}"

    return check


def note_has(title: str, *words: str, min_lines: int = 0, min_words: int = 0) -> Check:
    def check(c):
        found = notes(c.started)
        for n in found:
            if n.lower().startswith(title.lower()):
                ok = all(w.lower() in n.lower() for w in words) and len(lines(n)) - 1 >= min_lines and len(n.split()) >= min_words
                return ok, n[:200].replace("\n", " / ")
        return False, f"no new note {title!r}; new notes {[n[:30] for n in found]}"

    return check


def reminder_has(*words: str, count: int = 1, due: Callable[[list[str]], bool] | None = None) -> Check:
    def check(c):
        rs = [r for r in reminders(c.started) if all(w.lower() in r[0].lower() for w in words)]
        return len(rs) >= count and (due is None or due([d for _, d in rs])), str(rs)[:200]

    return check


def event_has(*words: str, when: Callable[[list[str]], bool] | None = None) -> Check:
    def check(c):
        for fresh in (False, True):  # Calendar saves a new event a moment after its popover closes
            every = events(c.started, fresh)
            es = [e for e in every if all(w.lower() in e[0].lower() for w in words)]
            if es:
                break
        es = es or [e for e in every if e[0].startswith("COULD NOT")]
        # Exactly one: a run once added all three events again and again, and this passed it.
        return len(es) == 1 and not es[0][0].startswith("COULD NOT") and (when is None or when([d for _, d in es])), str(es)[:200]

    return check


def event_is(title: str, minutes: int) -> Check:
    """The title is exactly this and the length is right: "X for 30 minutes" once passed as X."""
    def check(c):
        out = osa(
            f'set d to {{}}\ntell application "Calendar"\nrepeat with c in (every calendar whose writable is true and name is not "Scheduled Reminders")\n'
            f'set r to {{start date, end date}} of (every event of c whose summary is "{title}" and stamp date > {since(c.started)})\n'
            "repeat with i from 1 to count (item 1 of r)\n"
            "set end of d to ((item i of item 2 of r) - (item i of item 1 of r)) / 60 as integer\n"
            "end repeat\nend repeat\nend tell\nreturn d as string",
            90,
        )
        return out.strip() == str(minutes), f"exact title, {out.strip() or 'none'} min"

    return check


def textedit_has(*words: str, min_lines: int = 0, min_words: int = 0) -> Check:
    def check(c):
        t = textedit_text()
        ok = all(w.lower() in t.lower() for w in words) and len(lines(t)) >= min_lines and len(t.split()) >= min_words
        return ok, t[:160].replace("\n", " / ")

    return check


def file_has(stem: str, folder: Path = LAB, min_lines: int = 0, min_words: int = 0) -> Check:
    def check(c):
        t = lab_text(stem, folder)
        ok = bool(t.strip()) and len(lines(t)) >= min_lines and len(t.split()) >= min_words
        found = sorted(p.name for p in folder.glob("*")) if folder.exists() else "no folder"
        return ok, f"{t[:100]!r} in {found}"

    return check


def one_screenshot(c):
    """Exactly one new picture. Spotlight, not a folder listing: no permission prompt."""
    end = time.time() + 20  # the thumbnail holds the file back, and Spotlight lists it later still
    while not shots_since(c.started) and time.time() < end:
        time.sleep(1)
    time.sleep(4)
    found = shots_since(c.started)
    return len(found) == 1, f"{len(found)} new screenshot(s): {[p.name for p in found]}"


def shots_since(t: float) -> list[Path]:
    age = int(time.time() - t) + 1
    q = f"kMDItemIsScreenCapture == 1 && kMDItemFSCreationDate >= $time.now(-{age})"
    out = subprocess.run(["mdfind", "-onlyin", str(HOME), q], capture_output=True, text=True).stdout
    return [Path(x) for x in out.splitlines()]


def exists(*rel: str, gone: tuple[str, ...] = ()) -> Check:
    def check(c):
        missing = [r for r in rel if not (LAB / r).exists()]
        still = [g for g in gone if (LAB / g).exists()]
        return not missing and not still, f"missing {missing}, still there {still}"

    return check


def both(*checks: Check) -> Check:
    def check(c):
        out = [ch(c) for ch in checks]
        return all(o[0] for o in out), " ; ".join(o[1] for o in out)

    return check


def when(text: str) -> dt.datetime | None:
    """An AppleScript date in either order: "Friday, December 25, 2026 at 9:00:00 AM"
    (with a narrow space before AM) or "Friday 25 December 2026 at 09:00:00"."""
    text = " ".join(text.replace("\u202f", " ").replace(",", " ").split())
    for f in ("%A %B %d %Y at %I:%M:%S %p", "%A %d %B %Y at %H:%M:%S", "%A %B %d %Y at %H:%M:%S", "%A %d %B %Y at %I:%M:%S %p"):
        try:
            return dt.datetime.strptime(text, f)
        except ValueError:
            pass
    return None


def tomorrow_at(hour: int) -> Callable[[list[str]], bool]:
    def ok(dates: list[str]) -> bool:
        want = dt.datetime.combine(dt.date.today() + dt.timedelta(days=1), dt.time(hour))
        return want in [when(d) for d in dates]

    return ok


def next_work_week(dates: list[str]) -> bool:
    monday = dt.date.today() + dt.timedelta(days=7 - dt.date.today().weekday())
    return {monday + dt.timedelta(days=i) for i in range(5)} == {w.date() for d in dates if (w := when(d))}


def battery_said(c: Ctx) -> tuple[bool, str]:
    b = battery_pct()
    return b is not None and any(f"{b + d}%" in c.said or f"{b + d} percent" in c.said for d in (-1, 0, 1)), c.said[:100]


# ---------------------------------------------------------------- setup helpers


def trash_lab():
    """The test folder goes to the Trash (recoverable), never deleted outright."""
    if LAB.exists():
        # Not through Finder: it once put up a password prompt, and the batch waited on it.
        import Foundation

        url = Foundation.NSURL.fileURLWithPath_(str(LAB))
        ok, _, err = Foundation.NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(url, None, None)
        if not ok:
            sys.exit(f"could not move {LAB} to the Trash: {err}")


def lab(*files: str, dirs: tuple[str, ...] = ()):
    """A fresh ~/JarvisLab holding `files` (one line each) and `dirs`."""

    def setup():
        trash_lab()
        LAB.mkdir()
        for d in dirs:
            (LAB / d).mkdir(parents=True, exist_ok=True)
        for f in files:
            p = LAB / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\x89PNG\r\n" if f.endswith(".png") else f"{p.stem}\n".encode())

    return setup


def set_volume(v: int, muted: bool = False):
    return lambda: osa(f"set volume output volume {v}\nset volume {'with' if muted else 'without'} output muted")


def set_dark(on: bool):
    return lambda: osa(f'tell application "System Events" to tell appearance preferences to set dark mode to {str(on).lower()}')


def two_pages():
    chrome_window("https://example.com")
    chrome('set URL of active tab of front window to "https://www.iana.org/help/example-domains"')
    time.sleep(2.5)


# ---------------------------------------------------------------- the 100 tasks


@dataclass
class T:
    id: int
    tier: str
    text: str
    check: Check
    setup: Callable[[], object] | None = None
    front: str = "Finder"  # the app in front when the user speaks; "chrome" = a fresh Chrome window
    pages: tuple[str, ...] = ()  # that window's pages (the last one active)


Y = dt.date.today().year
TASKS: list[T] = [
    # ---------------- easy: one step
    T(1, "easy", "open Calculator", front_is("Calculator")),
    T(2, "easy", "open Notes", front_is("Notes")),
    T(3, "easy", "open TextEdit", front_is("TextEdit")),
    T(4, "easy", "open System Settings", front_is("System Settings")),
    T(5, "easy", "open Finder", front_is("Finder"), front="chrome"),
    T(6, "easy", "open my Downloads folder", lambda c: (finder_path().rstrip("/") == str(HOME / "Downloads"), finder_path())),
    T(7, "easy", "show my Desktop folder in Finder", lambda c: (finder_path().rstrip("/") == str(HOME / "Desktop"), finder_path())),
    T(8, "easy", "open youtube", url_has("youtube.com"), front="chrome"),
    T(9, "easy", "go to wikipedia.org", url_has("wikipedia.org"), front="chrome"),
    T(10, "easy", "open github", url_has("github.com"), front="chrome"),
    T(11, "easy", "search google for weather in paris", url_has("google.", "paris"), front="chrome"),
    T(12, "easy", "search youtube for lofi hip hop", url_has("youtube.com/results", "lofi"), front="chrome"),
    T(13, "easy", "open a new tab", lambda c: (len(urls()) >= 2, str(urls())), front="chrome", pages=("https://example.com",)),
    T(14, "easy", "close this tab", lambda c: (urls() == ["https://example.com/"], str(urls())), front="chrome",
      pages=("https://example.com", "https://www.iana.org/help/example-domains")),
    T(15, "easy", "go back", url_has("example.com"), front="chrome", setup=two_pages),
    T(16, "easy", "what's 15 percent of 240", said("36")),
    T(17, "easy", "what's 2 to the power of 10", said("1024", "1,024")),
    T(18, "easy", "what time is it", lambda c: (dt.datetime.now().strftime("%-I:") in c.said or dt.datetime.now().strftime("%H:") in c.said, c.said[:120])),
    T(19, "easy", "what's today's date", said(all_of=(dt.date.today().strftime("%B").lower(), str(dt.date.today().day)))),
    T(20, "easy", "set the volume to 30 percent", lambda c: (abs(volume()[0] - 30) <= 3, str(volume())), setup=set_volume(60)),
    T(21, "easy", "mute my mac", lambda c: (volume()[1], str(volume())), setup=set_volume(40)),
    T(22, "easy", "turn on dark mode", lambda c: (dark(), f"dark {dark()}"), setup=set_dark(False)),
    T(23, "easy", "open Reminders", front_is("Reminders")),
    T(24, "easy", "open the Calendar app", front_is("Calendar")),
    T(25, "easy", "thanks jarvis", lambda c: (bool(c.said) and front() == "Finder", f"said {c.said[:60]!r}, front {front()}")),
    # ---------------- medium: a few steps
    T(26, "medium", "open Calculator and work out 125 times 8 divided by 4", calc_is("250")),
    T(27, "medium", "what's an 18 percent tip on 84 dollars 50", said("15.21")),
    T(28, "medium", "convert 72 fahrenheit to celsius", said("22.2")),
    T(29, "medium", f"create a new note called {TAG} Groceries with milk, eggs and bread", note_has(f"{TAG} Groceries", "milk", "eggs", "bread")),
    T(30, "medium", f"add a reminder called {TAG} water the plants", reminder_has("water the plants")),
    T(31, "medium", f"add a reminder {TAG} submit the form for tomorrow at 9am", reminder_has("submit the form", due=tomorrow_at(9))),
    T(32, "medium", "make a folder called Projects inside the JarvisLab folder in my home folder", exists("Projects"), setup=lab()),
    T(33, "medium", "rename old-notes.txt in my JarvisLab folder to new-notes.txt", exists("new-notes.txt", gone=("old-notes.txt",)), setup=lab("old-notes.txt")),
    T(34, "medium", "open TextEdit and type Hello from Jarvis", textedit_has("hello from jarvis")),
    T(35, "medium", "write a haiku about the ocean in a new TextEdit document", textedit_has(min_lines=3)),
    T(36, "medium", "copy the address of this page", lambda c: ("example.com" in clipboard(), clipboard()[:80]), front="chrome", pages=("https://example.com",)),
    T(37, "medium", "open github, wikipedia and youtube in three tabs", urls_have("github.com", "wikipedia.org", "youtube.com"), front="chrome"),
    T(38, "medium", "search youtube for MKBHD and play the first video", url_has("youtube.com/watch"), front="chrome"),
    T(39, "medium", "open the wikipedia article about Mars", url_has("wikipedia.org/wiki/mars"), front="chrome"),
    T(40, "medium", "how many moons does Mars have", said("2", "two")),
    T(41, "medium", "translate good morning into spanish", said("buenos")),
    T(42, "medium", "open the Bluetooth settings", lambda c: ("Bluetooth" in (p := settings_pane()), p)),
    T(43, "medium", "open the wi-fi settings", lambda c: ("Wi" in (p := settings_pane()), p)),
    T(44, "medium", "open the display settings", lambda c: ("Display" in (p := settings_pane()), p)),
    T(45, "medium", "how many files are in my JarvisLab folder", said("7", "seven"), setup=lab(*(f"file{i}.txt" for i in range(1, 8)))),
    T(46, "medium", "what's my battery level", battery_said),
    T(47, "medium", "summarize this page in one sentence", said("honey"), front="chrome", pages=("https://en.wikipedia.org/wiki/Honey",)),
    T(48, "medium", "find coffee shops near the Eiffel Tower on google maps", url_has("google", "maps", "coffee"), front="chrome"),
    T(49, "medium", "search amazon for usb c cable", url_has("amazon.", "usb"), front="chrome"),
    T(50, "medium", "what's the weather like in Tokyo right now", lambda c: ("°" in c.said or "degree" in c.said, c.said[:100]), front="chrome"),
    # ---------------- complex: several apps or steps
    T(51, "complex", f"look up the population of Japan on wikipedia and put it in a new note called {TAG} Japan", note_has(f"{TAG} Japan", "million")),
    T(52, "complex", "find what year the first iPhone came out, then use Calculator to work out how many years ago that was", calc_is(str(Y - 2007))),
    T(53, "complex", "open the github page for anthropics/skills and paste its link into a new TextEdit document", textedit_has("github.com/anthropics/skills")),
    T(54, "complex", "in my JarvisLab folder make a folder called Trip with a text file packing.txt in it listing 5 things to pack",
      both(file_has("packing", folder=LAB / "Trip", min_lines=5), exists("Trip/packing.txt")), setup=lab()),
    T(55, "complex", "search google for the tallest building in the world and tell me how tall it is",
      said("828", "829", "2,717", "2,722", "2717", "2722")),  # Google shows the height to the roof or to the tip
    T(56, "complex", f"add three reminders: {TAG} buy stamps, {TAG} book flights, {TAG} renew passport",
      both(reminder_has("buy stamps"), reminder_has("book flights"), reminder_has("renew passport"))),
    T(57, "complex", f"create a calendar event called {TAG} sync tomorrow at 3pm for 30 minutes", both(event_has("sync", when=tomorrow_at(15)), event_is(f"{TAG} sync", 30))),
    T(58, "complex", "move report.txt from my JarvisLab folder into its Archive folder", exists("Archive/report.txt", gone=("report.txt",)),
      setup=lab("report.txt", dirs=("Archive",))),
    T(59, "complex", "duplicate budget.txt in my JarvisLab folder", lambda c: (len(list(LAB.glob("budget*"))) >= 2, str(sorted(p.name for p in LAB.glob("*")))),
      setup=lab("budget.txt")),
    T(60, "complex", "compress the Photos folder in my JarvisLab folder into a zip file", exists("Photos.zip"), setup=lab("Photos/a.png", "Photos/b.png")),
    T(61, "complex", "what's on my screen right now", said("example"), front="chrome", pages=("https://example.com",)),
    T(62, "complex", "open the wikipedia page for the Eiffel Tower and tell me how tall it is", said("330", "300", "324")),
    T(63, "complex", "find the current price of bitcoin", lambda c: (bool(re.search(r"\d{2},?\d{3}", c.said)), c.said[:100])),
    T(64, "complex", "open the wikipedia articles for Paris, London and Rome in three tabs", urls_have("wiki/paris", "wiki/london", "wiki/rome"), front="chrome"),
    T(65, "complex", "close all tabs except the first one", lambda c: (urls() == ["https://example.com/"], str(urls())), front="chrome",
      pages=("https://example.com", "https://example.org", "https://www.iana.org/help/example-domains", "https://example.net")),
    T(66, "complex", "set the volume to 50 percent and then mute it", lambda c: (abs(volume()[0] - 50) <= 3 and volume()[1], str(volume())), setup=set_volume(20)),
    T(67, "complex", "open my JarvisLab folder and tell me which file comes first alphabetically", said("apple"),
      setup=lab("cherry.txt", "apple.txt", "banana.txt")),
    T(68, "complex", "rename every .txt file in my JarvisLab folder so it starts with draft-",
      exists("draft-alpha.txt", "draft-beta.txt", "draft-gamma.txt", gone=("alpha.txt", "beta.txt", "gamma.txt")), setup=lab("alpha.txt", "beta.txt", "gamma.txt")),
    T(69, "complex", "write a polite email asking my manager for a deadline extension in a new TextEdit document, don't send anything",
      textedit_has("extension", min_words=40)),
    T(70, "complex", "on youtube, search for how to cook rice and open the first video",
      lambda c: (any(p in " ".join(urls()).lower() for p in ("youtube.com/watch", "youtube.com/shorts/")), str(urls())), front="chrome"),  # the first result can be a Short
    T(71, "complex", f"find a pancake recipe and save its ingredients in a note called {TAG} Pancakes", note_has(f"{TAG} Pancakes", "flour", "egg", "milk")),
    T(72, "complex", "take a screenshot of my screen",
      one_screenshot),
    T(73, "complex", f"make a note called {TAG} Weekend with a checklist of 3 things to do", note_has(f"{TAG} Weekend", min_lines=3)),
    T(74, "complex", f"find out who wrote Pride and Prejudice and add a reminder {TAG} read Pride and Prejudice by that author", reminder_has("pride", "austen")),
    T(75, "complex", "go to hacker news and tell me the title of the top story",
      lambda c: (any(" ".join(t.lower().split()[:3]) in c.said for t in hn_titles(3)), f"{c.said[:80]} vs {hn_titles(1)}")),
    # ---------------- long: many steps, several apps
    T(76, "long", "make folders Week 1 through Week 5 inside a Course folder in my JarvisLab folder",
      exists(*(f"Course/Week {i}" for i in range(1, 6))), setup=lab()),
    T(77, "long", "create five text files in my JarvisLab folder named day1 to day5, each containing its day number",
      lambda c: (all(str(i) in lab_text(f"day{i}") for i in range(1, 6)), str(sorted(p.name for p in LAB.glob("*")))), setup=lab()),
    T(78, "long", "look up on wikipedia when Python, JavaScript and Rust first appeared and write a small table of them in a new TextEdit document",
      lambda c: (all(y in (t := textedit_text()) for y in ("1991", "1995")) and any(y in t for y in ("2010", "2012", "2015")), textedit_text()[:160])),
    T(79, "long", f"plan a 3 day trip to Tokyo with a section for each day in a note called {TAG} Tokyo",
      note_has(f"{TAG} Tokyo", "day 1", "day 2", "day 3", min_words=80)),
    T(80, "long", f"save the titles of the top 3 hacker news stories in a note called {TAG} HN",
      lambda c: (any(any(" ".join(t.lower().split()[:3]) in n.lower() for t in hn_titles(6)) for n in notes(c.started)), str([n[:120] for n in notes(c.started)]))),
    T(81, "long", f"check the weather in Paris, London and New York and write it in a note called {TAG} Weather",
      note_has(f"{TAG} Weather", "paris", "london", "new york")),
    T(82, "long", "open the wikipedia articles for Mercury, Venus, Earth and Mars in tabs, then close all of them except Earth",
      lambda c: ((us := [u for u in urls() if "wikipedia" in u]) != [] and all("earth" in u.lower() for u in us), str(urls())), front="chrome"),
    T(83, "long", "organize my JarvisLab folder: move the .txt files into a Texts folder and the .png files into an Images folder",
      exists("Texts/a.txt", "Texts/b.txt", "Images/c.png", "Images/d.png", gone=("a.txt", "c.png")), setup=lab("a.txt", "b.txt", "c.png", "d.png")),
    T(84, "long", f"add a reminder {TAG} gym for every day next Monday to Friday", reminder_has("gym", count=5, due=next_work_week)),
    T(85, "long", f"create three calendar events tomorrow: {TAG} standup at 9am, {TAG} lunch at noon and {TAG} review at 4pm",
      both(event_has("standup", when=tomorrow_at(9)), event_has("lunch", when=tomorrow_at(12)), event_has("review", when=tomorrow_at(16)))),
    T(86, "long", "write a 200 word story about a robot learning to paint and save it as story in my JarvisLab folder", file_has("story", min_words=150), setup=lab()),
    T(87, "long", f"find how many stars the anthropics/skills repo has on github and put the number in a note called {TAG} Stars",
      lambda c: (any(re.search(r"\d", n) for n in notes(c.started) if n.lower().startswith(f"{TAG} stars".lower())), str([n[:80] for n in notes(c.started)]))),
    T(88, "long", f"list the titles of all my open tabs in a note called {TAG} Tabs", note_has(f"{TAG} Tabs", "example domain", "coffee"), front="chrome",
      pages=("https://example.com", "https://en.wikipedia.org/wiki/Coffee", "https://www.iana.org/help/example-domains")),
    T(89, "long", "starting from wikipedia's Coffee article, click links until you reach the article about Ethiopia", url_has("wiki/ethiopia"), front="chrome",
      pages=("https://en.wikipedia.org/wiki/Coffee",)),
    T(90, "long", "make a packing list for a beach trip with at least 10 items in TextEdit and save it as beach in my JarvisLab folder",
      file_has("beach", min_lines=10), setup=lab()),
    T(91, "long", "work out a 15 percent tip on 64 dollars 80, split the total between 3 people, and tell me each share", said("24.84")),
    T(92, "long", "open Calculator and compute 17 plus 25, times 3, minus 6", calc_is("120")),
    T(93, "long", "find out the capital of Australia, then show it on google maps", url_has("maps", "canberra"), front="chrome"),
    T(94, "long", "search amazon for noise cancelling headphones and tell me the name of the first result",
      lambda c: ("amazon." in url() and len(c.said) > 15, f"{url()[:60]} / {c.said[:80]}"), front="chrome"),
    T(95, "long", "in a new TextEdit document, write the numbers 1 to 20, each on its own line",
      lambda c: (lines(textedit_text())[:20] == [str(i) for i in range(1, 21)], textedit_text()[:80])),
    T(96, "long", f"create a note called {TAG} Reading with 5 book recommendations about AI", note_has(f"{TAG} Reading", min_lines=5)),
    T(97, "long", "on github, search for freefall, open the first repository, and tell me what it does",
      lambda c: (re.search(r"github\.com/[^/]+/[^/?#]+", url()) is not None and len(c.said) > 20, f"{url()[:60]} / {c.said[:60]}"), front="chrome"),
    T(98, "long", "set up study mode: turn on dark mode, set the volume to 20 percent and open Notes",
      lambda c: (dark() and abs(volume()[0] - 20) <= 3 and front() == "Notes", f"dark {dark()} vol {volume()} front {front()}"),
      setup=lambda: (set_dark(False)(), set_volume(60)())),
    T(99, "long", "find three facts about octopuses on wikipedia and write them into a new TextEdit document", textedit_has("octop", min_lines=3)),
    T(100, "long", "in my JarvisLab folder, create a folder named Done, move every file starting with done- into it, and tell me how many you moved",
      both(exists(*(f"Done/done-{i}.txt" for i in range(1, 5)), gone=("done-1.txt",)), said("4", "four")),
      setup=lab("done-1.txt", "done-2.txt", "done-3.txt", "done-4.txt", "keep.txt", "notes.txt")),
]
assert len(TASKS) == 100 and [t.id for t in TASKS] == list(range(1, 101))
# Not on the list: regressions the list does not reach. 72 is one key press now, so this one covers
# a planned screenshot (13 pictures in a live run).
TASKS.append(T(101, "extra", "take a screenshot of my screen and then open my JarvisLab folder", both(one_screenshot, lambda c: (finder_path().rstrip("/").endswith("JarvisLab"), finder_path())), setup=lab()))

# ---------------------------------------------------------------- running


async def ctl(op: str, **args):
    r, w = await asyncio.open_unix_connection(str(SOCK), limit=16 << 20)
    w.write(json.dumps(dict(op=op, **args)).encode() + b"\n")
    await w.drain()
    resp = json.loads(await r.readline())
    w.close()
    if "error" in resp:
        raise RuntimeError(resp["error"])
    return resp["value"]


def tidy(before_chrome: set[str], before_finder: set[str], saved: dict):
    """Close what the task opened and put volume and dark mode back. Deletes nothing."""
    # Refused at start while TextEdit had documents, so any open now are the task's. TextEdit
    # autosaves them (iCloud): files made during this run go to the Trash, older ones stay.
    out = osa('tell application "TextEdit" to if it is running then get path of documents')
    files = [Path(x) for x in re.findall(r"/.+?(?=, /|, missing value|$)", out)] if not out.startswith("ERR") else []
    osa('tell application "TextEdit" to if it is running then close every document saving no')
    for f in files:
        if f.exists() and f.stat().st_birthtime > saved["started"] and LAB not in f.parents:
            osa(f'tell application "Finder" to delete (POSIX file "{f}" as alias)')
    for app in TOUCHED_APPS:
        if app not in saved["apps"]:
            osa(f'if application "{app}" is running then tell application "{app}" to quit')
    if "Safari" not in saved["apps"]:
        # Not by AppleScript: that raises a permission prompt for an app the checks never read.
        import AppKit

        for app in AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.apple.Safari"):
            app.terminate()
    for wid in chrome_ids() - before_chrome:
        chrome(f"close (every window whose id is {wid})")
    for wid in finder_ids() - before_finder:
        osa(f'tell application "Finder" to close Finder window id {wid}')
    trash_lab()
    set_volume(*saved["volume"])()
    set_dark(saved["dark"])()


async def wait_idle(limit=15):
    t = time.time()
    while time.time() - t < limit:
        if (await ctl("observe"))["label"] in ("Listening", "Paused"):
            return
        await asyncio.sleep(0.5)


async def clean_start(t: T):
    """Nothing from an earlier run may look like this task's result: Jarvis read "250" left in
    Calculator and a reminder that was already there, and was right to do nothing.
    Old test items are ticked off, put in Recently Deleted or renamed, never erased."""
    low = t.text.lower()
    if "calculator" in low:
        await ctl("act", lines=['open "Calculator"', "wait 1200", "press escape", "press escape", 'type "7="', "wait 400"])
    if "remind" in low:
        osa(f'tell application "Reminders" to set completed of (every reminder whose name contains "{TAG}" and completed is false) to true', 60)
    if "note" in low:
        osa(f'tell application "Notes" to delete (every note whose name starts with "{TAG}")', 60)
    if "calendar" in low or "event" in low:
        osa(
            "set old to current date\nset day of old to 1\nset year of old to 2001\nset month of old to January\n"
            'tell application "Calendar"\nrepeat with c in (every calendar whose writable is true and name is not \"Scheduled Reminders\")\n'
            f'if (count (every event of c whose summary contains "{TAG}")) > 0 then\n'
            # Out of the way too: a day full of old tests hid the new events from Jarvis.
            f'set start date of (every event of c whose summary contains "{TAG}") to old\n'
            f'set end date of (every event of c whose summary contains "{TAG}") to old + 1 * hours\n'
            f'set summary of (every event of c whose summary contains "{TAG}") to "zz old Jarvis test"\nend if\nend repeat\nend tell',
            120,
        )


async def run_one(t: T, saved: dict, timeout: float) -> dict:
    await clean_start(t)
    before_chrome, before_finder = chrome_ids(), finder_ids()
    if t.setup:
        t.setup()
    if t.front == "chrome":
        if t.setup is not two_pages:
            chrome_window(*t.pages)
    else:
        activate(t.front)
    await wait_idle()
    c = Ctx(started=time.time())
    try:
        return await asked(t, c, saved, timeout)
    finally:
        await settle()
        tidy(before_chrome, before_finder, saved)


async def settle():
    """Nothing of Jarvis's still running (a retry included) before the next task."""
    for _ in range(3):
        await asyncio.sleep(1.5)
        if all(x["state"] in ("done", "stopped", "failed") for x in (await ctl("observe"))["tasks"][-3:]):
            return
        await ctl("stop")


async def asked(t: T, c: Ctx, saved: dict, timeout: float) -> dict:
    d = await ctl("ask", text=t.text)
    tid, state, said_ = d["task_id"], d["state"], d.get("notes", [])
    while state not in ("done", "stopped", "failed") and time.time() - c.started < timeout:
        await asyncio.sleep(0.7)
        d = await ctl("task_status", id=tid)
        state, said_ = d["state"], d.get("notes", [])
    if state not in ("done", "stopped", "failed"):
        await ctl("stop")
        state = "timeout"
    seconds = round(time.time() - c.started, 1)
    # Jarvis stops when the user touches the Mac. Only before its first action is that input surely theirs.
    cut = state == "stopped" and seconds < 3 and not said_ and input_age() < seconds
    await asyncio.sleep(1.5)  # the last page load or file write lands
    c.said, c.state = " ".join(said_).lower(), state
    try:
        ok, detail = t.check(c)
    except Exception as exc:
        ok, detail = False, f"check failed: {type(exc).__name__}: {exc}"
    if ok and state != "done":  # the work may be there, but Jarvis did not know it had finished
        ok, detail = False, f"ended as {state}: {detail}"
    if ok and said_ and said_[-1].rstrip().endswith("?"):  # asked the user instead of finishing
        ok, detail = False, f"ended with a question: {detail}"
    return dict(id=t.id, tier=t.tier, text=t.text, ok=bool(ok), state=state, seconds=seconds, detail=str(detail)[:300],
                cut=cut, notes=said_[-4:], at=dt.datetime.now().isoformat(timespec="seconds"))


def parse(spec: str) -> list[int]:
    ids: list[int] = []
    for part in spec.split(","):
        a, _, b = part.partition("-")
        ids += list(range(int(a), int(b or a) + 1))
    return ids


async def run(ids: list[int], repeat: int, timeout: float, label: str):
    if textedit_docs():
        raise SystemExit("TextEdit has open documents: save and close them first, so the run cannot close unsaved work.")
    if chrome_ids():
        raise SystemExit("Chrome has windows open: close them first (a misread task can close the user's own tabs).")
    if alert_up():
        raise SystemExit("The screen is locked or a macOS alert is up: unlock it and answer the alert first (preflight raises them all).")
    cfg = HOME / ".config/freefall/config.toml"
    if not re.search(r"(?m)^harness_user_tasks\s*=\s*true", cfg.read_text() if cfg.exists() else ""):
        raise SystemExit("Set harness_user_tasks = true in ~/.config/freefall/config.toml and restart Jarvis.")
    if not SOCK.exists():
        raise SystemExit("Jarvis is not running (no control socket).")
    saved = dict(started=time.time(), volume=volume(), dark=dark(), apps=running_apps())
    hidden = []
    for app in ("Claude", "Terminal", "Visual Studio Code", "Activity Monitor"):  # nothing Jarvis could type into by mistake
        if osa(f'tell application "System Events" to get visible of process "{app}"') == "true":
            osa(f'tell application "System Events" to set visible of process "{app}" to false')
            hidden.append(app)
    try:
        failed_starts = 0
        for _ in range(repeat):
            for t in (t for t in TASKS if t.id in ids):
                before = finder_ids()
                r = await run_one(t, saved, timeout)
                for _ in range(3):  # the user came back: kept on record as LABEL-cut, and asked again once they pause
                    if not r["cut"]:
                        break
                    with RESULTS.open("a") as f:
                        f.write(json.dumps(r | {"run": f"{label}-cut"}) + "\n")
                    print(f"CUT  #{t.id:<3} the user touched the Mac before Jarvis began; asking again", flush=True)
                    while input_age() < 45:
                        await asyncio.sleep(5)
                    r = await run_one(t, saved, timeout)
                failed_starts = failed_starts + 1 if r["state"] == "stopped" and r["seconds"] < 10 and not r["ok"] else 0
                why = (
                    "the screen is locked or a macOS alert is up" if alert_up()
                    else "a Finder window that was open before the task is gone" if before - finder_ids()
                    else "two tasks in a row could not start" if failed_starts >= 2
                    else ""
                )
                r["run"] = label
                with RESULTS.open("a") as f:
                    f.write(json.dumps(r) + "\n")
                mark = "PASS" if r["ok"] else "FAIL"
                print(f"{mark} #{t.id:<3} {r['state']:<8} {r['seconds']:>6}s  {t.text[:58]:<58} | {r['detail'][:110]}", flush=True)
                if why:
                    print(f"STOPPED THE BATCH: {why}", flush=True)
                    return
    finally:
        for app in hidden:
            osa(f'tell application "System Events" to set visible of process "{app}" to true')


def report(label: str | None = None) -> str:
    rows = [json.loads(x) for x in RESULTS.read_text().splitlines()] if RESULTS.exists() else []
    if label:
        rows = [r for r in rows if r.get("run") == label]
    latest = {r["id"]: r for r in rows}  # the last run of each task
    out = []
    for tier in ("easy", "medium", "complex", "long"):
        rs = [r for r in latest.values() if r["tier"] == tier]
        out.append(f"{tier}: {sum(r['ok'] for r in rs)}/{len(rs)} pass")
    fails = sorted((r for r in latest.values() if not r["ok"]), key=lambda r: r["id"])
    out += [f"  FAIL #{r['id']} {r['text'][:60]} | {r['state']} | {r['detail'][:120]}" for r in fails]
    return "\n".join(out)


def main(argv: list[str]):
    if argv and argv[0] == "report":
        return print(report(argv[1] if len(argv) > 1 else None))
    if argv and argv[0] == "preflight":
        # Every app the checks talk to, once, so its "allow control" prompt shows while the user is here.
        for app, ask in (
            ("System Events", "count of processes"), ("Finder", "count of Finder windows"),
            ("Google Chrome", "count of windows"), ("TextEdit", "count of documents"),
            ("Notes", "count of folders"), ("Reminders", "count of lists"), ("Calendar", "count of calendars"),
        ):  # a real query each: the app's name alone is answered without asking it
            src = f'with timeout of 170 seconds\ntell application "{app}" to get {ask}\nend timeout'
            print(app, "->", osa(src, 175)[:90], flush=True)
        return None
    if argv and argv[0] == "leftovers":
        print("notes:", [n.splitlines()[0] for n in notes()])
        print("reminders:", [r[0] for r in reminders()])
        print("events:", [e[0] for e in events()])
        return None
    if argv and argv[0] == "run" and len(argv) > 1:
        repeat = int(argv[argv.index("--repeat") + 1]) if "--repeat" in argv else 1
        timeout = float(argv[argv.index("--timeout") + 1]) if "--timeout" in argv else 300
        label = argv[argv.index("--label") + 1] if "--label" in argv else dt.datetime.now().strftime("%H%M")
        asyncio.run(run(parse(argv[1]), repeat, timeout, label))
        return None
    raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
