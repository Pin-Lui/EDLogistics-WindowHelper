"""WindowHelper - a plugin for EDLogistics (plugin API 2, EDLogistics 2.5.6 or newer).

A small window manager for running several Elite Dangerous clients on one PC:
it finds the game windows, names each by its commander, and puts the windows
back where they were saved, frames the window that has the focus, and
switches between the windows with keys, mouse buttons or controller buttons.
No previews.

Copyright (C) 2026 Pin-Lui

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. This program is distributed in the hope that it will be useful, but
WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
details: <https://www.gnu.org/licenses/>.

The tab's look (panel, card, button, badge, notice) follows EDLogistics by
SmokeyRooster (GPL v3). Naming a game window by its journal follows
Elite-O-Preview (GPL v3), adapted from EVE-O Preview by Aura Asuna.

The file, in this order:
  1. the logic: settings and saved positions, naming a window, WindowHelper
  2. WindowsSystem: the only code that touches Windows
  3. the page: TAB_HTML, TAB_CSS, TAB_JS
  4. the updater and the hooks EDLogistics calls
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

PLUGIN_VERSION = "1.0.2"

logger = logging.getLogger("WindowHelper")

GAME_EXE = "elitedangerous64.exe"
JOURNAL_PARTS = ("Saved Games", "Frontier Developments", "Elite Dangerous")
SCAN_SECONDS = 1.0            # how often the game windows are looked at
JOURNAL_SECONDS = 2.0         # how often a game's journal is read for its commander
START_SLACK_SECONDS = 2.0     # a journal may be this much older than its game's start (the clocks' rounding)
PLACE_DELAY_SECONDS = 5.0     # a game that just started is placed this long after its window showed: the game sets its window up first
OWNER_RETRY_SECONDS = 30.0    # so long until Windows is asked again who runs a game
MAX_READ_BYTES = 32 * 1024 * 1024
DEFAULT_SETTINGS = {"auto_apply": True, "highlight": True}
DEFAULT_COLOUR = "#38bdf8"
DEFAULT_THICKNESS = 2
MAX_THICKNESS = 20
MODIFIER_KEYS = (16, 17, 18, 91, 92, 160, 161, 162, 163, 164, 165)   # Shift, Ctrl, Alt, Win: no keys of their own
MOUSE_BUTTONS = {1: "Mouse Left", 2: "Mouse Right", 4: "Mouse Middle", 5: "Mouse 4", 6: "Mouse 5"}   # Windows' number -> name
HAT_NAMES = ("Up", "Up-Right", "Right", "Down-Right", "Down", "Down-Left", "Left", "Up-Left")
POLL_MS = 15                  # how often the mouse buttons are looked at, and the longest a message waits
UPDATE_REPO = "Pin-Lui/EDLogistics-WindowHelper"        # the plugin's own repository: updates come from its releases only
UPDATE_FILE = "plugin.py"                               # the file a release carries
UPDATE_TIMEOUT_S = 15
UPDATE_MAX_BYTES = 2 * 1024 * 1024                      # a file bigger than this is not this plugin
UPDATE_VERSION_LINE = re.compile(r'(?m)^PLUGIN_VERSION = "(\d+(?:\.\d+){1,3})"[ \t]*\r?$')


# =============================================================================
# 1. The logic
# =============================================================================

def normalize_data(raw: Any) -> Dict[str, Any]:
    """The data file's content, with everything missing or wrong put right."""
    data = raw if isinstance(raw, dict) else {}
    settings = dict(DEFAULT_SETTINGS)
    for name in DEFAULT_SETTINGS:
        value = (data.get("settings") or {}).get(name) if isinstance(data.get("settings"), dict) else None
        if isinstance(value, bool):
            settings[name] = value
    settings["highlight_colour"] = valid_colour((data.get("settings") or {}).get("highlight_colour") if isinstance(data.get("settings"), dict) else None) or DEFAULT_COLOUR
    settings["highlight_thickness"] = valid_thickness((data.get("settings") or {}).get("highlight_thickness") if isinstance(data.get("settings"), dict) else None) or DEFAULT_THICKNESS
    settings["release_key"] = valid_key((data.get("settings") or {}).get("release_key") if isinstance(data.get("settings"), dict) else None)
    commanders: Dict[str, Dict[str, Any]] = {}
    stored = data.get("commanders")
    if isinstance(stored, dict):
        for name, entry in stored.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(entry, dict):
                continue
            kept = dict(entry)
            position = normalize_position(entry.get("position"))
            if position:
                kept["position"] = position
            else:
                kept.pop("position", None)
            for key, check in (("colour", valid_colour), ("thickness", valid_thickness)):
                value = check(entry.get(key))
                if value:
                    kept[key] = value
                else:
                    kept.pop(key, None)
            commanders[name] = kept
    groups = []
    for group in data.get("groups") if isinstance(data.get("groups"), list) else []:
        if isinstance(group, dict) and isinstance(group.get("name"), str) and group["name"].strip():
            members = []
            for member in group.get("members") if isinstance(group.get("members"), list) else []:
                if isinstance(member, str) and member.strip() and member not in members:
                    members.append(member)
            groups.append({"name": group["name"].strip(), "members": members,
                           "forward": valid_key(group.get("forward")), "backward": valid_key(group.get("backward"))})
    users = {}
    for user, name in (data.get("users") if isinstance(data.get("users"), dict) else {}).items():
        if isinstance(user, str) and user.strip() and isinstance(name, str) and name.strip():
            users[user.strip().lower()] = name.strip()
    out = dict(data)
    out["users"] = users
    out["settings"] = settings
    out["commanders"] = commanders
    out["groups"] = groups
    return out


def valid_colour(raw: Any) -> str:
    """'#rrggbb' in small letters, or '' if it is not a colour code."""
    return raw.lower() if isinstance(raw, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", raw) else ""


def valid_thickness(raw: Any) -> int:
    """1 to MAX_THICKNESS, or 0 if it is not a thickness."""
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and 1 <= raw <= MAX_THICKNESS else 0


def valid_key(raw: Any) -> Optional[Dict[str, Any]]:
    """A bind as the page or the controller watch reports it; None if it is not one. Three kinds:

    a key           {vk, mods, text}                    `vk` is Windows' number of the key
    a mouse button  {kind: "mouse", vk, mods, text}     `vk` is one of MOUSE_BUTTONS
    a controller    {kind: "pad", vid, pid, path, button or hat, text}
                    `button` counts from 1; `hat` is one of eight directions, 0 = up, clockwise

    `mods` adds 1 for Alt, 2 for Ctrl, 4 for Shift, 8 for the Windows key.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("text"), str) or not raw["text"].strip():
        return None
    whole = lambda value, low, high: isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    text = raw["text"].strip()[:80]
    kind = raw.get("kind") or "key"
    if kind == "pad":
        if not whole(raw.get("vid"), 0, 0xFFFF) or not whole(raw.get("pid"), 0, 0xFFFF) or not isinstance(raw.get("path"), str):
            return None
        if whole(raw.get("button"), 1, 1024) and raw.get("hat") is None:
            return {"kind": "pad", "vid": raw["vid"], "pid": raw["pid"], "path": raw["path"][:400], "button": raw["button"], "text": text}
        if whole(raw.get("hat"), 0, 7) and raw.get("button") is None:
            return {"kind": "pad", "vid": raw["vid"], "pid": raw["pid"], "path": raw["path"][:400], "hat": raw["hat"], "text": text}
        return None
    vk, mods = raw.get("vk"), raw.get("mods")
    if not whole(mods, 0, 15):
        return None
    if kind == "mouse":
        return {"kind": "mouse", "vk": vk, "mods": mods, "text": text} if vk in MOUSE_BUTTONS else None
    if kind != "key" or not whole(vk, 1, 254) or vk in MODIFIER_KEYS or vk in MOUSE_BUTTONS:
        return None
    return {"vk": vk, "mods": mods, "text": text}


def same_key(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]]) -> bool:
    """Whether two binds are the same key or button (a controller is the same by its make and model)."""
    if not a or not b or (a.get("kind") or "key") != (b.get("kind") or "key"):
        return False
    if a.get("kind") == "pad":
        return (a["vid"], a["pid"], a.get("button"), a.get("hat")) == (b["vid"], b["pid"], b.get("button"), b.get("hat"))
    return a["vk"] == b["vk"] and a["mods"] == b["mods"]


def hat_direction(value: int, low: int, high: int) -> Optional[int]:
    """A hat switch's value as one of eight directions (0 = up, clockwise); None when it rests.

    A hat counts its positions from `low` to `high` (eight of them, or four); anything outside means "in the middle".
    """
    count = high - low + 1
    if count <= 0 or not low <= value <= high:
        return None
    return round((value - low) * 8 / count) % 8


def new_presses(before: Optional[Tuple[frozenset, Optional[int]]], now: Tuple[frozenset, Optional[int]]) -> List[Tuple[str, int]]:
    """What was pressed between two reports of a controller: [("button", 7), ("hat", 0), ...].

    The first report of a device says only what is held, not what was just pressed. A lone button in it is
    taken as a press (a button box says nothing until its first press); more than one is taken as switches
    that rest in "on".
    """
    buttons, hat = now
    if before is None:
        return [("button", next(iter(buttons)))] if len(buttons) == 1 and hat is None else []
    pressed: List[Tuple[str, int]] = [("button", b) for b in sorted(buttons - before[0])]
    if hat is not None and hat != before[1]:
        pressed.append(("hat", hat))
    return pressed


def pad_fits(bind: Dict[str, Any], device: Dict[str, Any], what: Tuple[str, int], twins: int) -> bool:
    """Whether a controller bind means this press on this device.

    The device is the one the bind was made on (same path), or, when only one device of that make and model
    is connected, that one (it may have moved to another USB port).
    """
    if bind.get(what[0]) != what[1] or (bind["vid"], bind["pid"]) != (device["vid"], device["pid"]):
        return False
    return bind["path"].lower() == device["path"].lower() or twins <= 1


BARE_NAMES = ("controller", "gamepad", "game controller", "joystick", "usb input device", "hid-compliant game controller")


def nameless(vid: int, pid: int) -> str:
    """What a controller is called while Windows gives no name for it."""
    return "Controller %04X:%04X" % (vid, pid)


def plumbing(name: str) -> bool:
    """True for what Windows calls the wiring between a controller and the PC, not the controller:
    'Bluetooth LE Service {00001812-...}', 'Bluetooth LE Device 3cfa061182b8', 'USB Input Device', 'HID-compliant ...'."""
    low = name.lower()
    return bool(re.search(r"\{[0-9a-f]{8}-[0-9a-f-]{27}\}", low) or re.search(r"\b[0-9a-f]{12}$", low)
                or re.match(r"(bluetooth|usb|hid)\b.*\b(service|device|dienst|gerät|geraet|eingabegerät)\b", low)
                or low.startswith("hid-") or low.startswith("hid "))


def pick_name(told: List[str], registry: str) -> str:
    """A controller's name out of what Windows says about it, in the order asked: the first real name.

    A bare word such as "Controller" counts only when nothing better is there; the registry's name goes before it.
    """
    clean = [" ".join(str(name).split()) for name in told if name and str(name).strip()]
    clean = [name for name in clean if not plumbing(name)]
    real = [name for name in clean if name.lower() not in BARE_NAMES]
    registry = " ".join(str(registry or "").split())
    registry = "" if plumbing(registry) else registry
    return (real + ([registry] if registry else []) + clean + [""])[0][:60]


def instance_id(path: str) -> str:
    """Windows' name of a device in its device tree, out of the path raw input gives:
    '\\\\?\\HID#VID_045E&PID_0B13&IG_00#8&1a2b&0&0000#{4d1e55b2-...}' -> 'HID\\VID_045E&PID_0B13&IG_00\\8&1a2b&0&0000'."""
    text = path[4:] if path.startswith(("\\\\?\\", "\\\\.\\")) else path
    if text.endswith("}") and "#{" in text:
        text = text[:text.rindex("#{")]
    return text.replace("#", "\\")


def pad_bind(device: Dict[str, Any], what: Tuple[str, int]) -> Dict[str, Any]:
    """The bind for a press on a controller, with its name for the page."""
    name = device.get("name") or nameless(device["vid"], device["pid"])
    text = f"{name}: Button {what[1]}" if what[0] == "button" else f"{name}: Hat {HAT_NAMES[what[1]]}"
    return {"kind": "pad", "vid": device["vid"], "pid": device["pid"], "path": device["path"], what[0]: what[1], "text": text[:80]}


def next_in_cycle(members: List[str], running: List[str], active: str, backward: bool) -> str:
    """The commander a group's key switches to: the next running one after the active one, round and round.

    From outside the group (or from no game at all) it starts at the group's first running commander.
    """
    order = [m for m in members if m in running]
    if backward:
        order.reverse()
    if not order:
        return ""
    return order[(order.index(active) + 1) % len(order)] if active in order else order[0]


def normalize_position(raw: Any) -> Optional[Dict[str, Any]]:
    """A saved position, or None if it is not one."""
    if not isinstance(raw, dict):
        return None
    try:
        position = {key: int(raw[key]) for key in ("x", "y", "w", "h")}
        screen_rect = [int(v) for v in raw["screen_rect"]]
    except (KeyError, TypeError, ValueError):
        return None
    if position["w"] <= 0 or position["h"] <= 0 or len(screen_rect) != 4 or not isinstance(raw.get("screen"), str) or not raw["screen"]:
        return None
    position["maximized"] = bool(raw.get("maximized"))
    position["screen"] = raw["screen"]
    position["screen_rect"] = screen_rect
    return position


def screen_number(device: str) -> str:
    """'\\\\.\\DISPLAY2' -> '2' (the number Windows shows for a screen)."""
    found = re.search(r"(\d+)\s*$", device or "")
    return found.group(1) if found else "?"


def position_text(position: Optional[Dict[str, Any]], screens: List[Dict[str, Any]]) -> str:
    """What a window's row says about its saved position."""
    if not position:
        return "no position saved"
    number = screen_number(position["screen"])
    if not any(s["device"] == position["screen"] for s in screens):
        return f"Screen {number} is not connected"
    size = "maximized" if position["maximized"] else f"{position['w']} \u00d7 {position['h']}"
    return f"Screen {number} \u00b7 {size}"


def target_rect(position: Dict[str, Any], screens: List[Dict[str, Any]]) -> Optional[Tuple[int, int, int, int]]:
    """Where a saved position is now: on its screen, wherever that screen stands today.

    None if the screen is not connected. A window that would hang over the
    screen's edge after the screen changed is pushed back onto it.
    """
    screen = next((s for s in screens if s["device"] == position["screen"]), None)
    if screen is None:
        return None
    was = position["screen_rect"]
    x = position["x"] - was[0] + screen["x"]
    y = position["y"] - was[1] + screen["y"]
    w, h = position["w"], position["h"]
    if (screen["w"], screen["h"]) != (was[2], was[3]):
        if w <= screen["w"]:
            x = min(max(x, screen["x"]), screen["x"] + screen["w"] - w)
        if h <= screen["h"]:
            y = min(max(y, screen["y"]), screen["y"] + screen["h"] - h)
    return x, y, w, h


def commander_in(line: str) -> Optional[str]:
    """The commander a journal line names, if it is a Commander or LoadGame line."""
    if '"Commander"' not in line and '"LoadGame"' not in line:
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict):
        return None
    value = entry.get("Name") if entry.get("event") == "Commander" else entry.get("Commander") if entry.get("event") == "LoadGame" else None
    return value.strip() or None if isinstance(value, str) else None


def same_session(previous: Optional[str], new: str) -> bool:
    """Journal.<start>.01.log and Journal.<start>.02.log belong to one game session."""
    if not previous:
        return False
    def session(path: str) -> str:
        name = os.path.splitext(os.path.basename(path))[0]
        return name.rsplit(".", 1)[0] if "." in name else name
    return session(previous).lower() == session(new).lower() and os.path.dirname(previous).lower() == os.path.dirname(new).lower()


