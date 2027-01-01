"""`system` lines: sound and appearance on this Mac, and the battery level for
the planner's context. Set with AppleScript, no input events: the brain runs
on the same Mac as the app (it listens on 127.0.0.1 only).

Sliding the volume or finding Appearance in System Settings took the planner
many turns and often failed; these are one line each."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import re
import subprocess
import sys
import time
from pathlib import Path

USAGE = (
    "system needs one of: volume N (0-100), mute, unmute, dark on, dark off, "
    'remind "TITLE" [at YYYY-MM-DD HH:MM], folder "~/PATH", write "~/PATH/NAME.txt" "TEXT", '
    'move "~/PATH/NAME" "~/FOLDER", zip "~/PATH/NAME"'
)
_MOVE = re.compile(r'^move\s+"([^"\n]{1,300})"\s+(?:to\s+)?"([^"\n]{1,300})"$', re.I)
_ZIP = re.compile(r'^zip\s+"([^"\n]{1,300})"$', re.I)
ZIP_S = 120.0
_FILE = re.compile(r'^(?:folder\s+"([^"\n]{1,300})"|write\s+"([^"\n]{1,300})"\s+"((?:[^"\\\n]|\\.){1,8000})")$', re.I)
TEXT_FILES = {".txt", ".md", ".csv"}
_REMIND = re.compile(r'^remind\s+"([^"\n]{1,200})"(?:\s+(?:at|on)\s+(\d{4}-\d\d-\d\d)(?:[ T](\d{1,2}:\d\d))?)?$', re.I)
# The title is an argument of the script, never part of its text. The date is set
# field by field: AppleScript reads date strings by the Mac's region.
_REMIND_SCRIPT = """on run argv
set d to missing value
if (count argv) > 1 then
set d to current date
set day of d to 1
set year of d to (item 2 of argv) as integer
set month of d to (item 3 of argv) as integer
set day of d to (item 4 of argv) as integer
set time of d to (item 5 of argv) as integer
end if
tell application "Reminders"
if d is missing value then
set r to make new reminder at end of default list with properties {name:item 1 of argv}
else
set r to make new reminder at end of default list with properties {name:item 1 of argv, due date:d, remind me date:d}
end if
return name of r
end tell
end run"""


def parse_remind(rest: str) -> dict | None:
    """`remind "Call mum" at 2026-12-25 09:00`; a day without a time means 9:00."""
    m = _REMIND.match(rest.strip().replace("“", '"').replace("”", '"'))
    if not m or not m.group(1).strip():
        return None
    due = None
    if m.group(2):
        try:
            due = dt.datetime.strptime(f"{m.group(2)} {m.group(3) or '9:00'}", "%Y-%m-%d %H:%M")
        except ValueError:
            return None
    return {"action": "remind", "title": m.group(1).strip(), "due": due}


def parse_file(rest: str) -> dict | None:
    """`folder "~/PATH"`, `move "~/PATH/NAME" "~/FOLDER"`, `zip "~/PATH/NAME"` or `write "~/PATH/NAME.txt" "TEXT"`
    (\\n is a new line in TEXT)."""
    if m := _MOVE.match(rest.strip()):
        return {"action": "move", "path": m.group(1), "to": m.group(2)}
    if m := _ZIP.match(rest.strip()):
        return {"action": "zip", "path": m.group(1)}
    m = _FILE.match(rest.strip())
    if not m:
        return None
    if m.group(1):
        return {"action": "folder", "path": m.group(1)}
    text = re.sub(r"\\(.)", lambda e: {"n": "\n", "t": "\t"}.get(e.group(1), e.group(1)), m.group(3))
    return {"action": "write", "path": m.group(2), "text": text}


def move_file(args: dict, home: Path | None = None) -> str | None:
    """Move one file or folder into a folder that is there; None once the disk shows it,
    else an error the planner can read. Never replaces anything, and only visible things
    inside the home folder. In Finder a move cannot be seen on the screen, so a finished
    one was done again and again."""
    home = (home or Path.home()).resolve()
    src, to = (Path(str(home) + args[k][1:] if args[k].startswith("~/") else args[k]) for k in ("path", "to"))
    if not (src.is_absolute() and to.is_absolute() and src.name):
        return 'system_bad_path: write whole paths, such as "~/Notes/list.txt"'
    src, to = src.parent.resolve() / src.name, to.resolve()
    for path in (src, to):
        parts = path.relative_to(home).parts if path.is_relative_to(home) else ()
        if not parts or parts[0] == "Library" or any(p.startswith(".") for p in parts):
            return "system_bad_path: only visible files and folders inside the home folder"
    if not src.exists():
        near = [p.name for p in src.parent.iterdir() if p.stem == src.name] if src.parent.is_dir() else []
        return f"system_no_file: there is no {args['path']}" + (f"; there is {near[0]}" if near else "")
    if (src / ".localized").exists():
        return "system_bad_path: macOS needs that folder where it is"  # Documents, Downloads and the like
    if not to.is_dir():
        return f"system_no_folder: there is no folder {args['to']}"
    new = to / src.name
    if new.exists() or new.is_symlink():
        return f"system_exists: {args['to']} already has a {src.name}, and nothing was moved"
    try:
        src.rename(new)
    except OSError as exc:
        return f"system_failed: {exc.strerror}"
    return None if new.exists() and not src.exists() else "system_failed: the move did not show on the disk"


def zip_file(args: dict, home: Path | None = None) -> str | None:
    """NAME.zip next to one file or folder, as Finder's Compress makes it; None once it is
    there, else an error the planner can read. Never replaces a zip. The menu took the
    planner 64 s: the finished zip was made again and again."""
    home = (home or Path.home()).resolve()
    src = Path(str(home) + args["path"][1:] if args["path"].startswith("~/") else args["path"])
    if not (src.is_absolute() and src.name):
        return 'system_bad_path: write the whole path, such as "~/Notes/Photos"'
    src = src.parent.resolve() / src.name
    parts = src.relative_to(home).parts if src.is_relative_to(home) else ()
    if not parts or parts[0] == "Library" or any(p.startswith(".") for p in parts):
        return "system_bad_path: only visible files and folders inside the home folder"
    if not src.exists():
        return f"system_no_file: there is no {args['path']}"
    new = src.with_name(src.name + ".zip")
    if new.exists() or new.is_symlink():
        return f"system_exists: there is already a {new.name}, and nothing was made"
    part = src.with_name(f".{src.name}.{time.time_ns()}.part")  # a zip cut short never gets the real name
    try:
        ran = subprocess.run(
            ["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(src), str(part)],
            capture_output=True, text=True, timeout=ZIP_S - 5,
        )
        if ran.returncode:
            return f"system_failed: {ran.stderr.strip()[:200]}"
        os.link(part, new)  # unlike a rename, refuses when the name was taken meanwhile
    except subprocess.TimeoutExpired:
        return "system_timeout: too big to zip here"
    except OSError as exc:
        return f"system_failed: {exc.strerror}"
    finally:
        part.unlink(missing_ok=True)
    return None


def make_file(args: dict, home: Path | None = None) -> str | None:
    """Make a new folder or text file in the home folder; an error the planner can
    read, or None. Never replaces anything, and never a hidden file, Library or
    anything that could run. The save panel took the planner 90 s and often failed."""
    home = (home or Path.home()).resolve()
    if not args["path"].startswith(("~/", "/")):
        return 'system_bad_path: write the whole path, such as "~/Notes/list.txt"'
    path = Path(args["path"].replace("~", str(home), 1) if args["path"].startswith("~/") else args["path"])
    where = path.parent.parent if not path.parent.exists() else path.parent
    if not where.is_dir():
        return f"system_no_folder: there is no folder {args['path'].rpartition('/')[0]}"
    if where != path.parent:  # a guessed place: ~/Desktop/Lab was made while the user's Lab was in the home folder
        name = path.parent.name
        there = [p for p in ("", "Desktop/", "Documents/", "Downloads/") if (home / p / name).is_dir()]
        if there:
            return f"system_no_folder: there is no folder {args['path'].rpartition('/')[0]}; there is ~/{there[0]}{name}"
    path = where.resolve() / path.relative_to(where)
    parts = path.relative_to(home).parts if path.is_relative_to(home) else ()
    if not parts or parts[0] == "Library" or any(p.startswith(".") for p in parts):
        return "system_bad_path: only visible folders inside the home folder"
    if args["action"] == "write" and path.suffix.lower() not in TEXT_FILES:
        return "system_bad_path: only .txt, .md and .csv files; make others in their app"
    try:
        path.parent.mkdir(exist_ok=True)
        if args["action"] == "folder":
            path.mkdir(exist_ok=path.is_dir())  # already there is what was asked for
        else:
            with path.open("x", encoding="utf-8") as f:
                f.write(args["text"].rstrip("\n") + "\n")
    except FileExistsError:
        return f"system_exists: {args['path']} is already there, and nothing was changed"
    except OSError as exc:
        return f"system_failed: {exc.strerror}"
    return None


def parse(tokens: list[str]) -> dict | None:
    """`system` arguments -> {"action": ...}, or None when they are not valid."""
    t = [x.lower() for x in tokens]
    if t in (["mute"], ["unmute"]):
        return {"action": t[0]}
    if len(t) == 2 and t[0] == "volume" and t[1].rstrip("%").isdigit() and int(t[1].rstrip("%")) <= 100:
        return {"action": "volume", "level": int(t[1].rstrip("%"))}
    if len(t) == 2 and t[0] == "dark" and t[1] in ("on", "off"):
        return {"action": "dark", "on": t[1] == "on"}
    return None


def script(args: dict) -> list[str]:
    """AppleScript lines for parsed `system` arguments."""
    a = args["action"]
    if a == "volume":
        lines = [f"set volume output volume {int(args['level'])}"]
        # "set the volume to 30" means the user wants to hear it.
        return lines + (["set volume without output muted"] if args["level"] > 0 else [])
    if a in ("mute", "unmute"):
        return [f"set volume {'with' if a == 'mute' else 'without'} output muted"]
    if a == "dark":
        flag = "true" if args["on"] else "false"
        return [f'tell application "System Events" to tell appearance preferences to set dark mode to {flag}']
    raise ValueError(f"unknown system action {a!r}")


async def _osascript(lines: list[str], timeout: float, argv_tail: list[str] | None = None) -> tuple[str, str | None]:
    """(output, None) or ("", an error the planner can read)."""
    argv = ["/usr/bin/osascript"]
    for line in lines:
        argv += ["-e", line]
    argv += ["--", *argv_tail] if argv_tail else []
    proc = await asyncio.create_subprocess_exec(*argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        return "", "system_timeout: macOS did not answer; a permission prompt may be waiting for the user"
    if proc.returncode:
        msg = err.decode(errors="ignore").strip()
        if "-1743" in msg or "not authorized" in msg.lower():
            return "", (
                "system_not_allowed: the user must allow Jarvis to control that app "
                "(System Settings > Privacy & Security > Automation)"
            )
        return "", "system_failed: " + msg[:160]
    return out.decode(errors="ignore").strip(), None


def no_effect(args: dict, settings: str) -> str | None:
    """Why `get volume settings` does not show what was asked, or None.
    Some outputs (AirPods Max, HDMI) accept a new volume and ignore it."""
    level = re.search(r"output volume:(\d+)", settings)
    muted = "output muted:true" in settings
    a = args["action"]
    if a == "volume" and (level is None or abs(int(level.group(1)) - args["level"]) > 3):
        now = f"it is still {level.group(1)}" if level else "it has no volume setting"
        return f"system_no_effect: the connected sound output ignored the volume change ({now})"
    if a in ("mute", "unmute") and muted != (a == "mute"):
        return f"system_no_effect: the connected sound output ignored {a}"
    return None


async def run(args: dict, timeout: float = 15.0) -> str | None:
    """Apply it and read it back. None when it worked, else an error the planner can read."""
    if sys.platform != "darwin":
        return "system_unavailable: only on a Mac"
    if args["action"] in ("folder", "write", "move", "zip"):
        do = {"move": move_file, "zip": zip_file}.get(args["action"], make_file)
        try:  # Desktop, Documents and Downloads: macOS may ask the user first
            return await asyncio.wait_for(asyncio.to_thread(do, args), ZIP_S if do is zip_file else timeout)
        except TimeoutError:
            return "system_timeout: macOS did not answer; a permission prompt may be waiting for the user"
    if args["action"] == "remind":
        d = args["due"]
        when = [str(d.year), str(d.month), str(d.day), str(d.hour * 3600 + d.minute * 60)] if d else []
        made, err = await _osascript([_REMIND_SCRIPT], timeout, [args["title"], *when])
        return err or (None if made == args["title"] else "system_failed: Reminders did not confirm the new reminder")
    _, err = await _osascript(script(args), timeout)
    if err or args["action"] == "dark":
        return err
    for wait in (0.1, 0.4, 0.8):  # Bluetooth outputs report the new level late
        await asyncio.sleep(wait)
        settings, err = await _osascript(["get volume settings"], timeout)
        if err or no_effect(args, settings) is None:
            return err
    return no_effect(args, settings)


def screenshot_folder() -> str:
    """Where cmd+shift+3 saves, as ~/ when it is in the home folder. The planner
    said "saved to the Desktop" to a user whose Mac saves to Downloads."""
    if sys.platform != "darwin":
        return "~/Desktop"
    try:
        out = subprocess.run(
            ["/usr/bin/defaults", "read", "com.apple.screencapture", "location"], capture_output=True, text=True, timeout=2
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    return out.replace(str(Path.home()), "~", 1) or "~/Desktop"


async def state() -> str:
    """Sound and appearance as they are now, for the done check: a screenshot
    does not show the volume."""
    out, err = await _osascript(["get volume settings"], 5)
    level = re.search(r"output volume:(\d+)", out)
    if err or not level:
        return ""
    dark, err = await _osascript(['tell application "System Events" to get dark mode of appearance preferences'], 5)
    parts = [f"output volume {level.group(1)} of 100", "muted" if "output muted:true" in out else "not muted"]
    return ", ".join(parts + ([] if err else [f"dark mode {'on' if dark == 'true' else 'off'}"]))


_battery: tuple[float, str | None] = (0.0, None)
_BATT = re.compile(r"(\d{1,3})%;\s*([a-zA-Z ]+?);")


def battery(now: float | None = None) -> str | None:
    """"Battery: 56%, discharging" (read at most once a minute), or None
    without a battery or off macOS."""
    global _battery
    now = time.monotonic() if now is None else now
    if _battery[1] is not None and now - _battery[0] < 60:
        return _battery[1]
    line = None
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=2).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        line = parse_battery(out)
    _battery = (now, line)
    return line


def parse_battery(pmset_out: str) -> str | None:
    m = _BATT.search(pmset_out)
    return f"Battery: {int(m.group(1))}%, {m.group(2).strip()}" if m else None