class Game:
    """One running game and what is known about it."""

    def __init__(self, window: int, pid: int, started: float):
        self.window, self.pid, self.started = window, pid, started
        self.owner_known = False
        self.owner_asked = 0.0
        self.user = ""
        self.folder: Optional[str] = None
        self.journal: Optional[str] = None
        self.offset = 0
        self.commander = ""
        self.next_read = 0.0
        self.placed_for: Optional[Tuple[str, bool]] = None      # the commander the saved position was applied for, and whether the journal had named him
        self.named = False            # True: the game's own journal names the commander; False: remembered for its Windows user
        self.fresh = False            # True: the game started while the plugin ran
        self.found = 0.0              # when its window was first seen
        self.place: Dict[str, Any] = {}


class WindowHelper:
    """The plugin's state. `system` is the only way it reaches Windows."""

    def __init__(self, data_dir: str, system: Any, now=time.time):
        self._file = os.path.join(data_dir, "windowhelper.json")
        self.system = system
        self._now = now
        self.lock = threading.RLock()
        self.games: Dict[int, Game] = {}
        self.looked = False           # True after the first look: games found later have just started
        self.app_folders: Dict[str, str] = {}      # journal folders the app has told us about (lower case -> as given)
        self.screens: List[Dict[str, Any]] = []
        self.foreground = 0
        self.problem = ""
        self.data = self._read_data()
        self.keys_version = 1                      # goes up whenever the keys Windows should listen for change
        self.keys_paused = 0.0                     # until when the keys are off: while the page waits for a key press
        self.keys_refused: List[str] = []          # the keys Windows did not give us
        self._keys_settled = threading.Event()
        self.captured: Optional[Dict[str, Any]] = None     # a controller button pressed while the page waits for a bind
        self.updated_to = ""                       # set by the updater once a newer version is in place

    # ---- the data file ---------------------------------------------------------
    def _read_data(self) -> Dict[str, Any]:
        try:
            with open(self._file, encoding="utf-8") as handle:
                return normalize_data(json.load(handle))
        except FileNotFoundError:
            return normalize_data({})
        except (OSError, ValueError) as exc:
            logger.warning("The data file could not be read (%s); it is kept as windowhelper.json.bad", exc)
            try:
                os.replace(self._file, self._file + ".bad")
            except OSError:
                pass
            return normalize_data({})

    def _write_data(self) -> None:
        os.makedirs(os.path.dirname(self._file), exist_ok=True)
        temp = self._file + ".new"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=1, ensure_ascii=False)
        os.replace(temp, self._file)

    def _position(self, commander: str) -> Optional[Dict[str, Any]]:
        return (self.data["commanders"].get(commander) or {}).get("position")

    # ---- what the app tells us ---------------------------------------------------
    def note_journal_folder(self, folder: str) -> None:
        if folder:
            with self.lock:
                self.app_folders.setdefault(os.path.normpath(folder).lower(), os.path.normpath(folder))

    # ---- looking at the game windows (the plugin's own thread) -------------------
    def look(self) -> None:
        """One look at Windows: which games run, who they are, where their windows are."""
        found = self.system.games()
        screens = self.system.screens()
        foreground = self.system.foreground()
        with self.lock:
            self.screens, self.foreground = screens, foreground
            running = {g["window"] for g in found}
            for window in [w for w in self.games if w not in running]:
                gone = self.games.pop(window)
                logger.info("Game window gone: %s", gone.commander or gone.user or gone.pid)
            for entry in found:
                game = self.games.get(entry["window"])
                if game is None or game.pid != entry["pid"]:
                    self.games[entry["window"]] = game = Game(entry["window"], entry["pid"], entry["started"])
                    game.fresh, game.found = self.looked, self._now()
                    logger.info("Game window found (process %s)%s", game.pid, ", just started" if game.fresh else "")
            self.looked = True
            games = list(self.games.values())
        for game in games:      # every game's user first: whether two share a journal folder decides how a journal is picked
            self._who(game)
        for game in games:
            self._commander(game)
        with self.lock:
            for game in games:
                if game.window in self.games:
                    self._follow(game)

    def _who(self, game: Game) -> None:
        """A game's Windows user and that user's journal folder."""
        now = self._now()
        if not game.owner_known and now - game.owner_asked >= OWNER_RETRY_SECONDS:
            game.owner_asked = now
            sid, user = self.system.owner(game.pid)
            if sid or user:
                game.owner_known, game.user = True, user
                game.folder = self._journal_folder(sid, user)
                logger.info("Process %s runs as %s", game.pid, user or sid)

    def _commander(self, game: Game) -> None:
        """A game's commander: its journal in the user's folder names it."""
        now = self._now()
        if not game.folder or now < game.next_read:
            return
        game.next_read = now + JOURNAL_SECONDS
        try:
            journal = self._pick_journal(game)
            if journal and journal != game.journal:
                if not same_session(game.journal, journal):
                    if game.named:
                        game.placed_for = None      # a new session under a name from an older journal: placed again at its login
                    game.commander, game.named = "", False
                game.journal, game.offset = journal, 0
            before = (game.commander, game.named)
            if journal:
                self._read_journal(game)
            if not game.named:
                self._remembered(game)
            if (game.commander, game.named) != before:
                logger.info("Process %s is commander %s%s", game.pid, game.commander, "" if game.named else " (remembered for its Windows user; the journal does not name him yet)")
                if game.commander:
                    with self.lock:
                        changed = False
                        if game.commander not in self.data["commanders"]:     # known from now on, for the groups
                            self.data["commanders"][game.commander] = {}
                            changed = True
                        user = game.user.strip().lower()
                        if game.named and user and not self._shares_user(game) and self.data["users"].get(user) != game.commander:
                            self.data["users"][user] = game.commander      # for the next start: who this Windows user is
                            changed = True
                        if changed:
                            self._write_data()
        except OSError as exc:
            logger.debug("Journal of process %s could not be read: %s", game.pid, exc)

    def _shares_user(self, game: Game) -> bool:
        """True if another running game belongs to the same Windows user: the user alone does not say who is who."""
        with self.lock:
            return any(g is not game and g.user and g.user.lower() == game.user.lower() for g in self.games.values())

    def _remembered(self, game: Game) -> None:
        """Until its journal names him: the commander this game's Windows user had last time, if the user runs one game."""
        user = game.user.strip().lower()
        with self.lock:
            name = self.data["users"].get(user, "") if user else ""
        game.commander = name if name and not self._shares_user(game) else ""

    def _journal_folder(self, sid: str, user: str) -> Optional[str]:
        profile = self.system.profile_dir(sid, user)
        if not profile:
            return None
        usual = os.path.join(profile, *JOURNAL_PARTS)
        if os.path.isdir(usual):
            return usual
        start = os.path.normpath(profile).lower() + os.sep
        with self.lock:
            moved = [path for low, path in self.app_folders.items() if low.startswith(start)]
        return moved[0] if moved else usual

    def _pick_journal(self, game: Game) -> Optional[str]:
        earliest = game.started - START_SLACK_SECONDS if game.started else 0.0
        candidates = []
        for name in os.listdir(game.folder):
            if name.lower().startswith("journal.") and name.lower().endswith(".log"):
                path = os.path.join(game.folder, name)
                changed = os.path.getmtime(path)
                if changed >= earliest:
                    candidates.append((changed, path))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        with self.lock:
            shared = any(g is not game and g.folder and g.folder.lower() == game.folder.lower() for g in self.games.values())
        if not shared:
            return candidates[0][1]
        # Several games write into this folder: Windows says which game has which journal open.
        for _, path in candidates:
            if game.pid in self.system.files_open_by(path):
                return path
        return game.journal

    def _read_journal(self, game: Game) -> None:
        with open(game.journal, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size < game.offset:
                game.offset = 0
            handle.seek(game.offset)
            chunk = handle.read(min(size - game.offset, MAX_READ_BYTES))
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        game.offset += end + 1
        for line in chunk[:end].decode("utf-8", errors="ignore").split("\n"):
            name = commander_in(line)
            if name:
                game.commander, game.named = name, True

    def _follow(self, game: Game) -> None:
        """Reads where a game's window is, and applies its commander's saved position once (setting on).

        A position is saved only when he says so (the button, the menu).
        """
        game.place = place = self.system.place(game.window)
        if not game.commander or not place or place.get("minimized"):
            return
        if game.fresh and self._now() - game.found < PLACE_DELAY_SECONDS:
            return                    # a game that just started sets its own window up first
        if game.placed_for != (game.commander, game.named):      # once by the remembered name, once more when the journal names him (the login)
            game.placed_for = (game.commander, game.named)
            if self.data["settings"]["auto_apply"] and self._position(game.commander):
                self._apply(game)

    def _save(self, game: Game) -> bool:
        place = game.place
        screen = next((s for s in self.screens if s["device"] == place.get("screen")), None)
        if not game.commander or not place or place.get("minimized") or screen is None:
            return False
        position = {"x": place["x"], "y": place["y"], "w": place["w"], "h": place["h"], "maximized": bool(place["maximized"]),
                    "screen": screen["device"], "screen_rect": [screen["x"], screen["y"], screen["w"], screen["h"]]}
        entry = self.data["commanders"].setdefault(game.commander, {})
        if entry.get("position") == position:
            return False
        entry["position"] = position
        logger.info("Saved the position of %s: screen %s, %sx%s", game.commander, screen_number(screen["device"]), place["w"], place["h"])
        return True

    def _apply(self, game: Game) -> str:
        """'' if the window was put to its saved place, else why not."""
        position = self._position(game.commander)
        if not position:
            return "no position saved"
        rect = target_rect(position, self.screens)
        if rect is None:
            return f"screen {screen_number(position['screen'])} is not connected"
        if (game.place or {}).get("minimized"):
            return "its window is minimized"
        if not self.system.move(game.window, rect[0], rect[1], rect[2], rect[3], position["maximized"], position["screen"]):
            logger.warning("The window of %s could not be moved", game.commander)
            return "Windows did not move the window"
        logger.info("Put the window of %s to its saved position", game.commander)
        return ""

    # ---- calls from the tab ------------------------------------------------------
    def call(self, action: str, data: Any) -> Dict[str, Any]:
        data = data if isinstance(data, dict) else {}
        with self.lock:
            message, level = "", "ok"
            if action == "state":
                pass
            elif action == "set_setting":
                name = data.get("name")
                if name not in DEFAULT_SETTINGS:
                    raise ValueError("Unknown setting")
                self.data["settings"][name] = bool(data.get("value"))
                self._write_data()
                logger.info("Setting %s is %s", name, "on" if data.get("value") else "off")
            elif action == "set_highlight":
                colour, thickness = valid_colour(data.get("colour")), valid_thickness(data.get("thickness"))
                if "colour" in data and not colour:
                    raise ValueError("That is not a colour code like #38bdf8.")
                if "thickness" in data and not thickness:
                    raise ValueError(f"The thickness is a whole number from 1 to {MAX_THICKNESS}.")
                if colour:
                    self.data["settings"]["highlight_colour"] = colour
                if thickness:
                    self.data["settings"]["highlight_thickness"] = thickness
                self._write_data()
            elif action == "set_commander":
                name = data.get("name")
                if not isinstance(name, str) or name not in self.data["commanders"]:
                    raise ValueError("That commander is not known.")
                colour, thickness = data.get("colour"), data.get("thickness")
                if colour is not None and not valid_colour(colour):
                    raise ValueError("That is not a colour code like #38bdf8.")
                if thickness is not None and not valid_thickness(thickness):
                    raise ValueError(f"The thickness is a whole number from 1 to {MAX_THICKNESS}.")
                entry = self.data["commanders"][name]
                for key, value in (("colour", valid_colour(colour)), ("thickness", valid_thickness(thickness))):
                    if value:
                        entry[key] = value
                    else:
                        entry.pop(key, None)
                self._write_data()
                logger.info("Highlight of %s: %s, %s", name, entry.get("colour") or "as all", entry.get("thickness") or "as all")
            elif action == "save_group":
                message, level = self._save_group(data)
            elif action == "delete_group":
                index = self._group_index(data)
                gone = self.data["groups"].pop(index)
                self._write_data()
                self._keys_changed()
                logger.info("Group %s deleted", gone["name"])
            elif action == "set_release_key":
                key = valid_key(data.get("key"))
                if data.get("key") is not None and not key:
                    raise ValueError("That key cannot be used.")
                if key:
                    taken = self._key_user(key)
                    if taken:
                        raise ValueError(f"{key['text']} is already the {taken}.")
                self.data["settings"]["release_key"] = key
                self._write_data()
                message, level = self._keys_changed(wait=True)
                logger.info("Cursor release key: %s", key["text"] if key else "none")
            elif action == "keys":
                self.keys_paused = 0.0 if data.get("on") else time.time() + 30.0    # never off for good if the page goes away
                self.captured = None
                self._keys_changed()
            elif action == "captured":
                bind, self.captured = self.captured, None
                return {"ok": True, "message": "", "level": "ok", "bind": bind}
            elif action in ("save_positions", "save_one"):
                games = self._chosen(action, data)
                saved = [g for g in games if g.place and not g.place.get("minimized")]
                changed = [g for g in saved if self._save(g)]
                if changed:
                    self._write_data()
                if not saved:
                    message, level = "No window to save: a game needs a loaded commander and a window that is not minimized.", "warn"
                else:
                    message = f"Saved the position of {saved[0].commander}." if len(saved) == 1 else f"Saved the positions of {len(saved)} windows."
            elif action in ("apply_positions", "apply_one"):
                games = self._chosen(action, data)
                with_position = [g for g in games if self._position(g.commander)]
                failed = [(g, why) for g in with_position for why in [self._apply(g)] if why]
                moved = len(with_position) - len(failed)
                if not with_position:
                    message, level = "No saved position for these windows.", "warn"
                elif failed:
                    message = (f"Put {moved} window{'s' if moved != 1 else ''} to its saved position. " if moved else "") + \
                        "Not moved: " + "; ".join(f"{g.commander} ({why})" for g, why in failed) + "."
                    level = "warn"
                else:
                    message = f"Put the window of {with_position[0].commander} to its saved position." if moved == 1 else f"Put {moved} windows to their saved positions."
            elif action == "forget":
                game = self._game(data)
                entry = self.data["commanders"].get(game.commander) or {}
                if entry.pop("position", None):
                    self._write_data()
                    logger.info("Forgot the saved position of %s", game.commander)
                message = f"Forgot the saved position of {game.commander}."
            elif action == "front":
                game = self._game(data, named=False)
                if not self.system.bring_to_front(game.window):
                    message, level = "Windows did not bring the window to the front.", "warn"
            else:
                raise ValueError("Unknown action: " + str(action))
            return {"ok": True, "message": message, "level": level, "state": self.state()}

    # ---- groups and keys ----------------------------------------------------------
    def _group_index(self, data: Dict[str, Any]) -> int:
        index = data.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(self.data["groups"]):
            raise ValueError("That group is no longer there.")
        return index

    def _key_user(self, key: Dict[str, Any], but_group: int = -1, but_release: bool = False) -> str:
        """Who uses a key already: 'forward key of the group All', ...; '' if nobody does."""
        if not but_release and same_key(key, self.data["settings"]["release_key"]):
            return "cursor release key"
        for index, group in enumerate(self.data["groups"]):
            if index != but_group:
                for which in ("forward", "backward"):
                    if same_key(key, group[which]):
                        return f"{which} key of the group {group['name']}"
        return ""

    def _save_group(self, data: Dict[str, Any]) -> Tuple[str, str]:
        index = data.get("index")
        new = index == -1
        if not new:
            index = self._group_index(data)
        name = data.get("name").strip() if isinstance(data.get("name"), str) else ""
        if not name:
            raise ValueError("The group needs a name.")
        if any(i != index and g["name"].lower() == name.lower() for i, g in enumerate(self.data["groups"])):
            raise ValueError(f"There is a group {name} already.")
        members: List[str] = []
        for member in data.get("members") if isinstance(data.get("members"), list) else []:
            if isinstance(member, str) and member.strip() and member not in members:
                members.append(member)
        keys = {}
        for which in ("forward", "backward"):
            keys[which] = valid_key(data.get(which))
            if data.get(which) is not None and not keys[which]:
                raise ValueError("That key cannot be used.")
            if keys[which]:
                taken = self._key_user(keys[which], but_group=-1 if new else index)
                if taken:
                    raise ValueError(f"{keys[which]['text']} is already the {taken}.")
        if same_key(keys["forward"], keys["backward"]):
            raise ValueError("The forward and the backward key are the same.")
        group = {"name": name, "members": members, "forward": keys["forward"], "backward": keys["backward"]}
        if new:
            self.data["groups"].append(group)
        else:
            self.data["groups"][index] = group
        self._write_data()
        logger.info("Group %s saved: %d commanders, keys %s / %s", name, len(members),
                    keys["forward"]["text"] if keys["forward"] else "-", keys["backward"]["text"] if keys["backward"] else "-")
        return self._keys_changed(wait=True)

    def _keys_changed(self, wait: bool = False) -> Tuple[str, str]:
        """Tells the thread that listens for keys. With `wait`: what Windows said to the new keys."""
        self._keys_settled.clear()
        self.keys_version += 1
        if not wait or self.system is None or not getattr(self.system, "listens", False):
            return "", "ok"
        self.lock.release()
        try:
            self._keys_settled.wait(1.5)
        finally:
            self.lock.acquire()
        if self.keys_refused:
            return "Windows did not give " + ", ".join(self.keys_refused) + ": another program uses " + \
                ("it" if len(self.keys_refused) == 1 else "them") + ".", "warn"
        return "", "ok"

    def key_plan(self) -> Tuple[int, List[Tuple[int, Dict[str, Any]]]]:
        """(version, [(number, bind)]) - what Windows should listen for. Number 1 is the cursor release;
        a group's forward bind is 10 + 2 x its place, its backward bind one more."""
        with self.lock:
            plan: List[Tuple[int, Dict[str, Any]]] = []
            if self.keys_paused and time.time() >= self.keys_paused:
                self.keys_paused = 0.0
                self.keys_version += 1
            if not self.keys_paused:
                key = self.data["settings"]["release_key"]
                if key:
                    plan.append((1, dict(key)))
                for index, group in enumerate(self.data["groups"]):
                    for offset, which in ((0, "forward"), (1, "backward")):
                        if group[which]:
                            plan.append((10 + 2 * index + offset, dict(group[which])))
            return self.keys_version, plan

    def capturing(self) -> bool:
        """Whether the page waits for a bind: then a controller button is handed to it, not acted on."""
        return bool(self.keys_paused) and time.time() < self.keys_paused

    def capture(self, bind: Dict[str, Any]) -> None:
        """The controller watch hands over a button pressed while the page waits."""
        with self.lock:
            if self.capturing() and self.captured is None:
                self.captured = valid_key(bind)

    def keys_listening(self, version: int, refused: List[str]) -> None:
        """The key thread reports what Windows said to a plan."""
        with self.lock:
            if version == self.keys_version:
                self.keys_refused = list(refused)
                self._keys_settled.set()
        if refused:
            logger.warning("Windows refused the keys %s", ", ".join(refused))

    def key_pressed(self, number: int) -> None:
        """A key Windows listens for was pressed (the key thread calls this)."""
        if number == 1:
            self.system.release_cursor()
            return
        foreground = self.system.foreground()
        with self.lock:
            index, backward = (number - 10) // 2, bool((number - 10) % 2)
            if not 0 <= index < len(self.data["groups"]):
                return
            running = {g.commander: g.window for g in self.games.values() if g.commander}
            active = next((g.commander for g in self.games.values() if g.window == foreground), "")
            target = next_in_cycle(self.data["groups"][index]["members"], list(running), active, backward)
            window = running.get(target)
        if window:
            self.system.activate(window)

    def pad_named(self, vid: int, pid: int, name: str) -> None:
        """Windows gave a controller's name: binds made while it had none get it too."""
        with self.lock:
            binds = [self.data["settings"]["release_key"]] + [g[w] for g in self.data["groups"] for w in ("forward", "backward")]
            changed = False
            for bind in binds:
                if not (bind and bind.get("kind") == "pad" and (bind["vid"], bind["pid"]) == (vid, pid) and ": " in bind["text"]):
                    continue
                had, what = bind["text"].rsplit(": ", 1)
                if had != name and (had == nameless(vid, pid) or plumbing(had)):      # numbers, or the wiring's name an earlier version took
                    bind["text"] = (name + ": " + what)[:80]
                    changed = True
            if changed:
                self._write_data()
                logger.info("Binds of %s now carry its name %s", nameless(vid, pid), name)

    def frame_for(self, window: int) -> Optional[Tuple[str, int]]:
        """(colour, thickness) of the frame around a window, or None if it gets none."""
        with self.lock:
            settings = self.data["settings"]
            game = self.games.get(window)
            if not settings["highlight"] or game is None:
                return None
            own = self.data["commanders"].get(game.commander) or {}
            return own.get("colour") or settings["highlight_colour"], own.get("thickness") or settings["highlight_thickness"]

    def _game(self, data: Dict[str, Any], named: bool = True) -> Game:
        try:
            game = self.games.get(int(data.get("id")))
        except (TypeError, ValueError):
            game = None
        if game is None:
            raise ValueError("That game window is no longer there.")
        if named and not game.commander:
            raise ValueError("That game has no commander loaded yet.")
        return game

    def _chosen(self, action: str, data: Dict[str, Any]) -> List[Game]:
        if action.endswith("_one"):
            return [self._game(data)]
        return [g for g in self._ordered() if g.commander]

    def _ordered(self) -> List[Game]:
        return sorted(self.games.values(), key=lambda g: (not g.commander, (g.commander or g.user).lower(), g.pid))

    def state(self) -> Dict[str, Any]:
        with self.lock:
            settings = self.data["settings"]
            windows = []
            for game in self._ordered():
                position = self._position(game.commander) if game.commander else None
                own = self.data["commanders"].get(game.commander) or {}
                windows.append({
                    "id": str(game.window), "commander": game.commander, "user": game.user,
                    "position": position_text(position, self.screens) if game.commander else "",
                    "has_position": bool(position),
                    "active": game.window == self.foreground,
                    "minimized": bool((game.place or {}).get("minimized")),
                    "colour": own.get("colour") or settings["highlight_colour"],
                })
            running = {g.commander for g in self.games.values() if g.commander}
            groups = [{"name": g["name"], "forward": g["forward"], "backward": g["backward"],
                       "members": [{"name": m, "running": m in running} for m in g["members"]]} for g in self.data["groups"]]
            known = sorted(set(self.data["commanders"]) | running | {m for g in self.data["groups"] for m in g["members"]}, key=str.lower)
            commanders = {name: {"colour": entry.get("colour", ""), "thickness": entry.get("thickness", 0)}
                          for name, entry in self.data["commanders"].items()}
            return {"version": PLUGIN_VERSION, "windows": windows, "settings": dict(settings), "groups": groups, "known": known,
                    "commanders": commanders, "keys_refused": list(self.keys_refused), "problem": self.problem,
                    "updated_to": self.updated_to}     # a newer version was put in place and waits for the next start


# =============================================================================
# 2. Windows
# =============================================================================

def _default_dll_search():
    """Context manager: start a program with the DLL search order Windows normally uses.

    The packed application looks for DLLs in its own folder first, and a program
    it starts would inherit that. The setting is put back afterwards.
    """
    import contextlib

    @contextlib.contextmanager
    def manager():
        kernel32, previous = None, ""
        if os.name == "nt" and getattr(sys, "frozen", False):
            try:
                import ctypes
                kernel32 = ctypes.WinDLL("kernel32")
                buffer = ctypes.create_unicode_buffer(32768)
                if kernel32.GetDllDirectoryW(len(buffer), buffer):
                    previous = buffer.value
                kernel32.SetDllDirectoryW(None)
            except Exception as exc:
                logger.warning("Could not reset the DLL search path: %s", exc)
                kernel32 = None
        try:
            yield
        finally:
            if kernel32 is not None and previous:
                try:
                    kernel32.SetDllDirectoryW(previous)
                except Exception:
                    pass
    return manager()


class WindowsSystem:
    """Everything the plugin asks of Windows. Positions are in real pixels of the whole desktop."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes
        self.c, self.w = ctypes, wintypes
        c, w = ctypes, wintypes
        self.user32 = c.WinDLL("user32", use_last_error=True)
        self.kernel32 = c.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = c.WinDLL("advapi32", use_last_error=True)
        self.gdi32 = c.WinDLL("gdi32", use_last_error=True)
        self._owners: Dict[int, Tuple[str, str]] = {}
        self.listens = True                 # run_desk() listens for keys and draws the frame
        u, k, a, g = self.user32, self.kernel32, self.advapi32, self.gdi32
        LRESULT = c.c_ssize_t
        self.WNDPROC = c.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WNDCLASSW(c.Structure):
            _fields_ = [("style", w.UINT), ("lpfnWndProc", self.WNDPROC), ("cbClsExtra", c.c_int), ("cbWndExtra", c.c_int),
                        ("hInstance", w.HANDLE), ("hIcon", w.HANDLE), ("hCursor", w.HANDLE), ("hbrBackground", w.HANDLE),
                        ("lpszMenuName", w.LPCWSTR), ("lpszClassName", w.LPCWSTR)]

        self.WNDCLASSW = WNDCLASSW

        class PROCESSENTRY32W(c.Structure):
            _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD), ("th32DefaultHeapID", c.c_size_t),
                        ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD), ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", c.c_long),
                        ("dwFlags", w.DWORD), ("szExeFile", c.c_wchar * 260)]

        class MONITORINFOEXW(c.Structure):
            _fields_ = [("cbSize", w.DWORD), ("rcMonitor", w.RECT), ("rcWork", w.RECT), ("dwFlags", w.DWORD), ("szDevice", c.c_wchar * 32)]

        class RM_UNIQUE_PROCESS(c.Structure):
            _fields_ = [("dwProcessId", w.DWORD), ("ProcessStartTime", w.FILETIME)]

        class RM_PROCESS_INFO(c.Structure):
            _fields_ = [("Process", RM_UNIQUE_PROCESS), ("strAppName", c.c_wchar * 256), ("strServiceShortName", c.c_wchar * 64),
                        ("ApplicationType", c.c_int), ("AppStatus", w.ULONG), ("TSSessionId", w.DWORD), ("bRestartable", w.BOOL)]

        self.PROCESSENTRY32W, self.MONITORINFOEXW, self.RM_PROCESS_INFO = PROCESSENTRY32W, MONITORINFOEXW, RM_PROCESS_INFO
        self.ENUMWINDOWS = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self.ENUMMONITORS = c.WINFUNCTYPE(w.BOOL, w.HANDLE, w.HDC, c.POINTER(w.RECT), w.LPARAM)

        def declare(function, result, *arguments):
            function.restype, function.argtypes = result, list(arguments)

        declare(k.CreateToolhelp32Snapshot, w.HANDLE, w.DWORD, w.DWORD)
        declare(k.Process32FirstW, w.BOOL, w.HANDLE, c.POINTER(PROCESSENTRY32W))
        declare(k.Process32NextW, w.BOOL, w.HANDLE, c.POINTER(PROCESSENTRY32W))
        declare(k.CloseHandle, w.BOOL, w.HANDLE)
        declare(k.OpenProcess, w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        declare(k.GetProcessTimes, w.BOOL, w.HANDLE, *[c.POINTER(w.FILETIME)] * 4)
        declare(k.LocalFree, w.HANDLE, w.HANDLE)
        declare(u.EnumWindows, w.BOOL, self.ENUMWINDOWS, w.LPARAM)
        declare(u.GetWindowThreadProcessId, w.DWORD, w.HWND, c.POINTER(w.DWORD))
        declare(u.IsWindowVisible, w.BOOL, w.HWND)
        declare(u.IsWindow, w.BOOL, w.HWND)
        declare(u.IsIconic, w.BOOL, w.HWND)
        declare(u.IsZoomed, w.BOOL, w.HWND)
        declare(u.GetWindow, w.HWND, w.HWND, w.UINT)
        declare(u.GetWindowTextW, c.c_int, w.HWND, w.LPWSTR, c.c_int)
        declare(u.GetWindowRect, w.BOOL, w.HWND, c.POINTER(w.RECT))
        declare(u.GetForegroundWindow, w.HWND)
        declare(u.SetForegroundWindow, w.BOOL, w.HWND)
        declare(u.ShowWindow, w.BOOL, w.HWND, c.c_int)
        declare(u.SetWindowPos, w.BOOL, w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT)
        declare(u.MonitorFromWindow, w.HANDLE, w.HWND, w.DWORD)
        declare(u.GetMonitorInfoW, w.BOOL, w.HANDLE, c.POINTER(MONITORINFOEXW))
        declare(u.EnumDisplayMonitors, w.BOOL, w.HDC, c.POINTER(w.RECT), self.ENUMMONITORS, w.LPARAM)
        declare(a.OpenProcessToken, w.BOOL, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
        declare(a.GetTokenInformation, w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.POINTER(w.DWORD))
        declare(a.ConvertSidToStringSidW, w.BOOL, c.c_void_p, c.POINTER(w.LPWSTR))
        declare(a.LookupAccountSidW, w.BOOL, w.LPCWSTR, c.c_void_p, w.LPWSTR, c.POINTER(w.DWORD), w.LPWSTR, c.POINTER(w.DWORD), c.POINTER(c.c_int))
        declare(u.ShowWindowAsync, w.BOOL, w.HWND, c.c_int)
        declare(u.SwitchToThisWindow, None, w.HWND, w.BOOL)
        declare(u.GetShellWindow, w.HWND)
        declare(u.ClipCursor, w.BOOL, c.POINTER(w.RECT))
        declare(u.RegisterHotKey, w.BOOL, w.HWND, c.c_int, w.UINT, w.UINT)
        declare(u.UnregisterHotKey, w.BOOL, w.HWND, c.c_int)
        declare(u.MsgWaitForMultipleObjectsEx, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.DWORD)
        declare(u.PeekMessageW, w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
        declare(u.TranslateMessage, w.BOOL, c.POINTER(w.MSG))
        declare(u.DispatchMessageW, LRESULT, c.POINTER(w.MSG))
        declare(u.DefWindowProcW, LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        declare(u.RegisterClassW, w.ATOM, c.POINTER(WNDCLASSW))
        declare(u.UnregisterClassW, w.BOOL, w.LPCWSTR, w.HANDLE)
        declare(u.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int,
                w.HWND, w.HANDLE, w.HANDLE, c.c_void_p)
        declare(u.DestroyWindow, w.BOOL, w.HWND)
        declare(u.SetLayeredWindowAttributes, w.BOOL, w.HWND, w.DWORD, c.c_ubyte, w.DWORD)
        declare(u.GetClientRect, w.BOOL, w.HWND, c.POINTER(w.RECT))
        declare(u.FillRect, c.c_int, w.HANDLE, c.POINTER(w.RECT), w.HANDLE)
        declare(u.InvalidateRect, w.BOOL, w.HWND, c.POINTER(w.RECT), w.BOOL)
        declare(k.GetModuleHandleW, w.HANDLE, w.LPCWSTR)
        declare(k.CreateFileW, w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
        declare(u.GetAsyncKeyState, c.c_short, c.c_int)

        class RAWINPUTDEVICE(c.Structure):
            _fields_ = [("usUsagePage", w.USHORT), ("usUsage", w.USHORT), ("dwFlags", w.DWORD), ("hwndTarget", w.HWND)]

        class RAWINPUTHEADER(c.Structure):
            _fields_ = [("dwType", w.DWORD), ("dwSize", w.DWORD), ("hDevice", w.HANDLE), ("wParam", w.WPARAM)]

        class RID_DEVICE_INFO_HID(c.Structure):
            _fields_ = [("cbSize", w.DWORD), ("dwType", w.DWORD), ("dwVendorId", w.DWORD), ("dwProductId", w.DWORD),
                        ("dwVersionNumber", w.DWORD), ("usUsagePage", w.USHORT), ("usUsage", w.USHORT), ("rest", w.DWORD * 2)]

        class HIDP_CAPS(c.Structure):
            _fields_ = [("Usage", w.USHORT), ("UsagePage", w.USHORT), ("InputReportByteLength", w.USHORT),
                        ("OutputReportByteLength", w.USHORT), ("FeatureReportByteLength", w.USHORT), ("Reserved", w.USHORT * 17),
                        ("NumberLinkCollectionNodes", w.USHORT), ("NumberInputButtonCaps", w.USHORT), ("NumberInputValueCaps", w.USHORT),
                        ("NumberInputDataIndices", w.USHORT), ("NumberOutputButtonCaps", w.USHORT), ("NumberOutputValueCaps", w.USHORT),
                        ("NumberOutputDataIndices", w.USHORT), ("NumberFeatureButtonCaps", w.USHORT), ("NumberFeatureValueCaps", w.USHORT),
                        ("NumberFeatureDataIndices", w.USHORT)]

        class HIDP_VALUE_CAPS(c.Structure):
            _fields_ = [("UsagePage", w.USHORT), ("ReportID", c.c_ubyte), ("IsAlias", c.c_ubyte), ("BitField", w.USHORT),
                        ("LinkCollection", w.USHORT), ("LinkUsage", w.USHORT), ("LinkUsagePage", w.USHORT), ("IsRange", c.c_ubyte),
                        ("IsStringRange", c.c_ubyte), ("IsDesignatorRange", c.c_ubyte), ("IsAbsolute", c.c_ubyte), ("HasNull", c.c_ubyte),
                        ("Reserved", c.c_ubyte), ("BitSize", w.USHORT), ("ReportCount", w.USHORT), ("Reserved2", w.USHORT * 5),
                        ("UnitsExp", w.ULONG), ("Units", w.ULONG), ("LogicalMin", c.c_long), ("LogicalMax", c.c_long),
                        ("PhysicalMin", c.c_long), ("PhysicalMax", c.c_long), ("UsageMin", w.USHORT), ("UsageMax", w.USHORT),
                        ("StringMin", w.USHORT), ("StringMax", w.USHORT), ("DesignatorMin", w.USHORT), ("DesignatorMax", w.USHORT),
                        ("DataIndexMin", w.USHORT), ("DataIndexMax", w.USHORT)]

        self.RAWINPUTDEVICE, self.RAWINPUTHEADER, self.RID_DEVICE_INFO_HID = RAWINPUTDEVICE, RAWINPUTHEADER, RID_DEVICE_INFO_HID
        self.HIDP_CAPS, self.HIDP_VALUE_CAPS = HIDP_CAPS, HIDP_VALUE_CAPS
        declare(u.RegisterRawInputDevices, w.BOOL, c.POINTER(RAWINPUTDEVICE), w.UINT, w.UINT)
        declare(u.GetRawInputData, w.UINT, w.HANDLE, w.UINT, c.c_void_p, c.POINTER(w.UINT), w.UINT)
        declare(u.GetRawInputDeviceInfoW, w.UINT, w.HANDLE, w.UINT, c.c_void_p, c.POINTER(w.UINT))
        try:
            self.hid = c.WinDLL("hid")
            h = self.hid
            declare(h.HidP_GetCaps, c.c_long, c.c_void_p, c.POINTER(HIDP_CAPS))
            declare(h.HidP_GetValueCaps, c.c_long, c.c_int, c.POINTER(HIDP_VALUE_CAPS), c.POINTER(w.USHORT), c.c_void_p)
            declare(h.HidP_GetUsages, c.c_long, c.c_int, w.USHORT, w.USHORT, c.POINTER(w.USHORT), c.POINTER(w.ULONG), c.c_void_p,
                    c.c_void_p, w.ULONG)
            declare(h.HidP_GetUsageValue, c.c_long, c.c_int, w.USHORT, w.USHORT, w.USHORT, c.POINTER(w.ULONG), c.c_void_p,
                    c.c_void_p, w.ULONG)
            declare(h.HidD_GetProductString, c.c_ubyte, w.HANDLE, c.c_void_p, w.ULONG)
        except (OSError, AttributeError):
            self.hid = None

        class DEVPROPKEY(c.Structure):
            _fields_ = [("Data1", w.ULONG), ("Data2", w.USHORT), ("Data3", w.USHORT), ("Data4", c.c_ubyte * 8), ("pid", w.ULONG)]

        self.DEVPROPKEY = DEVPROPKEY
        try:
            self.cfgmgr = c.WinDLL("cfgmgr32")
            m = self.cfgmgr
            declare(m.CM_Locate_DevNodeW, w.DWORD, c.POINTER(w.DWORD), w.LPCWSTR, w.ULONG)
            declare(m.CM_Get_Parent, w.DWORD, c.POINTER(w.DWORD), w.DWORD, w.ULONG)
            declare(m.CM_Get_DevNode_PropertyW, w.DWORD, w.DWORD, c.POINTER(DEVPROPKEY), c.POINTER(w.ULONG), c.c_void_p, c.POINTER(w.ULONG), w.ULONG)
        except (OSError, AttributeError):
            self.cfgmgr = None
        declare(g.CreateSolidBrush, w.HANDLE, w.DWORD)
        declare(g.DeleteObject, w.BOOL, w.HANDLE)
        try:
            declare(u.GetDpiForWindow, w.UINT, w.HWND)
            self._window_dpi = u.GetDpiForWindow
        except AttributeError:      # before Windows 10 1607
            self._window_dpi = None
        try:
            self.dwmapi = c.WinDLL("dwmapi")
            declare(self.dwmapi.DwmGetWindowAttribute, c.c_long, w.HWND, w.DWORD, c.c_void_p, w.DWORD)
        except (OSError, AttributeError):
            self.dwmapi = None
        try:
            declare(u.SetThreadDpiAwarenessContext, c.c_void_p, c.c_void_p)
            self._dpi = u.SetThreadDpiAwarenessContext
        except AttributeError:      # before Windows 10 1607
            self._dpi = None
        try:
            self.rstrtmgr = c.WinDLL("rstrtmgr", use_last_error=True)
            r = self.rstrtmgr
            declare(r.RmStartSession, w.DWORD, c.POINTER(w.DWORD), w.DWORD, w.LPWSTR)
            declare(r.RmEndSession, w.DWORD, w.DWORD)
            declare(r.RmRegisterResources, w.DWORD, w.DWORD, w.UINT, c.POINTER(w.LPCWSTR), w.UINT, c.c_void_p, w.UINT, c.c_void_p)
            declare(r.RmGetList, w.DWORD, w.DWORD, c.POINTER(w.UINT), c.POINTER(w.UINT), c.POINTER(RM_PROCESS_INFO), c.POINTER(w.DWORD))
        except OSError:
            self.rstrtmgr = None

    def _real_pixels(self):
        """Context manager: this thread sees every screen in its real pixels, whatever its scaling."""
        import contextlib

        @contextlib.contextmanager
        def manager():
            previous = self._dpi(self.c.c_void_p(-4)) if self._dpi else None   # per monitor, version 2
            try:
                yield
            finally:
                if previous:
                    self._dpi(self.c.c_void_p(previous))
        return manager()

    # ---- the games ---------------------------------------------------------------
    def _game_pids(self) -> List[int]:
        c, k = self.c, self.kernel32
        snapshot = k.CreateToolhelp32Snapshot(0x2, 0)
        if not snapshot or snapshot == self.w.HANDLE(-1).value:
            return []
        pids = []
        try:
            entry = self.PROCESSENTRY32W()
            entry.dwSize = c.sizeof(entry)
            more = k.Process32FirstW(snapshot, c.byref(entry))
            while more:
                if entry.szExeFile.lower() == GAME_EXE:
                    pids.append(int(entry.th32ProcessID))
                more = k.Process32NextW(snapshot, c.byref(entry))
        finally:
            k.CloseHandle(snapshot)
        return pids

    def _started(self, pid: int) -> float:
        c, k, w = self.c, self.kernel32, self.w
        handle = k.OpenProcess(0x1000, False, pid)
        if not handle:
            return 0.0
        try:
            times = [w.FILETIME() for _ in range(4)]
            if not k.GetProcessTimes(handle, *[c.byref(t) for t in times]):
                return 0.0
            ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            return ticks / 10_000_000 - 11644473600
        finally:
            k.CloseHandle(handle)

    def games(self) -> List[Dict[str, Any]]:
        """[{window, pid, started}] - each game's main window (visible, without an owner)."""
        c, u, w = self.c, self.user32, self.w
        pids = set(self._game_pids())
        if not pids:
            return []
        found: Dict[int, Tuple[int, bool]] = {}

        def each(window, _):
            pid = w.DWORD()
            u.GetWindowThreadProcessId(window, c.byref(pid))
            if pid.value in pids and u.IsWindowVisible(window) and not u.GetWindow(window, 4):
                title = c.create_unicode_buffer(128)
                u.GetWindowTextW(window, title, 128)
                elite = title.value.startswith("Elite")
                if pid.value not in found or (elite and not found[pid.value][1]):
                    found[pid.value] = (int(window), elite)
            return True

        u.EnumWindows(self.ENUMWINDOWS(each), 0)
        return [{"window": window, "pid": pid, "started": self._started(pid)} for pid, (window, _) in found.items()]

    # ---- who runs a game ---------------------------------------------------------
    def owner(self, pid: int) -> Tuple[str, str]:
        """(SID, user name) of the Windows user that runs a process; ('', '') if Windows does not say."""
        if pid in self._owners:
            return self._owners[pid]
        for how in (self._owner_by_token, self._owner_by_question):
            try:
                sid, user = how(pid)
            except Exception as exc:
                logger.debug("%s failed for process %s: %s", how.__name__, pid, exc)
                sid, user = "", ""
            if sid:
                logger.info("Windows named the user of process %s (%s)", pid, how.__name__)
                if len(self._owners) > 200:
                    self._owners.clear()
                self._owners[pid] = (sid, user)
                return sid, user
        return "", ""

    def _owner_by_token(self, pid: int) -> Tuple[str, str]:
        c, k, a, w = self.c, self.kernel32, self.advapi32, self.w
        process = k.OpenProcess(0x1000, False, pid)
        if not process:
            return "", ""
        token = w.HANDLE()
        try:
            if not a.OpenProcessToken(process, 0x8, c.byref(token)):
                return "", ""
            needed = w.DWORD()
            a.GetTokenInformation(token, 1, None, 0, c.byref(needed))
            buffer = c.create_string_buffer(needed.value or 256)
            if not a.GetTokenInformation(token, 1, buffer, len(buffer), c.byref(needed)):
                return "", ""
            sid = c.cast(buffer, c.POINTER(c.c_void_p))[0]
            text = w.LPWSTR()
            if not a.ConvertSidToStringSidW(sid, c.byref(text)):
                return "", ""
            sid_text = text.value or ""
            k.LocalFree(c.cast(text, w.HANDLE))
            name, domain = c.create_unicode_buffer(260), c.create_unicode_buffer(260)
            name_size, domain_size, use = w.DWORD(260), w.DWORD(260), c.c_int()
            user = name.value if a.LookupAccountSidW(None, sid, name, c.byref(name_size), domain, c.byref(domain_size), c.byref(use)) else ""
            return sid_text, user
        finally:
            if token:
                k.CloseHandle(token)
            k.CloseHandle(process)

    def _owner_by_question(self, pid: int) -> Tuple[str, str]:
        """Asks Windows' own management service (WMI), which answers a normal user."""
        script = ("$p = Get-CimInstance Win32_Process -Filter 'ProcessId=%d'; if ($p) { "
                  "$s = Invoke-CimMethod -InputObject $p -MethodName GetOwnerSid; $o = Invoke-CimMethod -InputObject $p -MethodName GetOwner; "
                  "[Console]::Out.Write($s.Sid + '|' + $o.User) }") % int(pid)
        with _default_dll_search():
            done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        sid, _, user = done.stdout.decode("utf-8", errors="ignore").strip().partition("|")
        return (sid, user) if sid.startswith("S-1-") else ("", "")

    def profile_dir(self, sid: str, user: str) -> str:
        """The folder of a Windows user's profile, such as C:\\Users\\name."""
        if sid:
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList" + "\\" + sid) as key:
                    return os.path.expandvars(str(winreg.QueryValueEx(key, "ProfileImagePath")[0]))
            except Exception as exc:
                logger.debug("No profile folder for %s in the registry: %s", sid, exc)
        if user:
            return os.path.join(os.path.dirname(os.path.expanduser("~")), user)
        return ""

    def files_open_by(self, path: str) -> List[int]:
        """The processes that have a file open (Windows' Restart Manager)."""
        c, w, r = self.c, self.w, self.rstrtmgr
        if r is None:
            return []
        session, key = w.DWORD(), c.create_unicode_buffer(64)
        if r.RmStartSession(c.byref(session), 0, key):
            return []
        try:
            files = (w.LPCWSTR * 1)(path)
            if r.RmRegisterResources(session, 1, files, 0, None, 0, None):
                return []
            needed, count, reasons = w.UINT(0), w.UINT(0), w.DWORD(0)
            result = r.RmGetList(session, c.byref(needed), c.byref(count), None, c.byref(reasons))
            if result != 234 or not needed.value:      # 234: there is a list, and it needs room
                return []
            info = (self.RM_PROCESS_INFO * needed.value)()
            count = w.UINT(needed.value)
            if r.RmGetList(session, c.byref(needed), c.byref(count), info, c.byref(reasons)):
                return []
            return [int(info[i].Process.dwProcessId) for i in range(count.value)]
        finally:
            r.RmEndSession(session)

    # ---- screens and windows -----------------------------------------------------
    def _monitor(self, handle) -> Optional[Dict[str, Any]]:
        info = self.MONITORINFOEXW()
        info.cbSize = self.c.sizeof(info)
        if not self.user32.GetMonitorInfoW(handle, self.c.byref(info)):
            return None
        m = info.rcMonitor
        return {"device": info.szDevice, "x": m.left, "y": m.top, "w": m.right - m.left, "h": m.bottom - m.top, "primary": bool(info.dwFlags & 1)}

    def screens(self) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []

        def each(handle, _dc, _rect, _):
            screen = self._monitor(handle)
            if screen:
                found.append(screen)
            return True

        with self._real_pixels():
            self.user32.EnumDisplayMonitors(None, None, self.ENUMMONITORS(each), 0)
        return found

    def place(self, window: int) -> Dict[str, Any]:
        """{x, y, w, h, maximized, minimized, screen} of a window; {} if it is gone."""
        c, u = self.c, self.user32
        with self._real_pixels():
            rect = self.w.RECT()
            if not u.IsWindow(window) or not u.GetWindowRect(window, c.byref(rect)):
                return {}
            screen = self._monitor(u.MonitorFromWindow(window, 2))
            return {"x": rect.left, "y": rect.top, "w": rect.right - rect.left, "h": rect.bottom - rect.top,
                    "maximized": bool(u.IsZoomed(window)), "minimized": bool(u.IsIconic(window)), "screen": screen["device"] if screen else ""}

    def move(self, window: int, x: int, y: int, w: int, h: int, maximized: bool, screen: str) -> bool:
        """Puts a window to a place without giving it the focus. False if Windows refused.

        A maximized window is put onto its screen (named by `screen`) and maximized there.
        """
        u = self.user32
        flags = 0x0004 | 0x0010 | 0x0200          # keep its order, do not activate, leave its owner's order
        with self._real_pixels():
            if not u.IsWindow(window) or u.IsIconic(window):
                return False
            if u.IsZoomed(window):
                if maximized and self.place(window).get("screen") == screen:
                    return True
                u.ShowWindow(window, 4)             # back to a normal window, without activating it
            if maximized:
                target = next((s for s in self.screens() if s["device"] == screen), None)
                if target is None:
                    return False
                ok = bool(u.SetWindowPos(window, None, target["x"] + 40, target["y"] + 40, 0, 0, flags | 0x0001))   # size untouched
                u.ShowWindow(window, 3)
                return ok
            return bool(u.SetWindowPos(window, None, x, y, w, h, flags))

    def foreground(self) -> int:
        return int(self.user32.GetForegroundWindow() or 0)

    def bring_to_front(self, window: int) -> bool:
        return self.activate(window)

    def activate(self, window: int) -> bool:
        """Gives a window the focus; a minimized one is put back first."""
        u = self.user32
        if not u.IsWindow(window):
            return False
        if u.IsIconic(window):
            u.ShowWindowAsync(window, 9)
        if u.SetForegroundWindow(window):
            return True
        u.SwitchToThisWindow(window, True)
        return self.foreground() == window

    def release_cursor(self) -> None:
        """Frees the mouse from the game: the focus goes to the desktop, the game stays where it is."""
        u = self.user32
        u.ClipCursor(None)
        desktop = u.GetShellWindow()
        if desktop and not u.SetForegroundWindow(desktop):
            u.SwitchToThisWindow(desktop, False)
        u.ClipCursor(None)

    # ---- a controller's name ---------------------------------------------------------
    def _property_key(self, guid: str, number: int):
        parts = guid.split("-")
        key = self.DEVPROPKEY()
        key.Data1, key.Data2, key.Data3 = int(parts[0], 16), int(parts[1], 16), int(parts[2], 16)
        rest = bytes.fromhex(parts[3] + parts[4])
        for index in range(8):
            key.Data4[index] = rest[index]
        key.pid = number
        return key

    def _node_text(self, node: int, key) -> str:
        """A text Windows keeps about a device in its device tree; '' if it has none."""
        c, w, m = self.c, self.w, self.cfgmgr
        kind, size = w.ULONG(0), w.ULONG(0)
        m.CM_Get_DevNode_PropertyW(node, c.byref(key), c.byref(kind), None, c.byref(size), 0)
        if not size.value or size.value > 4096:
            return ""
        buffer = c.create_unicode_buffer(size.value // 2 + 1)
        if m.CM_Get_DevNode_PropertyW(node, c.byref(key), c.byref(kind), buffer, c.byref(size), 0) or kind.value != 18:   # 18: a text
            return ""
        return buffer.value.strip()

    def device_names(self, path: str) -> List[str]:
        """What Windows calls a controller: the name the device reported on its bus and its friendly name,
        for the device itself and the three devices it hangs on, nearest first."""
        if self.cfgmgr is None:
            return []
        c, w, m = self.c, self.w, self.cfgmgr
        reported = self._property_key("540b947e-8b40-45bc-a8a2-6a0b894cbda2", 4)
        friendly = self._property_key("a45c254e-df1c-4efd-8020-67d146a850e0", 14)
        node = w.DWORD(0)
        if m.CM_Locate_DevNodeW(c.byref(node), instance_id(path), 0):
            return []
        names: List[str] = []
        for _ in range(4):
            for key in (reported, friendly):
                text = self._node_text(node.value, key)
                if text:
                    names.append(text)
            parent = w.DWORD(0)
            if m.CM_Get_Parent(c.byref(parent), node.value, 0):
                break
            node = parent
        return names

    def joystick_name(self, vid: int, pid: int) -> str:
        """The name the registry keeps for a make and model of joystick; '' if it has none."""
        try:
            import winreg
        except ImportError:
            return ""
        where = r"System\CurrentControlSet\Control\MediaProperties\PrivateProperties\Joystick\OEM\VID_%04X&PID_%04X" % (vid, pid)
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, where) as key:
                    name = str(winreg.QueryValueEx(key, "OEMName")[0]).strip()
                if name:
                    return name
            except OSError:
                continue
        return ""

    # ---- the thread that listens for keys and draws the frame ---------------------
    def run_desk(self, helper: Any, stop: threading.Event) -> None:
        """Runs until `stop` is set: keeps the keys of `helper.key_plan()` registered with Windows, tells the helper
        when one is pressed, and keeps a frame around the game window that has the focus (`helper.frame_for`).

        Windows sends a key press only to the thread that asked for the key, and a window's messages only to the
        thread that made it, so all of this lives on one thread with its own message loop.
        """
        c, w, u = self.c, self.w, self.user32
        if self._dpi:
            self._dpi(c.c_void_p(-4))               # this thread, and the windows it makes, count in real pixels
        frame = _Frame(self)
        pads = _Pads(self)
        pads.on_name = helper.pad_named
        listening: List[int] = []
        mouse: List[Tuple[int, Dict[str, Any]]] = []
        controller: List[Tuple[int, Dict[str, Any]]] = []
        held: Dict[int, bool] = {}
        version = 0
        message = w.MSG()

        def pressed(number: int) -> None:
            try:
                helper.key_pressed(number)
            except Exception:
                logger.warning("A bind could not be handled", exc_info=True)

        try:
            while not stop.is_set():
                now_version, plan = helper.key_plan()
                if now_version != version:
                    for number in listening:
                        u.UnregisterHotKey(None, number)
                    listening, refused, mouse, controller = [], [], [], []
                    for number, bind in plan:
                        kind = bind.get("kind") or "key"
                        if kind == "mouse":
                            mouse.append((number, bind))
                        elif kind == "pad":
                            controller.append((number, bind))
                        elif u.RegisterHotKey(None, number, bind["mods"] | 0x4000, bind["vk"]):    # 0x4000: no repeats while held
                            listening.append(number)
                        else:
                            refused.append(bind["text"])
                    held = {}
                    version = now_version
                    helper.keys_listening(version, refused)
                capturing = helper.capturing()
                try:
                    pads.want(bool(controller) or capturing)
                except Exception:
                    logger.debug("The controllers could not be watched", exc_info=True)
                u.MsgWaitForMultipleObjectsEx(0, None, POLL_MS, 0x04FF, 0x0004)
                while u.PeekMessageW(c.byref(message), None, 0, 0, 1):
                    if message.message == 0x0312:                                   # a registered key was pressed
                        pressed(int(message.wParam))
                        continue
                    if message.message == 0x00FF:                                   # a controller reports
                        try:
                            for device, what in pads.read(message.lParam):
                                if helper.capturing():
                                    helper.capture(pad_bind(device, what))
                                else:
                                    for number, bind in controller:
                                        if pad_fits(bind, device, what, pads.twins(device)):
                                            pressed(number)
                        except Exception:
                            logger.debug("A controller report could not be read", exc_info=True)
                    elif message.message == 0x00FE:                                 # a controller came or went
                        pads.forget()
                    u.TranslateMessage(c.byref(message))
                    u.DispatchMessageW(c.byref(message))
                if mouse:
                    mods = self._mods_now()
                    for button in {bind["vk"] for _, bind in mouse}:
                        down = bool(u.GetAsyncKeyState(button) & 0x8000)
                        if down and held.get(button) is False:
                            for number, bind in mouse:
                                if bind["vk"] == button and bind["mods"] == mods:
                                    pressed(number)
                        held[button] = down
                try:
                    frame.follow(helper)
                except Exception:
                    logger.debug("The frame could not be drawn", exc_info=True)
        finally:
            for number in listening:
                u.UnregisterHotKey(None, number)
            pads.close()
            frame.close()

    def _mods_now(self) -> int:
        """The modifier keys held right now: 1 Alt + 2 Ctrl + 4 Shift + 8 Windows key."""
        u = self.user32
        down = lambda key: bool(u.GetAsyncKeyState(key) & 0x8000)
        return (1 if down(0x12) else 0) | (2 if down(0x11) else 0) | (4 if down(0x10) else 0) | (8 if down(0x5B) or down(0x5C) else 0)


_KEEP: List[Any] = sys.__dict__.setdefault("_windowhelper_keep", [])   # window procedures Windows may still call


class _Pads:
    """Watches joysticks, gamepads and other game controllers: every button and the hat switch of each.

    Windows sends their reports (raw input) to a hidden window of the desk thread, also while a game has the
    focus. Only switched on while a controller bind exists or the page waits for a bind.
    """

    USAGES = (4, 5, 8)      # joystick, gamepad, multi-axis controller

    def __init__(self, system: WindowsSystem) -> None:
        self.system = system
        self.window = None
        self.on = False
        self.class_name = "WindowHelperPads%d_%d" % (os.getpid(), int(time.time() * 1000) % 100000000)
        self.registered = False
        self.devices: Dict[int, Optional[Dict[str, Any]]] = {}     # Windows' handle of a device -> what is known of it
        self.on_name = None                                        # told (vid, pid, name) when a device's name is found
        self.before: Dict[int, Tuple[frozenset, Optional[int]]] = {}

    def want(self, on: bool) -> None:
        if on == self.on or self.system.hid is None:
            return
        system = self.system
        c, u, k = system.c, system.user32, system.kernel32
        if on and self.window is None:
            instance = k.GetModuleHandleW(None)
            if not self.registered:
                procedure = system.WNDPROC(lambda window, message, wparam, lparam: u.DefWindowProcW(window, message, wparam, lparam))
                _KEEP.append(procedure)
                window_class = system.WNDCLASSW()
                window_class.lpfnWndProc = procedure
                window_class.hInstance = instance
                window_class.lpszClassName = self.class_name
                if not u.RegisterClassW(c.byref(window_class)):
                    return
                self.registered = True
            self.window = u.CreateWindowExW(0, self.class_name, "", 0, 0, 0, 0, 0, system.w.HWND(-3), None, instance, None)   # -3: a window for messages only
            if not self.window:
                self.window = None
                return
        ask = (system.RAWINPUTDEVICE * len(self.USAGES))()
        for entry, usage in zip(ask, self.USAGES):
            entry.usUsagePage, entry.usUsage = 1, usage
            entry.dwFlags = (0x0100 | 0x2000) if on else 0x0001      # also in the background, and tell of devices coming and going / stop
            entry.hwndTarget = self.window if on else None
        if u.RegisterRawInputDevices(ask, len(self.USAGES), c.sizeof(system.RAWINPUTDEVICE)):
            self.on = on
            self.before = {}
            logger.info("Watching the controllers: %s", "on" if on else "off")

    def forget(self) -> None:
        self.devices, self.before = {}, {}

    def twins(self, device: Dict[str, Any]) -> int:
        """How many connected devices of this make and model are known."""
        return sum(1 for d in self.devices.values() if d and (d["vid"], d["pid"]) == (device["vid"], device["pid"]))

    def _device(self, handle: int) -> Optional[Dict[str, Any]]:
        if handle in self.devices:
            return self.devices[handle]
        system = self.system
        c, w, u, h, k = system.c, system.w, system.user32, system.hid, system.kernel32
        device: Optional[Dict[str, Any]] = None
        try:
            info = system.RID_DEVICE_INFO_HID()
            info.cbSize = c.sizeof(info)
            size = w.UINT(c.sizeof(info))
            if u.GetRawInputDeviceInfoW(handle, 0x2000000B, c.byref(info), c.byref(size)) in (0, 0xFFFFFFFF) or info.dwType != 2:
                raise OSError("no device information")
            size = w.UINT(0)
            u.GetRawInputDeviceInfoW(handle, 0x20000007, None, c.byref(size))
            path = c.create_unicode_buffer(size.value + 1)
            u.GetRawInputDeviceInfoW(handle, 0x20000007, path, c.byref(size))
            size = w.UINT(0)
            u.GetRawInputDeviceInfoW(handle, 0x20000005, None, c.byref(size))
            if not size.value:
                raise OSError("no report description")
            parsed = c.create_string_buffer(size.value)
            if u.GetRawInputDeviceInfoW(handle, 0x20000005, parsed, c.byref(size)) in (0, 0xFFFFFFFF):
                raise OSError("no report description")
            caps = system.HIDP_CAPS()
            if h.HidP_GetCaps(parsed, c.byref(caps)) != 0x00110000:
                raise OSError("no capabilities")
            hat = None
            count = w.USHORT(caps.NumberInputValueCaps)
            if count.value:
                values = (system.HIDP_VALUE_CAPS * count.value)()
                if h.HidP_GetValueCaps(0, values, c.byref(count), parsed) == 0x00110000:
                    for value in values[:count.value]:
                        if value.UsagePage == 1 and value.UsageMin <= 0x39 <= max(value.UsageMin, value.UsageMax if value.IsRange else value.UsageMin):
                            hat = (int(value.LogicalMin), int(value.LogicalMax))
                            break
            name = ""
            file = k.CreateFileW(path.value, 0, 0x1 | 0x2, None, 3, 0, None)
            if file and file != w.HANDLE(-1).value:
                try:
                    text = c.create_unicode_buffer(128)
                    if h.HidD_GetProductString(file, text, c.sizeof(text)):
                        name = text.value.strip()
                finally:
                    k.CloseHandle(file)
            vid, pid = int(info.dwVendorId) & 0xFFFF, int(info.dwProductId) & 0xFFFF
            told, registry = [name], ""
            try:
                told += system.device_names(path.value)
                registry = system.joystick_name(vid, pid)
            except Exception as exc:
                logger.debug("Windows' names of a controller could not be read: %s", exc)
            logger.info("Controller %04X:%04X is called %s; in the registry: %s", vid, pid, [n for n in told if n] or "nothing", registry or "nothing")
            name = pick_name(told, registry)
            device = {"vid": vid, "pid": pid, "path": path.value, "name": name, "parsed": parsed, "hat": hat}
            logger.info("Controller found: %s (%04X:%04X)", name or "no name", vid, pid)
            if name and self.on_name:
                try:
                    self.on_name(vid, pid, name)
                except Exception:
                    logger.debug("A controller's name could not be handed on", exc_info=True)
        except Exception as exc:
            logger.debug("A controller could not be read: %s", exc)
        self.devices[handle] = device
        return device

    def read(self, raw_input) -> List[Tuple[Dict[str, Any], Tuple[str, int]]]:
        """The presses in one message of Windows: [(device, ("button", 7)), ...]."""
        system = self.system
        c, w, u, h = system.c, system.w, system.user32, system.hid
        header = c.sizeof(system.RAWINPUTHEADER)
        size = w.UINT(0)
        u.GetRawInputData(raw_input, 0x10000003, None, c.byref(size), header)
        if size.value < header + 8:
            return []
        data = c.create_string_buffer(size.value)
        if u.GetRawInputData(raw_input, 0x10000003, data, c.byref(size), header) != size.value:
            return []
        head = system.RAWINPUTHEADER.from_buffer(data)
        if head.dwType != 2 or not head.hDevice:      # 2: neither mouse nor keyboard
            return []
        device = self._device(int(head.hDevice))
        if not device:
            return []
        each, count = w.DWORD.from_buffer(data, header).value, w.DWORD.from_buffer(data, header + 4).value
        if not each or header + 8 + each * count > size.value:
            return []
        presses: List[Tuple[Dict[str, Any], Tuple[str, int]]] = []
        for index in range(count):
            report = (c.c_char * each).from_buffer(data, header + 8 + index * each)
            length = w.ULONG(256)
            usages = (w.USHORT * 256)()
            if h.HidP_GetUsages(0, 9, 0, usages, c.byref(length), device["parsed"], report, each) != 0x00110000:
                continue                              # a report without buttons (a device may send several kinds)
            buttons = frozenset(int(usages[i]) for i in range(length.value))
            hat = None
            if device["hat"]:
                value = w.ULONG(0)
                if h.HidP_GetUsageValue(0, 1, 0, 0x39, c.byref(value), device["parsed"], report, each) == 0x00110000:
                    hat = hat_direction(int(value.value), device["hat"][0], device["hat"][1])
            handle = int(head.hDevice)
            now = (buttons, hat)
            presses.extend((device, what) for what in new_presses(self.before.get(handle), now))
            self.before[handle] = now
        return presses

    def close(self) -> None:
        system = self.system
        try:
            self.want(False)
        except Exception:
            pass
        if self.window:
            system.user32.DestroyWindow(self.window)
            self.window = None
        if self.registered:
            system.user32.UnregisterClassW(self.class_name, system.kernel32.GetModuleHandleW(None))
            self.registered = False


class _Frame:
    """Four thin windows on top of everything, around the game window that has the focus.

    They never take the focus and let every click through. Made and moved only by the desk thread.
    """

    def __init__(self, system: WindowsSystem) -> None:
        self.system = system
        self.edges: List[int] = []
        self.brush = None
        self.colour = ""
        self.shown: Optional[Tuple[Any, ...]] = None
        self.class_name = "WindowHelperEdge%d_%d" % (os.getpid(), int(time.time() * 1000) % 100000000)
        self.registered = False

    def _procedure(self):
        system = self.system
        c, w, u = system.c, system.w, system.user32

        def procedure(window, message, wparam, lparam):
            try:
                if message == 0x0084:             # where is the mouse: nowhere on us
                    return -1
                if message == 0x0021:             # a click: never activate
                    return 3
                if message == 0x0014 and self.brush:     # paint the background
                    rect = w.RECT()
                    u.GetClientRect(window, c.byref(rect))
                    u.FillRect(wparam, c.byref(rect), self.brush)
                    return 1
            except Exception:
                pass
            return u.DefWindowProcW(window, message, wparam, lparam)

        return system.WNDPROC(procedure)

    def _make(self) -> bool:
        system = self.system
        c, u, k = system.c, system.user32, system.kernel32
        instance = k.GetModuleHandleW(None)
        if not self.registered:
            procedure = self._procedure()
            _KEEP.append(procedure)
            window_class = system.WNDCLASSW()
            window_class.lpfnWndProc = procedure
            window_class.hInstance = instance
            window_class.lpszClassName = self.class_name
            if not u.RegisterClassW(c.byref(window_class)):
                return False
            self.registered = True
        style = 0x00000008 | 0x00000020 | 0x00000080 | 0x00080000 | 0x08000000    # on top, click-through, no taskbar, layered, never active
        for _ in range(4):
            edge = u.CreateWindowExW(style, self.class_name, "", 0x80000000, 0, 0, 0, 0, None, None, instance, None)
            if not edge:
                return False
            u.SetLayeredWindowAttributes(edge, 0, 255, 0x2)
            self.edges.append(int(edge))
        return True

    def _bounds(self, window: int) -> Optional[Tuple[int, int, int, int]]:
        system = self.system
        c, w, u = system.c, system.w, system.user32
        rect = w.RECT()
        if not (system.dwmapi and system.dwmapi.DwmGetWindowAttribute(window, 9, c.byref(rect), c.sizeof(rect)) == 0):
            if not u.GetWindowRect(window, c.byref(rect)):      # 9: the window as it is seen, without its invisible rim
                return None
        if rect.right <= rect.left or rect.bottom <= rect.top:
            return None
        return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top

    def follow(self, helper: Any) -> None:
        system = self.system
        u, g = system.user32, system.gdi32
        window = system.foreground()
        wanted = helper.frame_for(window) if window else None
        bounds = self._bounds(window) if wanted and u.IsWindow(window) and not u.IsIconic(window) else None
        if not wanted or not bounds:
            self.hide()
            return
        colour, thickness = wanted
        dpi = (system._window_dpi(window) if system._window_dpi else 0) or 96
        t = max(1, round(thickness * dpi / 96))
        now = (bounds, colour, t)
        if now == self.shown:
            return
        if not self.edges and not self._make():
            return
        if colour != self.colour:
            if self.brush:
                g.DeleteObject(self.brush)
            red, green, blue = int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)
            self.brush = g.CreateSolidBrush(red | (green << 8) | (blue << 16))
            self.colour = colour
            for edge in self.edges:
                u.InvalidateRect(edge, None, True)
        x, y, wide, high = bounds
        places = ((x, y, wide, t), (x, y + high - t, wide, t), (x, y, t, high), (x + wide - t, y, t, high))
        for edge, (ex, ey, ew, eh) in zip(self.edges, places):
            u.SetWindowPos(edge, system.w.HWND(-1), ex, ey, ew, eh, 0x0010 | 0x0040)     # topmost; not activated, shown
        self.shown = now

    def hide(self) -> None:
        if self.shown is not None:
            for edge in self.edges:
                self.system.user32.ShowWindow(edge, 0)
            self.shown = None

    def close(self) -> None:
        system = self.system
        for edge in self.edges:
            system.user32.DestroyWindow(edge)
        self.edges = []
        if self.brush:
            system.gdi32.DeleteObject(self.brush)
            self.brush = None
        if self.registered:
            system.user32.UnregisterClassW(self.class_name, system.kernel32.GetModuleHandleW(None))
            self.registered = False


# =============================================================================
# 3. The page
# =============================================================================

TAB_TITLE = "WindowHelper"

TAB_HTML = r"""<div id="tab-wh">
  <div class="toolbar">
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
      <span style="font-size:13px;font-weight:700;">WindowHelper</span>
      <span class="card-sub">v%VERSION%</span>
    </div>
    <span class="card-sub" id="wh-count"></span>
  </div>
  <div class="wh-cols">
    <div class="dispatch-panel wh-pane">
      <div class="dispatch-panel-hdr">
        <span class="dispatch-panel-title">Game windows</span>
        <div class="wh-buttons">
          <button type="button" class="btn btn-sm" id="wh-save-all">Save positions</button>
          <button type="button" class="btn btn-sm" id="wh-apply-all">Apply positions</button>
        </div>
      </div>
      <div class="wh-list wh-windows" id="wh-windows"></div>
    </div>
    <div class="dispatch-panel wh-pane">
      <div class="dispatch-panel-hdr">
        <span class="dispatch-panel-title">Cycle groups</span>
        <div class="wh-buttons"><button type="button" class="btn btn-sm" id="wh-add-group">Add group</button></div>
      </div>
      <div class="wh-list wh-groups" id="wh-groups"></div>
    </div>
  </div>
  <div class="dispatch-panel wh-settings">
    <div class="dispatch-panel-hdr"><span class="dispatch-panel-title">Settings</span></div>
    <div class="wh-setgrid">
      <div class="wh-set">
        <span class="wh-set-title">Positions</span>
        <label class="wh-check"><input type="checkbox" id="wh-auto-apply" data-setting="auto_apply" /> Apply saved positions automatically</label>
      </div>
      <div class="wh-set">
        <span class="wh-set-title">Edge highlight</span>
        <label class="wh-check"><input type="checkbox" id="wh-highlight" data-setting="highlight" /> Highlight the active game window</label>
        <div class="wh-field"><span>Colour</span><button type="button" class="wh-swatch wh-swatch-btn" id="wh-colour"></button>
          <span style="margin-left:14px">Thickness</span><input type="number" class="wh-box wh-number" id="wh-thickness" min="1" max="20" step="1" /><span class="card-sub">px</span></div>
      </div>
      <div class="wh-set">
        <span class="wh-set-title">Cursor</span>
        <div class="wh-field"><span>Cursor release key</span><span class="wh-keybox" id="wh-release-key" data-key="release"></span></div>
        <span class="card-sub">Frees the mouse from the game. A cycle key switches back.</span>
      </div>
    </div>
  </div>
</div>
<div id="wh-group-modal" class="modal-backdrop wh-modal">
  <div class="modal">
    <h3 id="wh-group-title">Add group</h3>
    <div class="modal-field"><label for="wh-group-name">Name</label><input type="text" id="wh-group-name" autocomplete="off" /></div>
    <div class="modal-field"><label>Commanders, in the order of the cycle (drag to sort)</label><div class="wh-members" id="wh-group-members"></div></div>
    <div class="wh-keysrow">
      <div class="modal-field"><label>Forward key</label><span class="wh-keybox" id="wh-group-forward" data-key="forward"></span></div>
      <div class="modal-field"><label>Backward key</label><span class="wh-keybox" id="wh-group-backward" data-key="backward"></span></div>
    </div>
    <div class="modal-actions">
      <button type="button" class="btn" id="wh-group-delete" style="margin-right:auto">Delete group</button>
      <button type="button" class="btn" data-close>Cancel</button>
      <button type="button" class="btn wh-okbtn" id="wh-group-save">Save</button>
    </div>
  </div>
</div>
<div id="wh-colour-modal" class="modal-backdrop wh-modal">
  <div class="modal" style="width:400px">
    <h3 id="wh-colour-title"></h3>
    <label class="wh-check" id="wh-own-colour-line"><input type="checkbox" id="wh-own-colour" /> Own highlight colour</label>
    <div class="wh-palette" id="wh-palette"><input type="text" class="wh-box wh-code" id="wh-colour-code" maxlength="7" autocomplete="off" spellcheck="false" /></div>
    <label class="wh-check" id="wh-own-thickness-line"><input type="checkbox" id="wh-own-thickness" /> Own thickness</label>
    <div class="wh-field" id="wh-own-thickness-field"><input type="number" class="wh-box wh-number" id="wh-own-thickness-value" min="1" max="20" step="1" /><span class="card-sub">px</span></div>
    <div class="modal-actions">
      <button type="button" class="btn" data-close>Cancel</button>
      <button type="button" class="btn wh-okbtn" id="wh-colour-save">Save</button>
    </div>
  </div>
</div>
<div id="wh-confirm-modal" class="modal-backdrop wh-modal">
  <div class="modal" style="width:380px">
    <h3 id="wh-confirm-title"></h3>
    <div class="card-sub" id="wh-confirm-text"></div>
    <div class="modal-actions">
      <button type="button" class="btn" data-close>Cancel</button>
      <button type="button" class="btn wh-okbtn" id="wh-confirm-ok"></button>
    </div>
  </div>
</div>
<div id="edl-toast-container"></div>
"""

TAB_CSS = r""":where(:root) { --fg-ok: #34d399; --fg-warn: #f59e0b; --fg-danger: #f87171; --accent-fg: color-mix(in srgb, var(--accent) 12%, #000); }
:root { color-scheme: dark; }
/* See-through, so the app's own background runs on behind the tab without a seam. */
html, body { height: 100%; overflow: hidden; background: transparent; }
body { padding: 0; font-family: "Segoe UI", Arial, sans-serif; }
* { box-sizing: border-box; }
#tab-wh { display: flex; flex-direction: column; height: 100vh; min-height: 0; }
/* The app's own parts the tab uses, as in EDLogistics 2.5.6. */
.toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px; flex-wrap: wrap; }
.btn { background: var(--bg-btn); color: var(--fg-primary); border: 1px solid var(--border); border-radius: 6px; padding: 6px 12px; font-size: 12px; font-weight: 600; cursor: pointer; }
.btn:hover { background: var(--bg-btn-hover); }
.btn:disabled { opacity: 0.5; cursor: default; }
.btn:disabled:hover { background: var(--bg-btn); }
.btn-sm { padding: 3px 8px; font-size: 11px; }
.dispatch-panel { background: var(--bg-panel); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; }
.dispatch-panel-hdr { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; border-bottom: 1px solid var(--border); padding-bottom: 6px; min-height: 31px; }
.dispatch-panel-title { font-size: 13px; font-weight: 700; color: var(--fg-primary); }
.dispatch-carrier-card { background: var(--bg-card); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; display: flex; flex-direction: column; gap: 6px; }
.dispatch-badge { display: inline-flex; align-items: center; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 700; border: 1px solid var(--border); text-transform: uppercase; }
.dispatch-badge.star-primary { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 40%, var(--border)); background: color-mix(in srgb, var(--accent) 10%, transparent); }
.card-sub { font-size: 12px; color: var(--fg-muted); }
.empty { padding: 24px; text-align: center; color: var(--fg-muted); font-size: 13px; }
#edl-toast-container { position: fixed; right: 16px; bottom: 16px; z-index: 900; display: flex; flex-direction: column; gap: 8px; max-width: 380px; pointer-events: none; }
.edl-toast { pointer-events: auto; background: var(--bg-panel); color: var(--fg-primary); border: 1px solid var(--border); border-left: 4px solid var(--accent); border-radius: 8px; padding: 10px 14px; font-size: 12px; line-height: 1.4; box-shadow: 0 10px 26px rgba(0, 0, 0, 0.45); }
.edl-toast.ok { border-left-color: var(--fg-ok); }
.edl-toast.warn { border-left-color: #facc15; }
.edl-toast.error { border-left-color: #f87171; }
/* Our own parts. */
#tab-wh .wh-cols { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr); grid-template-rows: minmax(0, 1fr); gap: 12px; flex: 1; min-height: 0; }
#tab-wh .wh-pane { min-width: 0; min-height: 0; }
#tab-wh .wh-buttons { display: flex; gap: 6px; flex-wrap: wrap; }
#tab-wh .wh-buttons .btn { white-space: nowrap; }
#tab-wh .wh-list { display: grid; align-content: start; gap: 8px 16px; flex: 1; min-height: 0; overflow-y: auto; padding-right: 2px; }
#tab-wh .wh-windows { grid-template-columns: auto minmax(max-content, 2fr) minmax(0, max-content) minmax(0, max-content) minmax(max-content, 1fr); }
#tab-wh .wh-windows .empty { grid-column: 1 / -1; }
#tab-wh .wh-row { display: grid; grid-template-columns: subgrid; grid-column: 1 / -1; align-items: center; padding: 6px 12px; }
#tab-wh .wh-row > * { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#tab-wh .wh-row.active { border-color: color-mix(in srgb, var(--accent) 42%, var(--border)); background: color-mix(in srgb, var(--accent) 7%, var(--bg-card)); box-shadow: inset 3px 0 0 var(--accent); }
#tab-wh .wh-row.dim > * { opacity: 0.55; }
#tab-wh .wh-name { font-size: 13px; color: var(--fg-primary); }
.wh-swatch { width: 14px; height: 14px; border-radius: 3px; border: 1px solid var(--border); overflow: visible; flex: none; }
.wh-swatch.none { background: transparent; border-style: dashed; }
#tab-wh .wh-badges { display: flex; gap: 6px; justify-self: end; overflow: visible; }
#tab-wh .wh-settings { margin-top: 12px; flex: none; }
#tab-wh .wh-setgrid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px 28px; }
#tab-wh .wh-set { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
#tab-wh .wh-set-title { font-size: 11px; font-weight: 700; letter-spacing: 0.4px; text-transform: uppercase; color: var(--fg-muted); }
.wh-check { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--fg-primary); cursor: pointer; }
.wh-field { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--fg-primary); }
.wh-box { font-family: Consolas, monospace; font-size: 12px; padding: 4px 8px; border-radius: 6px; border: 1px solid var(--border); background: var(--bg-card); min-width: 46px; text-align: center; }
#tab-wh .wh-problem { grid-column: 1 / -1; color: var(--fg-warn); font-size: 12px; padding: 4px 2px; white-space: normal; }
/* No browser focus ring; a thin accent outline where the keyboard is. */
#tab-wh button:focus, #tab-wh input:focus { outline: none; }
#tab-wh button:focus-visible, #tab-wh input:focus-visible { outline: 1px solid var(--accent); outline-offset: 1px; }
/* Our right-click menu, in the look of the application's dropdown menu. */
.wh-menu { position: fixed; z-index: 960; min-width: 200px; max-width: calc(100vw - 8px); display: flex; flex-direction: column; gap: 2px; padding: 4px;
  background: var(--bg-panel); border: 1px solid var(--border); border-radius: 8px; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.55); }
.wh-menu button { width: 100%; background: transparent; color: var(--fg-primary); border: 1px solid transparent; border-radius: 5px; padding: 5px 8px;
  font-size: 12px; font-family: inherit; text-align: left; cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex-shrink: 0; }
.wh-menu button:hover:not(:disabled), .wh-menu button:focus-visible { background: var(--bg-btn-hover); border-color: var(--border); outline: none; }
.wh-menu button:disabled { color: var(--fg-muted); opacity: 0.65; cursor: default; }
.wh-menu-line { height: 1px; background: var(--border); margin: 3px 4px; flex-shrink: 0; }
/* The app's window, as in EDLogistics 2.5.6. */
.modal-backdrop { display: none; position: fixed; inset: 0; background: rgba(0, 0, 0, 0.65); z-index: 100; align-items: center; justify-content: center; }
.modal-backdrop.open { display: flex; }
.modal { background: var(--bg-panel); border: 1px solid var(--border); border-radius: 10px; padding: 18px; width: 460px; max-width: 92vw; max-height: 96vh; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; color: var(--fg-primary); }
.modal h3 { margin: 0; font-size: 15px; }
.modal-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--fg-muted); }
.modal-field input[type="text"] { background: var(--bg-card); color: var(--fg-primary); border: 1px solid var(--border); border-radius: 6px; padding: 7px 9px; font-size: 12px; font-family: Consolas, monospace; }
.modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 4px; }
/* Groups, keys, colours. */
#tab-wh .wh-groups { grid-template-columns: auto minmax(0, 1fr) auto; }
#tab-wh .wh-groups .empty { grid-column: 1 / -1; }
#tab-wh .wh-group { grid-column: 1 / -1; display: flex; align-items: center; gap: 8px; padding: 8px 2px 0; min-width: 0; }
#tab-wh .wh-group:first-child { padding-top: 0; }
#tab-wh .wh-group .dispatch-panel-title { min-width: 4ch; flex: 0 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#tab-wh .wh-group .card-sub { white-space: nowrap; flex: none; }
#tab-wh .wh-group .wh-keys { margin-left: auto; display: flex; gap: 6px; align-items: center; flex: 0 1 auto; min-width: 0; }
.wh-key { font-family: Consolas, monospace; font-size: 11px; padding: 2px 7px; border-radius: 5px; border: 1px solid var(--border); background: var(--bg-card); color: var(--fg-primary); white-space: nowrap; min-width: 4ch; flex: 0 1 auto; overflow: hidden; text-overflow: ellipsis; }
.wh-key.refused { border-color: var(--fg-warn); color: var(--fg-warn); }
#tab-wh .wh-num { color: var(--fg-muted); font-size: 12px; width: 14px; text-align: right; overflow: visible; }
.wh-swatch-btn { cursor: pointer; padding: 0; width: 18px !important; height: 18px !important; }
.wh-number { width: 54px; min-width: 0 !important; color: var(--fg-primary); }
.wh-number::-webkit-inner-spin-button { opacity: 0.4; }
.wh-keybox { display: inline-flex; align-items: center; justify-content: space-between; gap: 10px; min-width: 150px; max-width: 100%; background: var(--bg-card); border: 1px solid var(--border); border-radius: 6px;
  padding: 6px 9px; font-family: Consolas, monospace; font-size: 12px; color: var(--fg-primary); cursor: pointer; }
.wh-keybox .wh-keytext { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.wh-keybox.listen { border-color: var(--accent); }
.wh-keybox.listen .wh-keytext, .wh-keybox.empty .wh-keytext { color: var(--fg-muted); }
.wh-keybox .wh-clear { background: none; border: none; color: var(--fg-muted); cursor: pointer; padding: 0 2px; font-size: 13px; line-height: 1; }
.wh-keybox .wh-clear:hover { color: var(--fg-primary); }
.wh-modal .wh-keybox { display: flex; }
.wh-okbtn { background: var(--accent); color: var(--accent-fg); border-color: var(--accent); }
.wh-okbtn:hover { background: var(--accent); filter: brightness(1.08); }
.wh-members { display: flex; flex-direction: column; gap: 6px; max-height: 38vh; overflow-y: auto; padding: 1px; }
.wh-member { flex-direction: row; align-items: center; gap: 8px; padding: 5px 10px; font-size: 12px; color: var(--fg-primary); cursor: grab; position: relative; }
.wh-member.off span { opacity: 0.55; }
.wh-member .wh-num { width: 12px; color: var(--fg-muted); text-align: right; }
.wh-member.dragging { opacity: 0.4; }
.wh-member.drop-before::before, .wh-member.drop-after::after { content: ""; position: absolute; left: 0; right: 0; height: 2px; background: var(--accent); }
.wh-member.drop-before::before { top: -4px; }
.wh-member.drop-after::after { bottom: -4px; }
.wh-keysrow { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.wh-palette { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.wh-palette .wh-swatch { width: 22px; height: 22px; border-radius: 5px; border: 1px solid var(--border); cursor: pointer; padding: 0; }
.wh-palette .wh-swatch.on { outline: 2px solid var(--fg-primary); outline-offset: 2px; }
.wh-code { width: 78px; margin-left: 6px; color: var(--fg-primary); }
.wh-off { opacity: 0.45; pointer-events: none; }
.wh-modal input:focus, .wh-modal button:focus { outline: none; }
.wh-modal input:focus-visible, .wh-modal button:focus-visible, .wh-keybox:focus-visible { outline: 1px solid var(--accent); outline-offset: 1px; }
.wh-field { flex-wrap: wrap; }
@media (max-width: 700px) {
  #tab-wh .wh-setgrid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  #tab-wh .wh-windows { grid-template-columns: auto minmax(max-content, 1fr) minmax(0, max-content) minmax(max-content, auto); }
  #tab-wh .wh-user { display: none; }
}
"""

TAB_JS = r"""(() => {
  const ASK_EVERY_MS = 1500;
  const PALETTE = ["#f59e0b", "#38bdf8", "#a78bfa", "#34d399", "#f87171", "#f472b6", "#facc15", "#e2e8f0"];
  let shown = "", busy = false, menu = null, state = null, updateTold = "";
  let group = null;         // the group window's content while it is open
  let colourFor = null;     // the colour window: a commander's name, or "" for all
  let listening = null;     // the key box that waits for a key or button
  let watching = null;      // while it waits: asks the plugin for a controller button
  let swallow = 0;          // until when the click that follows a captured mouse button is ignored
  let captured = false;     // a mouse button was just taken as a bind and is still held down
  let confirmDone = null;
  const $ = id => document.getElementById(id);

  function toast(message, level, stays) {
    const container = $("edl-toast-container");
    if (!container || !message) return;
    const node = el("div", "edl-toast " + (level || "ok"), String(message));
    container.appendChild(node);
    setTimeout(() => node.remove(), stays || (level === "ok" ? 4000 : 7000));
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  const windowOpen = () => !!document.querySelector(".wh-modal.open");

  // ---- the lists ---------------------------------------------------------------
  function render(next) {
    state = next;
    if (next.updated_to && next.updated_to !== updateTold) {
      updateTold = next.updated_to;
      toast("WindowHelper updated to " + next.updated_to + ". Restart EDLogistics to use it.", "ok", 10000);
    }
    const key = JSON.stringify(next);
    if (key === shown) return;
    shown = key;
    closeMenu();
    const list = $("wh-windows");
    list.textContent = "";
    if (next.problem) list.appendChild(el("div", "wh-problem", next.problem));
    const named = next.windows.filter(w => w.commander);
    if (!next.windows.length) list.appendChild(el("div", "empty", "No game window found. Start Elite Dangerous and it appears here."));
    next.windows.forEach(w => {
      const row = el("div", "dispatch-carrier-card wh-row" + (w.active ? " active" : "") + (w.commander ? "" : " dim"));
      row.dataset.id = w.id;
      row.dataset.commander = w.commander;
      row.dataset.position = w.has_position ? "1" : "";
      const swatch = el("span", "wh-swatch" + (w.commander ? "" : " none"));
      if (w.commander) swatch.style.background = w.colour;
      row.appendChild(swatch);
      row.appendChild(el("span", "wh-name", w.commander || "not logged in"));
      row.appendChild(el("span", "card-sub wh-user", w.user));
      row.appendChild(el("span", "card-sub", w.position));
      const badges = el("span", "wh-badges");
      if (w.active) badges.appendChild(el("span", "dispatch-badge star-primary", "Active"));
      row.appendChild(badges);
      list.appendChild(row);
    });
    const waiting = next.windows.length - named.length;
    $("wh-count").textContent = !next.windows.length ? "no game window"
      : next.windows.length + " game window" + (next.windows.length === 1 ? "" : "s") + (waiting ? ", " + waiting + " not logged in" : "");
    $("wh-save-all").disabled = !named.length;
    $("wh-apply-all").disabled = !named.some(w => w.has_position);

    const groups = $("wh-groups");
    groups.textContent = "";
    if (!next.groups.length) groups.appendChild(el("div", "empty", "No group yet. A group switches between its commanders with a key."));
    next.groups.forEach((g, index) => {
      const head = el("div", "wh-group");
      head.dataset.group = index;
      head.appendChild(el("span", "dispatch-panel-title", g.name));
      head.appendChild(el("span", "card-sub", g.members.length + " commander" + (g.members.length === 1 ? "" : "s")));
      const keys = el("span", "wh-keys");
      [g.forward, g.backward].forEach(k => { if (k) keys.appendChild(el("span", "wh-key" + (next.keys_refused.includes(k.text) ? " refused" : ""), k.text)); });
      head.appendChild(keys);
      groups.appendChild(head);
      g.members.forEach((m, place) => {
        const row = el("div", "dispatch-carrier-card wh-row" + (m.running ? "" : " dim"));
        row.dataset.group = index;
        row.appendChild(el("span", "wh-num", String(place + 1)));
        row.appendChild(el("span", "wh-name", m.name));
        row.appendChild(el("span", "card-sub", m.running ? "" : "not running"));
        groups.appendChild(row);
      });
    });

    document.querySelectorAll("[data-setting]").forEach(box => { box.checked = !!next.settings[box.dataset.setting]; });
    $("wh-colour").style.background = next.settings.highlight_colour;
    if (document.activeElement !== $("wh-thickness")) $("wh-thickness").value = next.settings.highlight_thickness;
    if (listening !== $("wh-release-key")) drawKey($("wh-release-key"), next.settings.release_key);
  }

  async function act(action, data, quiet) {
    if (busy) return null;
    busy = true;
    try {
      const answer = await edl.call(action, data || null);
      if (answer && answer.state) render(answer.state);
      if (answer && answer.message && !quiet) toast(answer.message, answer.level);
      return answer;
    } catch (err) {
      toast(String(err && err.message ? err.message : err).replace(/^ValueError: /, ""), "error");
      return null;
    } finally {
      busy = false;
    }
  }

  async function ask() {
    if (busy) return;
    try { const answer = await edl.call("state", null); if (answer && answer.state && !busy && !menu) render(answer.state); } catch (err) { /* the app is closing */ }
  }

  // ---- the right-click menu ------------------------------------------------------
  function closeMenu() { if (menu) { menu.remove(); menu = null; } }

  function openMenu(x, y, entries) {
    closeMenu();
    menu = el("div", "wh-menu");
    entries.forEach(entry => {
      if (!entry) { menu.appendChild(el("div", "wh-menu-line")); return; }
      const button = el("button", "", entry[0]);
      button.type = "button";
      button.disabled = !entry[2];
      button.addEventListener("click", () => { closeMenu(); entry[1](); });
      menu.appendChild(button);
    });
    document.body.appendChild(menu);
    const box = menu.getBoundingClientRect();
    menu.style.left = Math.max(4, Math.min(x, window.innerWidth - box.width - 4)) + "px";
    menu.style.top = Math.max(4, Math.min(y, window.innerHeight - box.height - 4)) + "px";
  }

  document.addEventListener("contextmenu", ev => {
    ev.preventDefault();
    if (windowOpen() || listening || captured || Date.now() < swallow) return;
    const target = ev.target.closest ? ev.target : null;
    const row = target && target.closest("#wh-windows .wh-row");
    const inGroup = target && target.closest("#wh-groups [data-group]");
    if (row) {
      const id = row.dataset.id, name = row.dataset.commander, position = !!row.dataset.position;
      openMenu(ev.clientX, ev.clientY, [
        ["Bring to front", () => act("front", { id }), true],
        ["Save position", () => act("save_one", { id }), !!name],
        ["Apply position", () => act("apply_one", { id }), !!name && position],
        null,
        ["Colour and thickness...", () => openColour(name), !!name],
        ["Forget saved position", () => act("forget", { id }), !!name && position],
      ]);
    } else if (inGroup) {
      const index = Number(inGroup.dataset.group);
      openMenu(ev.clientX, ev.clientY, [
        ["Edit group", () => openGroup(index), true],
        ["Delete group", () => deleteGroup(index), true],
      ]);
    } else closeMenu();
  });
  document.addEventListener("mousedown", ev => { if (menu && !menu.contains(ev.target)) closeMenu(); });
  window.addEventListener("blur", () => { closeMenu(); stopListening(false); captured = false; });
  window.addEventListener("resize", closeMenu);
  document.addEventListener("scroll", closeMenu, true);

  // ---- windows of ours -------------------------------------------------------------
  function openWindow(id) { closeMenu(); $(id).classList.add("open"); }
  function closeWindows() {
    stopListening(false);
    document.querySelectorAll(".wh-modal.open").forEach(m => m.classList.remove("open"));
    group = null; colourFor = null;
    if (confirmDone) { const done = confirmDone; confirmDone = null; done(false); }
  }
  document.querySelectorAll("[data-close]").forEach(b => b.addEventListener("click", closeWindows));

  function confirmBox(title, text, yes) {
    return new Promise(done => {
      $("wh-confirm-title").textContent = title;
      $("wh-confirm-text").textContent = text;
      $("wh-confirm-ok").textContent = yes;
      confirmDone = done;
      openWindow("wh-confirm-modal");
    });
  }
  $("wh-confirm-ok").addEventListener("click", () => { const done = confirmDone; confirmDone = null; closeWindows(); if (done) done(true); });

  // ---- a key box: click, then press the key -----------------------------------------
  function drawKey(box, key) {
    box.textContent = "";
    box.classList.toggle("empty", !key);
    box.classList.remove("listen");
    box.tabIndex = 0;
    box.appendChild(el("span", "wh-keytext", key ? key.text : "none"));
    if (key) {
      const clear = el("button", "wh-clear", "\u00d7");
      clear.type = "button";
      clear.addEventListener("click", ev => { ev.stopPropagation(); setKey(box, null); });
      box.appendChild(clear);
    }
  }

  function keyOf(box) {
    if (box.dataset.key === "release") return state ? state.settings.release_key : null;
    return group ? group[box.dataset.key] : null;
  }

  function setKey(box, key) {
    if (box.dataset.key === "release") { act("set_release_key", { key }); return; }
    if (group) { group[box.dataset.key] = key; drawKey(box, key); }
  }

  async function startListening(box) {
    if (listening === box) return;
    stopListening(false);
    listening = box;
    box.classList.add("listen");
    box.querySelector(".wh-keytext").textContent = "Press a key...";
    try { await edl.call("keys", { on: false }); } catch (err) { /* nothing to pause */ }
    if (listening !== box) return;
    watching = setInterval(async () => {
      if (listening !== box) return;
      try {
        const answer = await edl.call("captured", null);
        if (answer && answer.bind && listening === box) { stopListening(null); setKey(box, answer.bind); }
      } catch (err) { /* asked again in a moment */ }
    }, 150);
  }

  function stopListening(redraw) {
    if (!listening) return;
    const box = listening;
    listening = null;
    if (watching) { clearInterval(watching); watching = null; }
    edl.call("keys", { on: true }).catch(() => {});
    if (redraw !== null) drawKey(box, keyOf(box));
  }

  const MOUSE = { 0: [1, "Mouse Left"], 2: [2, "Mouse Right"], 1: [4, "Mouse Middle"], 3: [5, "Mouse 4"], 4: [6, "Mouse 5"] };
  const modsOf = ev => (ev.altKey ? 1 : 0) | (ev.ctrlKey ? 2 : 0) | (ev.shiftKey ? 4 : 0) | (ev.metaKey ? 8 : 0);
  const modsText = ev => (ev.ctrlKey ? "Ctrl+" : "") + (ev.altKey ? "Alt+" : "") + (ev.shiftKey ? "Shift+" : "") + (ev.metaKey ? "Win+" : "");

  // A mouse button while a box waits: the left one counts only on the box itself (anywhere else it is a normal click
  // that ends the waiting); every other button counts anywhere in the tab.
  document.addEventListener("mousedown", ev => {
    if (!listening) return;
    const button = MOUSE[ev.button];
    if (!button) return;
    if (ev.button === 0 && !listening.contains(ev.target)) { stopListening(true); return; }
    ev.preventDefault(); ev.stopPropagation();
    const box = listening;
    stopListening(null);
    captured = true;
    setKey(box, { kind: "mouse", vk: button[0], mods: modsOf(ev), text: modsText(ev) + button[1] });
  }, true);
  // Letting that button go must do nothing more: no click on what is under the pointer, no menu, no page back.
  document.addEventListener("mouseup", ev => {
    if (!captured) return;
    captured = false;
    swallow = Date.now() + 80;
    ev.preventDefault(); ev.stopPropagation();
  }, true);
  ["click", "auxclick"].forEach(name => document.addEventListener(name, ev => {
    if (captured || Date.now() < swallow) { ev.preventDefault(); ev.stopPropagation(); }
  }, true));

  const KEY_NAMES = { Space: "Space", Backquote: "`", Minus: "-", Equal: "=", BracketLeft: "[", BracketRight: "]", Backslash: "\\", Semicolon: ";", Quote: "'",
    Comma: ",", Period: ".", Slash: "/", ArrowLeft: "Left", ArrowRight: "Right", ArrowUp: "Up", ArrowDown: "Down", PageUp: "Page Up", PageDown: "Page Down",
    NumpadAdd: "Num +", NumpadSubtract: "Num -", NumpadMultiply: "Num *", NumpadDivide: "Num /", NumpadDecimal: "Num .", NumpadEnter: "Enter" };

  function keyFrom(ev) {
    if (["Shift", "Control", "Alt", "Meta", "AltGraph", "Dead", "Unidentified", "Process"].includes(ev.key) || !ev.keyCode) return null;
    const code = ev.code || "";
    let name = KEY_NAMES[code] || (/^Key[A-Z]$/.test(code) ? code.slice(3) : /^Digit\d$/.test(code) ? code.slice(5) : /^Numpad\d$/.test(code) ? "Num " + code.slice(6) : code || ev.key);
    return { vk: ev.keyCode, mods: modsOf(ev), text: modsText(ev) + name };
  }

  document.querySelectorAll(".wh-keybox").forEach(box => {
    drawKey(box, null);
    box.addEventListener("click", () => startListening(box));
  });

  document.addEventListener("keydown", ev => {
    if (listening) {
      ev.preventDefault(); ev.stopPropagation();
      if (ev.key === "Escape") { stopListening(true); return; }
      const key = keyFrom(ev);
      if (!key) return;
      const box = listening;
      stopListening(null);
      setKey(box, key);
      return;
    }
    if (ev.key === "Escape") { if (menu) closeMenu(); else if (windowOpen()) closeWindows(); return; }
    if (ev.key === "Enter" && windowOpen() && ev.target.tagName !== "BUTTON") {
      ev.preventDefault();
      const open = document.querySelector(".wh-modal.open");
      const ok = open && open.querySelector(".wh-okbtn");
      if (ok) ok.click();
    }
  }, true);

  // ---- the group window -----------------------------------------------------------
  function openGroup(index) {
    const source = index >= 0 ? state.groups[index] : null;
    const members = source ? source.members.map(m => m.name) : [];
    group = { index, forward: source ? source.forward : null, backward: source ? source.backward : null,
              rows: members.map(name => ({ name, on: true })).concat(state.known.filter(n => !members.includes(n)).map(name => ({ name, on: false }))) };
    $("wh-group-title").textContent = source ? "Edit group" : "Add group";
    $("wh-group-name").value = source ? source.name : "";
    $("wh-group-delete").style.display = source ? "" : "none";
    drawKey($("wh-group-forward"), group.forward);
    drawKey($("wh-group-backward"), group.backward);
    drawMembers();
    openWindow("wh-group-modal");
    $("wh-group-name").focus();
  }

  function drawMembers() {
    const box = $("wh-group-members");
    box.textContent = "";
    if (!group.rows.length) box.appendChild(el("div", "card-sub", "No commander is known yet. Start a game and load a commander first."));
    let place = 0;
    group.rows.forEach((row, at) => {
      const line = el("label", "dispatch-carrier-card wh-member" + (row.on ? "" : " off"));
      line.draggable = true;
      const tick = el("input");
      tick.type = "checkbox";
      tick.checked = row.on;
      tick.addEventListener("change", () => { row.on = tick.checked; drawMembers(); });
      line.appendChild(tick);
      line.appendChild(el("span", "wh-num", row.on ? String(++place) : ""));
      line.appendChild(el("span", "", row.name));
      line.addEventListener("dragstart", ev => { group.drag = at; line.classList.add("dragging"); ev.dataTransfer.effectAllowed = "move"; ev.dataTransfer.setData("text/plain", row.name); });
      line.addEventListener("dragend", () => { group.drag = null; drawMembers(); });
      line.addEventListener("dragover", ev => {
        if (group.drag === null || group.drag === undefined) return;
        ev.preventDefault();
        const below = ev.clientY > line.getBoundingClientRect().top + line.offsetHeight / 2;
        box.querySelectorAll(".drop-before, .drop-after").forEach(n => n.classList.remove("drop-before", "drop-after"));
        line.classList.add(below ? "drop-after" : "drop-before");
      });
      line.addEventListener("drop", ev => {
        ev.preventDefault();
        if (group.drag === null || group.drag === undefined) return;
        const below = ev.clientY > line.getBoundingClientRect().top + line.offsetHeight / 2;
        const moved = group.rows.splice(group.drag, 1)[0];
        let to = at + (below ? 1 : 0);
        if (group.drag < at) to -= 1;
        group.rows.splice(to, 0, moved);
        group.drag = null;
        drawMembers();
      });
      box.appendChild(line);
    });
  }

  $("wh-add-group").addEventListener("click", () => openGroup(-1));
  $("wh-group-save").addEventListener("click", async () => {
    if (!group) return;
    stopListening(true);
    const answer = await act("save_group", { index: group.index, name: $("wh-group-name").value, members: group.rows.filter(r => r.on).map(r => r.name),
                                            forward: group.forward, backward: group.backward });
    if (answer) closeWindows();
  });
  async function deleteGroup(index) {
    const name = state.groups[index].name;
    closeWindows();
    if (await confirmBox("Delete group", "Delete the group " + name + "? Its commanders and their settings stay.", "Delete")) act("delete_group", { index });
  }
  $("wh-group-delete").addEventListener("click", () => { if (group && group.index >= 0) deleteGroup(group.index); });

  // ---- the colour window: for all (name "") or for one commander --------------------
  function openColour(name) {
    colourFor = name;
    const own = name ? (state.commanders[name] || {}) : {};
    $("wh-colour-title").textContent = name || "Edge highlight";
    ["wh-own-colour-line", "wh-own-thickness-line", "wh-own-thickness-field"].forEach(id => { $(id).style.display = name ? "" : "none"; });
    $("wh-own-colour").checked = !!own.colour;
    $("wh-own-thickness").checked = !!own.thickness;
    $("wh-colour-code").value = name ? (own.colour || state.settings.highlight_colour) : state.settings.highlight_colour;
    $("wh-own-thickness-value").value = own.thickness || state.settings.highlight_thickness;
    drawPalette();
    openWindow("wh-colour-modal");
  }

  function drawPalette() {
    const code = $("wh-colour-code").value.trim().toLowerCase();
    $("wh-palette").classList.toggle("wh-off", !!colourFor && !$("wh-own-colour").checked);
    $("wh-own-thickness-field").classList.toggle("wh-off", !$("wh-own-thickness").checked);
    document.querySelectorAll("#wh-palette .wh-swatch").forEach(s => s.classList.toggle("on", s.dataset.colour === code));
  }

  PALETTE.forEach(colour => {
    const swatch = el("button", "wh-swatch");
    swatch.type = "button";
    swatch.dataset.colour = colour;
    swatch.style.background = colour;
    swatch.addEventListener("click", () => { $("wh-colour-code").value = colour; drawPalette(); });
    $("wh-palette").insertBefore(swatch, $("wh-colour-code"));
  });
  $("wh-colour-code").addEventListener("input", drawPalette);
  $("wh-own-colour").addEventListener("change", drawPalette);
  $("wh-own-thickness").addEventListener("change", drawPalette);
  $("wh-colour").addEventListener("click", () => openColour(""));
  $("wh-colour-save").addEventListener("click", async () => {
    const code = $("wh-colour-code").value.trim(), thickness = Number($("wh-own-thickness-value").value);
    const answer = colourFor
      ? await act("set_commander", { name: colourFor, colour: $("wh-own-colour").checked ? code : null, thickness: $("wh-own-thickness").checked ? thickness : null })
      : await act("set_highlight", { colour: code });
    if (answer) closeWindows();
  });

  // ---- the settings strip -----------------------------------------------------------
  $("wh-save-all").addEventListener("click", () => act("save_positions"));
  $("wh-apply-all").addEventListener("click", () => act("apply_positions"));
  document.querySelectorAll("[data-setting]").forEach(box => {
    box.addEventListener("change", () => act("set_setting", { name: box.dataset.setting, value: box.checked }));
  });
  $("wh-thickness").addEventListener("change", async () => {
    const answer = await act("set_highlight", { thickness: Number($("wh-thickness").value) });
    if (!answer && state) $("wh-thickness").value = state.settings.highlight_thickness;
  });

  ask();
  setInterval(ask, ASK_EVERY_MS);
})();
"""


# =============================================================================
# 4. The updater and the hooks
# =============================================================================

def version_numbers(text: Any) -> Tuple[int, ...]:
    """'1.2.3' -> (1, 2, 3); an empty tuple if it is not a version."""
    parts = str(text if text is not None else "").strip().lstrip("vV").split(".")
    return tuple(int(part) for part in parts) if 2 <= len(parts) <= 4 and all(part.isdigit() for part in parts) else ()


def is_newer(candidate: Any, current: Any) -> bool:
    new, old = version_numbers(candidate), version_numbers(current)
    if not new or not old:
        return False
    width = max(len(new), len(old))
    return new + (0,) * (width - len(new)) > old + (0,) * (width - len(old))


def http_get(url: str, accept: str) -> bytes:
    """Fetch an address; at most one byte more than an update may have, so a wrong file is not read to its end."""
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": f"WindowHelper/{PLUGIN_VERSION}"})
    with urllib.request.urlopen(request, timeout=UPDATE_TIMEOUT_S) as answer:
        return answer.read(UPDATE_MAX_BYTES + 1)


def update_file_problem(data: bytes, version: str) -> str:
    """Say why a downloaded file is not taken as this plugin in that version; empty if it is fine. Nothing of it is run."""
    if len(data) > UPDATE_MAX_BYTES:
        return "it is too big"
    try:
        text = data.decode("utf-8")
        compile(text, UPDATE_FILE, "exec")
    except (UnicodeDecodeError, SyntaxError, ValueError) as exc:
        return f"it is not a Python file ({exc})"
    found = UPDATE_VERSION_LINE.findall(text)
    if len(found) != 1 or version_numbers(found[0]) != version_numbers(version):
        return f"it does not say version {version}"
    if not all(re.search(rf"(?m)^def {hook}\(", text) for hook in ("plugin_start", "plugin_tab", "plugin_call")):
        return "it is not this plugin"
    return ""


class Updater:
    """Replaces the plugin's file with the one of a newer release of UPDATE_REPO. Runs once, in the background."""

    def __init__(self, plugin_file: str, on_updated: Callable[[str], None]):
        self._plugin_file = plugin_file
        self._on_updated = on_updated

    def start(self) -> None:
        threading.Thread(target=self.run, name="windowhelper-update", daemon=True).start()

    def run(self) -> None:
        try:
            self.check()
        except Exception as exc:   # no network, GitHub not reachable, a file that cannot be written: try again next start
            logger.info("The update check did not get through: %s", exc)

    def check(self) -> str:
        """Install a newer release if there is one; answer its version, or an empty string."""
        try:
            release = json.loads(http_get(f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest", "application/vnd.github+json"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:    # nothing released yet, or the repository is not public
                return ""
            raise
        version = str(release.get("tag_name") or "").strip().lstrip("vV") if isinstance(release, dict) else ""
        if not is_newer(version, PLUGIN_VERSION):
            return ""
        assets = release.get("assets") if isinstance(release.get("assets"), list) else []
        address = next((str(a.get("browser_download_url") or "") for a in assets if isinstance(a, dict) and a.get("name") == UPDATE_FILE), "")
        if not address.startswith(f"https://github.com/{UPDATE_REPO}/releases/download/"):
            logger.warning("Release %s has no %s to update from; staying on %s", version, UPDATE_FILE, PLUGIN_VERSION)
            return ""
        data = http_get(address, "application/octet-stream")
        problem = update_file_problem(data, version)
        if problem:
            logger.warning("The file of release %s was not taken: %s; staying on %s", version, problem, PLUGIN_VERSION)
            return ""
        self._install(data)
        logger.info("WindowHelper updated from %s to %s; the new version is used after the next start of EDLogistics", PLUGIN_VERSION, version)
        self._on_updated(version)
        return version

    def _install(self, data: bytes) -> None:
        """Put the new file in place; the one that ran until now stays beside it as plugin.py.previous."""
        new = self._plugin_file + ".new"
        with open(new, "wb") as f:
            f.write(data)
        with open(self._plugin_file, "rb") as f:
            running = f.read()
        with open(self._plugin_file + ".previous", "wb") as f:
            f.write(running)
        os.replace(new, self._plugin_file)


_helper: Optional[WindowHelper] = None
_stop = threading.Event()
_thread: Optional[threading.Thread] = None
_desk: Optional[threading.Thread] = None


def _watch(helper: WindowHelper, stop: threading.Event) -> None:
    failures = 0
    while not stop.wait(SCAN_SECONDS):
        try:
            helper.look()
            failures = 0
            helper.problem = ""
        except Exception as exc:
            failures += 1
            if failures in (1, 30):
                logger.warning("Looking at the game windows failed", exc_info=True)
            helper.problem = f"The game windows could not be read: {type(exc).__name__}: {exc}"


def plugin_start(context: Any) -> None:
    global logger, _helper, _thread, _desk
    logger = context.logger
    logger.info("WindowHelper %s", PLUGIN_VERSION)
    try:
        system: Any = WindowsSystem()
        problem = ""
    except Exception as exc:
        logger.warning("Windows could not be reached", exc_info=True)
        system, problem = None, f"WindowHelper needs Windows: {type(exc).__name__}: {exc}"
    _helper = WindowHelper(context.data_dir, system)
    _helper.problem = problem
    Updater(os.path.join(context.plugin_dir, "plugin.py"), lambda version, helper=_helper: setattr(helper, "updated_to", version)).start()
    _stop.clear()
    if system is not None:
        _thread = threading.Thread(target=_watch, args=(_helper, _stop), name="windowhelper", daemon=True)
        _thread.start()
        _desk = threading.Thread(target=_run_desk, args=(system, _helper, _stop), name="windowhelper-desk", daemon=True)
        _desk.start()


def _run_desk(system: Any, helper: WindowHelper, stop: threading.Event) -> None:
    try:
        system.run_desk(helper, stop)
    except Exception:
        logger.warning("The keys and the frame stopped", exc_info=True)


def plugin_tab() -> Dict[str, str]:
    return {"title": TAB_TITLE, "html": TAB_HTML.replace("%VERSION%", PLUGIN_VERSION), "css": TAB_CSS, "js": TAB_JS}


def plugin_call(action: str, data: Any) -> Dict[str, Any]:
    if _helper is None:
        raise RuntimeError("WindowHelper is not running.")
    return _helper.call(action, data)


def journal_entry(entry: Dict[str, Any], info: Dict[str, Any]) -> None:
    if _helper is not None:
        _helper.note_journal_folder(str(info.get("journal_dir") or ""))


def plugin_stop() -> None:
    global _helper, _thread, _desk
    _stop.set()
    for thread in (_thread, _desk):
        if thread is not None:
            thread.join(timeout=3.0)
    _thread, _desk, _helper = None, None, None
