"""
Lovense Discord bot: everything happens inside Discord.

- Pairing: QR code shown in an embed (scan it with the Lovense Remote app)
- Controls: select menus, buttons, modals
- Sharing: consent-based grants with intensity / time / expiry limits
- Safety: owner can stop instantly, lock all control, or revoke anyone

Uses Lovense's Standard API (Server API for commands + a callback webhook).
Supports any Lovense toy, tuned for Lush 4, Domi and Ridge.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Optional

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("lovense-bot")

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
LOVENSE_TOKEN = os.environ["LOVENSE_DEV_TOKEN"]
CALLBACK_KEY = os.environ.get("CALLBACK_KEY", "change-me")
UTOKEN_SECRET = os.environ.get("UTOKEN_SECRET", "change-me")
PORT = int(os.environ.get("PORT", "8080"))
API = "https://api.lovense-api.com/api/lan"

# ---------------------------------------------------------------- toy data

# Functions each toy family supports (extend freely for other toys).
CAPS = {
    "lush": ["Vibrate"],
    "domi": ["Vibrate"],
    "ridge": ["Vibrate", "Rotate"],
    "max": ["Vibrate", "Pump"],
    "nora": ["Vibrate", "Rotate"],
    "edge": ["Vibrate"],
    "hush": ["Vibrate"],
    "osci": ["Vibrate", "Oscillate"],
    "gush": ["Vibrate"],
    "hyphy": ["Vibrate"],
    "flexer": ["Vibrate", "Fingering"],
    "gravity": ["Vibrate", "Thrusting"],
    "solace": ["Thrusting", "Depth"],
    "tenera": ["Suction"],
    "calor": ["Vibrate"],
}
MAXLVL = {"Vibrate": 20, "Rotate": 20, "Pump": 3, "Thrusting": 20,
          "Fingering": 20, "Suction": 20, "Depth": 3, "Oscillate": 20}
LETTER = {"Vibrate": "v", "Rotate": "r", "Pump": "p", "Thrusting": "t",
          "Fingering": "f", "Suction": "s", "Depth": "d", "Oscillate": "o"}
PRESETS = {"pulse": "💓", "wave": "🌊", "fireworks": "🎆", "earthquake": "🌋"}


def toy_funcs(t: dict) -> list[str]:
    name = (t.get("name") or "").lower()
    for k, v in CAPS.items():
        if k in name:
            return v
    return ["Vibrate"]


def toy_line(t: dict) -> str:
    on = str(t.get("status")) in ("1", "True", "true")
    nick = t.get("nickName") or (t.get("name") or "toy").title()
    return f"{'🟢' if on else '⚪'} **{nick}** ({t.get('name', '?')}) 🔋{t.get('battery', '?')}%"


def clamp(func: str, level: int, cap: int) -> int:
    fmax = MAXLVL.get(func, 20)
    if cap >= 20:
        allowed = fmax
    elif cap <= 0:
        allowed = 0
    else:
        allowed = max(1, round(fmax * cap / 20))
    return max(0, min(level, allowed))


# ---------------------------------------------------------------- storage

class DB:
    def __init__(self, path="lovense.db"):
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            discord_id INTEGER PRIMARY KEY,
            toys TEXT NOT NULL DEFAULT '{}',
            locked INTEGER NOT NULL DEFAULT 0,
            updated REAL
        );
        CREATE TABLE IF NOT EXISTS grants(
            owner INTEGER, controller INTEGER,
            max_level INTEGER, max_minutes INTEGER, expires_at REAL,
            PRIMARY KEY(owner, controller)
        );
        """)

    def ensure(self, uid):
        self.c.execute("INSERT OR IGNORE INTO users(discord_id) VALUES(?)", (uid,))

    def set_toys(self, uid, toys):
        self.ensure(uid)
        self.c.execute("UPDATE users SET toys=?, updated=? WHERE discord_id=?",
                       (json.dumps(toys), time.time(), uid))
        self.c.commit()

    def toys(self, uid) -> dict:
        r = self.c.execute("SELECT toys FROM users WHERE discord_id=?", (uid,)).fetchone()
        return json.loads(r["toys"]) if r else {}

    def locked(self, uid) -> bool:
        r = self.c.execute("SELECT locked FROM users WHERE discord_id=?", (uid,)).fetchone()
        return bool(r and r["locked"])

    def set_locked(self, uid, v: bool):
        self.ensure(uid)
        self.c.execute("UPDATE users SET locked=? WHERE discord_id=?", (int(v), uid))
        self.c.commit()

    def grant(self, owner, controller, max_level, max_minutes, hours):
        exp = time.time() + hours * 3600 if hours else None
        self.c.execute("INSERT OR REPLACE INTO grants VALUES(?,?,?,?,?)",
                       (owner, controller, max_level, max_minutes, exp))
        self.c.commit()

    def revoke(self, owner, controller):
        self.c.execute("DELETE FROM grants WHERE owner=? AND controller=?", (owner, controller))
        self.c.commit()

    def get_grant(self, owner, controller):
        return self.c.execute("SELECT * FROM grants WHERE owner=? AND controller=?",
                              (owner, controller)).fetchone()

    def grants(self, owner):
        now = time.time()
        self.c.execute("DELETE FROM grants WHERE expires_at IS NOT NULL AND expires_at<?", (now,))
        self.c.commit()
        return self.c.execute("SELECT * FROM grants WHERE owner=?", (owner,)).fetchall()


db = DB(os.environ.get("DB_PATH", "lovense.db"))


@dataclass
class Access:
    max_level: int
    max_minutes: int
    is_owner: bool


def get_access(owner: int, controller: int) -> Optional[Access]:
    if owner == controller:
        return Access(20, 0, True)
    g = db.get_grant(owner, controller)
    if not g or db.locked(owner):
        return None
    if g["expires_at"] and g["expires_at"] < time.time():
        db.revoke(owner, controller)
        return None
    return Access(g["max_level"], g["max_minutes"], False)


# ---------------------------------------------------------------- Lovense API

def utoken(uid: int) -> str:
    return hashlib.sha256(f"{uid}:{UTOKEN_SECRET}".encode()).hexdigest()[:32]


class Lovense:
    def __init__(self):
        self.session: Optional[aiohttp.ClientSession] = None
        self._last: dict[int, float] = {}

    async def start(self):
        self.session = aiohttp.ClientSession()

    async def _post(self, path, payload):
        async with self.session.post(f"{API}{path}", json=payload,
                                     timeout=aiohttp.ClientTimeout(total=10)) as r:
            return await r.json(content_type=None)

    async def qr(self, uid: int, uname: str) -> dict:
        res = await self._post("/getQrCode", {
            "token": LOVENSE_TOKEN, "uid": str(uid), "uname": uname,
            "utoken": utoken(uid), "v": 2})
        return res.get("data") or {}

    async def command(self, uid: int, **kw) -> dict:
        # tiny per-user gap so rapid clicks don't hammer the API
        gap = 0.35 - (time.monotonic() - self._last.get(uid, 0))
        if gap > 0:
            await asyncio.sleep(gap)
        self._last[uid] = time.monotonic()
        payload = {"token": LOVENSE_TOKEN, "uid": str(uid), "apiVer": 1, **kw}
        try:
            return await self._post("/v2/command", payload)
        except Exception as e:  # network / JSON problems
            return {"code": -1, "message": str(e)}


lovense = Lovense()


def ok(res: dict) -> bool:
    return res.get("code") == 200 or res.get("result") is True


# ---------------------------------------------------------------- control session

@dataclass
class Session:
    owner: int
    controller: int
    toy: Optional[str] = None
    func: str = "Vibrate"
    levels: dict = field(default_factory=dict)
    duration: int = 0       # seconds, 0 = until stopped
    loop_run: int = 0
    loop_pause: int = 0


def session_funcs(s: Session) -> list[str]:
    toys = db.toys(s.owner)
    sel = [toys[s.toy]] if s.toy in toys else list(toys.values())
    out: list[str] = []
    for t in sel:
        for f in toy_funcs(t):
            if f not in out:
                out.append(f)
    return out or ["Vibrate"]


def effective_duration(s: Session, acc: Access, dur: int) -> int:
    if acc.max_minutes:
        cap = acc.max_minutes * 60
        dur = min(dur, cap) if dur else cap
    return dur


async def push(s: Session) -> Optional[str]:
    """Send the session's current levels. Returns an error string or None."""
    acc = get_access(s.owner, s.controller)
    if not acc:
        return "⛔ Your access has ended or control is locked."
    if not any(s.levels.values()):
        return await stop(s)
    parts = [f"{f}:{clamp(f, l, acc.max_level)}" for f, l in s.levels.items()]
    dur = effective_duration(s, acc, s.duration)
    kw = dict(command="Function", action=",".join(parts), timeSec=dur)
    if s.loop_run >= 1 and s.loop_pause >= 1:
        kw["loopRunningSec"], kw["loopPauseSec"] = s.loop_run, s.loop_pause
        if not dur:
            kw["timeSec"] = 600
    if s.toy:
        kw["toy"] = s.toy
    res = await lovense.command(s.owner, **kw)
    return None if ok(res) else f"⚠️ Lovense said: {res.get('message') or res}"


async def stop(s_or_owner, toy: Optional[str] = None) -> Optional[str]:
    owner = s_or_owner.owner if isinstance(s_or_owner, Session) else s_or_owner
    toy = s_or_owner.toy if isinstance(s_or_owner, Session) else toy
    kw = dict(command="Function", action="Stop", timeSec=0)
    if toy:
        kw["toy"] = toy
    res = await lovense.command(owner, **kw)
    return None if ok(res) else f"⚠️ Lovense said: {res.get('message') or res}"


# ---------------------------------------------------------------- bot

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!unused!", intents=intents)
pending: dict[int, discord.Interaction] = {}
ask_cooldown: dict[tuple, float] = {}


def name_of(uid: int) -> str:
    u = bot.get_user(uid)
    return u.display_name if u else f"User {uid}"


# ---------------------------------------------------------------- embeds

def panel_embed(s: Session, note: Optional[str] = None) -> discord.Embed:
    toys = db.toys(s.owner)
    acc = get_access(s.owner, s.controller)
    e = discord.Embed(
        title=("🎛️ Your toys" if s.owner == s.controller
               else f"🎛️ Controlling {name_of(s.owner)}'s toys"),
        colour=discord.Colour.from_str("#e0457b"))
    e.description = "\n".join(toy_line(t) for t in toys.values()) or "No toys connected."
    sel = toys.get(s.toy)
    e.add_field(name="Target", value=(sel.get("nickName") or sel.get("name")) if sel else "All toys")
    lv = " • ".join(f"{f} **{l}**" for f, l in s.levels.items() if l) or "Idle"
    e.add_field(name="Now", value=lv)
    timing = f"{s.duration}s" if s.duration else "until stopped"
    if s.loop_run and s.loop_pause:
        timing += f" • loop {s.loop_run}s on / {s.loop_pause}s off"
    e.add_field(name="Timing", value=timing)
    if acc and not acc.is_owner:
        lim = f"max level {acc.max_level}/20"
        if acc.max_minutes:
            lim += f", {acc.max_minutes} min per command"
        e.set_footer(text=f"Your limits: {lim}")
    if note:
        e.add_field(name="Notice", value=note, inline=False)
    return e


def toys_ready(owner: int) -> bool:
    return bool(db.toys(owner))


# ---------------------------------------------------------------- panel UI

async def guard(i: discord.Interaction, s: Session) -> bool:
    if i.user.id != s.controller:
        await i.response.send_message("This panel belongs to someone else.", ephemeral=True)
        return False
    return True


async def run_and_refresh(i: discord.Interaction, s: Session, coro):
    await i.response.defer()
    err = await coro
    await i.edit_original_response(embed=panel_embed(s, err), view=PanelView(s))


class ToySelect(discord.ui.Select):
    def __init__(self, s: Session):
        self.s = s
        opts = [discord.SelectOption(label="All toys", value="__all__", default=s.toy is None)]
        for tid, t in db.toys(s.owner).items():
            opts.append(discord.SelectOption(
                label=(t.get("nickName") or t.get("name") or tid)[:100], value=tid,
                description=f"{t.get('name', '')} • 🔋{t.get('battery', '?')}%"[:100],
                default=s.toy == tid))
        super().__init__(placeholder="Which toy?", options=opts[:25], row=0)

    async def callback(self, i):
        if not await guard(i, self.s):
            return
        v = self.values[0]
        self.s.toy = None if v == "__all__" else v
        funcs = session_funcs(self.s)
        if self.s.func not in funcs:
            self.s.func = funcs[0]
        await i.response.defer()
        await i.edit_original_response(embed=panel_embed(self.s), view=PanelView(self.s))


class FuncSelect(discord.ui.Select):
    def __init__(self, s: Session):
        self.s = s
        opts = [discord.SelectOption(label=f, value=f, default=f == s.func) for f in session_funcs(s)]
        super().__init__(placeholder="Function", options=opts, row=1)

    async def callback(self, i):
        if not await guard(i, self.s):
            return
        self.s.func = self.values[0]
        await i.response.defer()
        await i.edit_original_response(embed=panel_embed(self.s), view=PanelView(self.s))


class LevelSelect(discord.ui.Select):
    def __init__(self, s: Session):
        self.s = s
        cur = s.levels.get(s.func, 0)
        fmax = MAXLVL.get(s.func, 20)
        opts = [discord.SelectOption(
            label=("Off" if n == 0 else f"Level {n}"), value=str(n),
            description=("█" * max(1, round(n / fmax * 10)) if n else None),
            default=n == cur) for n in range(0, fmax + 1)]
        super().__init__(placeholder=f"{s.func} intensity (0-{fmax})", options=opts, row=2)

    async def callback(self, i):
        if not await guard(i, self.s):
            return
        self.s.levels[self.s.func] = int(self.values[0])
        await run_and_refresh(i, self.s, push(self.s))


class PanelView(discord.ui.View):
    def __init__(self, s: Session):
        super().__init__(timeout=1800)
        self.s = s
        self.add_item(ToySelect(s))
        self.add_item(FuncSelect(s))
        self.add_item(LevelSelect(s))

    async def _step(self, i, delta):
        s = self.s
        if not await guard(i, s):
            return
        fmax = MAXLVL.get(s.func, 20)
        s.levels[s.func] = max(0, min(fmax, s.levels.get(s.func, 0) + delta))
        await run_and_refresh(i, s, push(s))

    @discord.ui.button(emoji="➖", label="Down", style=discord.ButtonStyle.secondary, row=3)
    async def down(self, i, b):
        await self._step(i, -1)

    @discord.ui.button(emoji="➕", label="Up", style=discord.ButtonStyle.primary, row=3)
    async def up(self, i, b):
        await self._step(i, +1)

    @discord.ui.button(emoji="⏹️", label="Stop", style=discord.ButtonStyle.danger, row=3)
    async def stop_btn(self, i, b):
        if not await guard(i, self.s):
            return
        self.s.levels = {}
        await run_and_refresh(i, self.s, stop(self.s))

    @discord.ui.button(emoji="⏱️", label="Timing", style=discord.ButtonStyle.secondary, row=3)
    async def timing(self, i, b):
        if await guard(i, self.s):
            await i.response.send_modal(TimingModal(self.s))

    @discord.ui.button(emoji="🎼", label="Pattern", style=discord.ButtonStyle.secondary, row=3)
    async def pattern(self, i, b):
        if await guard(i, self.s):
            await i.response.send_modal(PatternModal(self.s))

    @discord.ui.button(emoji="🌊", label="Presets", style=discord.ButtonStyle.secondary, row=4)
    async def presets(self, i, b):
        if not await guard(i, self.s):
            return
        acc = get_access(self.s.owner, self.s.controller)
        if not acc:
            return await i.response.send_message("⛔ No access.", ephemeral=True)
        if not acc.is_owner and acc.max_level < 20:
            return await i.response.send_message(
                "Presets run at fixed intensities, so they're only available when "
                "your limit is the full 20.", ephemeral=True)
        await i.response.send_message("Pick a preset:", view=PresetView(self.s), ephemeral=True)

    @discord.ui.button(emoji="🔄", label="Refresh", style=discord.ButtonStyle.secondary, row=4)
    async def refresh(self, i, b):
        if await guard(i, self.s):
            await i.response.defer()
            await i.edit_original_response(embed=panel_embed(self.s), view=PanelView(self.s))


class PresetView(discord.ui.View):
    def __init__(self, s: Session):
        super().__init__(timeout=300)
        self.s = s
        for name, emoji in PRESETS.items():
            btn = discord.ui.Button(label=name.title(), emoji=emoji,
                                    style=discord.ButtonStyle.primary)
            btn.callback = self._make(name)
            self.add_item(btn)

    def _make(self, name):
        async def cb(i: discord.Interaction):
            if i.user.id != self.s.controller:
                return await i.response.send_message("Not yours.", ephemeral=True)
            acc = get_access(self.s.owner, self.s.controller)
            if not acc:
                return await i.response.send_message("⛔ No access.", ephemeral=True)
            await i.response.defer(ephemeral=True)
            dur = effective_duration(self.s, acc, self.s.duration or 15)
            kw = dict(command="Preset", name=name, timeSec=dur)
            if self.s.toy:
                kw["toy"] = self.s.toy
            res = await lovense.command(self.s.owner, **kw)
            msg = f"{PRESETS[name]} **{name.title()}** for {dur}s" if ok(res) \
                else f"⚠️ {res.get('message') or res}"
            await i.followup.send(msg, ephemeral=True)
        return cb


class TimingModal(discord.ui.Modal, title="⏱️ Timing"):
    def __init__(self, s: Session):
        super().__init__()
        self.s = s
        self.dur = discord.ui.TextInput(label="Run for (seconds, 0 = until stopped)",
                                        default=str(s.duration), max_length=5)
        self.run = discord.ui.TextInput(label="Loop: seconds ON (0 = no loop)",
                                        default=str(s.loop_run), max_length=4, required=False)
        self.pause = discord.ui.TextInput(label="Loop: seconds OFF",
                                          default=str(s.loop_pause), max_length=4, required=False)
        for t in (self.dur, self.run, self.pause):
            self.add_item(t)

    async def on_submit(self, i: discord.Interaction):
        try:
            self.s.duration = max(0, int(self.dur.value or 0))
            self.s.loop_run = max(0, int(self.run.value or 0))
            self.s.loop_pause = max(0, int(self.pause.value or 0))
        except ValueError:
            return await i.response.send_message("Numbers only please.", ephemeral=True)
        await i.response.defer()
        err = await push(self.s) if any(self.s.levels.values()) else None
        await i.edit_original_response(embed=panel_embed(self.s, err), view=PanelView(self.s))


class PatternModal(discord.ui.Modal, title="🎼 Custom pattern"):
    def __init__(self, s: Session):
        super().__init__()
        self.s = s
        self.strengths = discord.ui.TextInput(
            label="Strengths 0-20, separated by ;", placeholder="2;6;12;20;12;6;2", max_length=200)
        self.step = discord.ui.TextInput(label="Step length in ms (min 100)",
                                         default="500", max_length=5)
        self.total = discord.ui.TextInput(label="Total seconds", default="20", max_length=4)
        self.funcs = discord.ui.TextInput(
            label="Functions (Vibrate, Rotate… or blank = Vibrate)",
            required=False, max_length=60)
        for t in (self.strengths, self.step, self.total, self.funcs):
            self.add_item(t)

    async def on_submit(self, i: discord.Interaction):
        acc = get_access(self.s.owner, self.s.controller)
        if not acc:
            return await i.response.send_message("⛔ No access.", ephemeral=True)
        try:
            vals = [int(x) for x in re.split(r"[;,\s]+", self.strengths.value.strip()) if x]
            step = max(100, int(self.step.value))
            total = max(1, int(self.total.value))
        except ValueError:
            return await i.response.send_message("Strengths/step/total must be numbers.",
                                                 ephemeral=True)
        if not vals:
            return await i.response.send_message("Give at least one strength.", ephemeral=True)
        vals = [clamp("Vibrate", v, acc.max_level) for v in vals[:50]]
        wanted = [f.strip().title() for f in re.split(r"[,;\s]+", self.funcs.value or "") if f.strip()]
        avail = session_funcs(self.s)
        chosen = [f for f in wanted if f in avail] or ["Vibrate" if "Vibrate" in avail else avail[0]]
        letters = "".join(LETTER[f] for f in chosen)
        total = effective_duration(self.s, acc, total)
        kw = dict(command="Pattern", rule=f"V:1;F:{letters};S:{step}#",
                  strength=";".join(map(str, vals)), timeSec=total)
        if self.s.toy:
            kw["toy"] = self.s.toy
        await i.response.defer()
        res = await lovense.command(self.s.owner, **kw)
        err = None if ok(res) else f"⚠️ Lovense said: {res.get('message') or res}"
        await i.edit_original_response(embed=panel_embed(self.s, err or
                                       f"🎼 Pattern started ({len(vals)} steps, {total}s)"),
                                       view=PanelView(self.s))


async def open_panel(i: discord.Interaction, owner: int):
    """Respond to an interaction with a control panel for `owner`'s toys."""
    acc = get_access(owner, i.user.id)
    if not acc:
        return await i.response.send_message(
            f"You don't have access to **{name_of(owner)}**'s toys yet.",
            view=AskView(owner, i.user.id), ephemeral=True)
    if not toys_ready(owner):
        msg = ("You haven't connected any toys yet — hit **Connect my toys**."
               if owner == i.user.id else f"**{name_of(owner)}** has no toys connected right now.")
        return await i.response.send_message(msg, ephemeral=True)
    s = Session(owner=owner, controller=i.user.id)
    s.func = session_funcs(s)[0]
    await i.response.send_message(embed=panel_embed(s), view=PanelView(s), ephemeral=True)


# ---------------------------------------------------------------- permissions UI

class GrantModal(discord.ui.Modal, title="🔑 Set limits"):
    def __init__(self, owner: int, controller: int, request_msg: Optional[discord.Message] = None):
        super().__init__()
        self.owner, self.controller, self.request_msg = owner, controller, request_msg
        self.lvl = discord.ui.TextInput(label="Max intensity (1-20)", default="10", max_length=2)
        self.mins = discord.ui.TextInput(label="Max minutes per command (0 = no limit)",
                                         default="10", max_length=3)
        self.hours = discord.ui.TextInput(label="Access expires after hours (0 = never)",
                                          default="24", max_length=4)
        for t in (self.lvl, self.mins, self.hours):
            self.add_item(t)

    async def on_submit(self, i: discord.Interaction):
        try:
            lvl = max(1, min(20, int(self.lvl.value)))
            mins = max(0, int(self.mins.value))
            hrs = max(0, int(self.hours.value))
        except ValueError:
            return await i.response.send_message("Numbers only please.", ephemeral=True)
        db.grant(self.owner, self.controller, lvl, mins, hrs)
        exp = f"for {hrs}h" if hrs else "until you revoke it"
        await i.response.send_message(
            f"✅ <@{self.controller}> can now control your toys (max {lvl}/20, "
            f"{mins or '∞'} min per command) {exp}.", ephemeral=True)
        if self.request_msg:
            try:
                await self.request_msg.edit(content="✅ Approved.", embed=None, view=None)
            except discord.HTTPException:
                pass
        try:
            u = await bot.fetch_user(self.controller)
            await u.send(f"✅ **{i.user.display_name}** gave you control of their toys. "
                         f"Use `/control` to open the panel.")
        except (discord.Forbidden, discord.HTTPException):
            pass


def perms_embed(owner: int) -> discord.Embed:
    e = discord.Embed(title="🔐 Who can control my toys",
                      colour=discord.Colour.from_str("#7b5cff"))
    locked = db.locked(owner)
    e.description = ("🔒 **Control is LOCKED** — nobody but you can send commands.\n"
                     if locked else "🔓 Control is open to the people below.\n")
    rows = db.grants(owner)
    if not rows:
        e.description += "\nNobody has access yet."
    for g in rows:
        exp = f"<t:{int(g['expires_at'])}:R>" if g["expires_at"] else "never"
        e.add_field(name=name_of(g["controller"]),
                    value=f"<@{g['controller']}>\nmax **{g['max_level']}**/20 • "
                          f"{g['max_minutes'] or '∞'} min • expires {exp}", inline=False)
    return e


class PermsView(discord.ui.View):
    def __init__(self, owner: int):
        super().__init__(timeout=900)
        self.owner = owner
        add = discord.ui.UserSelect(placeholder="➕ Give someone control…", row=0)

        async def on_add(i: discord.Interaction):
            if i.user.id != self.owner:
                return await i.response.send_message("Not yours.", ephemeral=True)
            u = add.values[0]
            if u.bot or u.id == self.owner:
                return await i.response.send_message("Pick a real person other than yourself.",
                                                     ephemeral=True)
            await i.response.send_modal(GrantModal(self.owner, u.id))
        add.callback = on_add
        self.add_item(add)

        rows = db.grants(owner)
        if rows:
            sel = discord.ui.Select(
                placeholder="🗑️ Revoke access…", row=1,
                options=[discord.SelectOption(label=f"Revoke {name_of(g['controller'])}"[:100],
                                              value=str(g["controller"])) for g in rows[:25]])

            async def on_revoke(i: discord.Interaction):
                if i.user.id != self.owner:
                    return await i.response.send_message("Not yours.", ephemeral=True)
                db.revoke(self.owner, int(sel.values[0]))
                await i.response.edit_message(embed=perms_embed(self.owner),
                                              view=PermsView(self.owner))
            sel.callback = on_revoke
            self.add_item(sel)

        locked = db.locked(owner)
        lock = discord.ui.Button(
            label="Unlock control" if locked else "Lock all control",
            emoji="🔓" if locked else "🔒",
            style=discord.ButtonStyle.success if locked else discord.ButtonStyle.danger, row=2)

        async def on_lock(i: discord.Interaction):
            if i.user.id != self.owner:
                return await i.response.send_message("Not yours.", ephemeral=True)
            now_locked = not db.locked(self.owner)
            db.set_locked(self.owner, now_locked)
            if now_locked:
                await stop(self.owner)
            await i.response.edit_message(embed=perms_embed(self.owner),
                                          view=PermsView(self.owner))
        lock.callback = on_lock
        self.add_item(lock)


class AskView(discord.ui.View):
    """Shown to someone who tried to control a person who hasn't granted access."""
    def __init__(self, owner: int, controller: int):
        super().__init__(timeout=300)
        self.owner, self.controller = owner, controller

    @discord.ui.button(label="Ask for access", emoji="📨", style=discord.ButtonStyle.primary)
    async def ask(self, i: discord.Interaction, b: discord.ui.Button):
        key = (self.owner, self.controller)
        if time.time() - ask_cooldown.get(key, 0) < 60:
            return await i.response.send_message("You just asked — give them a minute.",
                                                 ephemeral=True)
        ask_cooldown[key] = time.time()
        e = discord.Embed(title="📨 Control request",
                          description=f"**{i.user.display_name}** (<@{i.user.id}>) is asking to "
                                      f"control your toys. You choose their limits.",
                          colour=discord.Colour.gold())
        view = RequestView(self.owner, self.controller)
        try:
            owner_user = await bot.fetch_user(self.owner)
            view.message = await owner_user.send(embed=e, view=view)
            where = "by DM"
        except (discord.Forbidden, discord.HTTPException):
            if i.channel is None:
                return await i.response.send_message("Couldn't reach them.", ephemeral=True)
            view.message = await i.channel.send(content=f"<@{self.owner}>", embed=e, view=view)
            where = "in this channel"
        await i.response.edit_message(content=f"📨 Request sent {where}.", view=None)


class RequestView(discord.ui.View):
    def __init__(self, owner: int, controller: int):
        super().__init__(timeout=3600)
        self.owner, self.controller = owner, controller
        self.message: Optional[discord.Message] = None

    async def _owner_only(self, i):
        if i.user.id != self.owner:
            await i.response.send_message("This request isn't for you.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Approve…", emoji="✅", style=discord.ButtonStyle.success)
    async def approve(self, i, b):
        if await self._owner_only(i):
            await i.response.send_modal(GrantModal(self.owner, self.controller, i.message))

    @discord.ui.button(label="Deny", emoji="✖️", style=discord.ButtonStyle.danger)
    async def deny(self, i, b):
        if await self._owner_only(i):
            await i.response.edit_message(content="❌ Denied.", embed=None, view=None)


# ---------------------------------------------------------------- hub (persistent)

def hub_embed() -> discord.Embed:
    e = discord.Embed(
        title="💞 Lovense Remote — in Discord",
        description=("**Connect my toys** — pair Lush 4 / Domi / Ridge (or any Lovense toy) "
                     "by scanning a QR code right here.\n"
                     "**My toys** — your own control panel.\n"
                     "**Control someone** — open a panel for a person who has allowed you.\n"
                     "**Permissions** — choose who can control you, with limits. "
                     "You can lock everything instantly.\n"
                     "**Stop** — stops your toys immediately."),
        colour=discord.Colour.from_str("#e0457b"))
    e.set_footer(text="Control is always opt-in and revocable.")
    return e


class ControlTargetView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)
        sel = discord.ui.UserSelect(placeholder="Whose toys?")

        async def cb(i: discord.Interaction):
            u = sel.values[0]
            if u.bot:
                return await i.response.send_message("Bots don't have toys 🙂", ephemeral=True)
            await open_panel(i, u.id)
        sel.callback = cb
        self.add_item(sel)


class Hub(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Connect my toys", emoji="🔗", style=discord.ButtonStyle.success,
                       custom_id="lv:connect")
    async def connect(self, i: discord.Interaction, b):
        await i.response.defer(ephemeral=True)
        try:
            data = await lovense.qr(i.user.id, i.user.display_name)
        except Exception as e:
            return await i.edit_original_response(content=f"⚠️ Couldn't reach Lovense: {e}")
        if not data.get("qr"):
            return await i.edit_original_response(
                content="⚠️ Lovense didn't return a QR code. Check the developer token.")
        e = discord.Embed(
            title="🔗 Pair your toys",
            description=("1. Turn your toys on and connect them in the **Lovense Remote** app.\n"
                         "2. In the app, choose the option to **scan a QR code** "
                         "(menu wording varies by app version).\n"
                         "3. Scan the code below. This message updates when you're connected.\n\n"
                         "_This code is for your account only — don't share it._"),
            colour=discord.Colour.from_str("#3fbf7f"))
        e.set_image(url=data["qr"])
        if data.get("code"):
            e.add_field(name="Pairing code", value=f"`{data['code']}`")
        pending[i.user.id] = i
        await i.edit_original_response(embed=e)

    @discord.ui.button(label="My toys", emoji="🎛️", style=discord.ButtonStyle.primary,
                       custom_id="lv:mine")
    async def mine(self, i, b):
        await open_panel(i, i.user.id)

    @discord.ui.button(label="Control someone", emoji="👥", style=discord.ButtonStyle.primary,
                       custom_id="lv:other")
    async def other(self, i, b):
        await i.response.send_message("Choose who you want to control:",
                                      view=ControlTargetView(), ephemeral=True)

    @discord.ui.button(label="Permissions", emoji="🔐", style=discord.ButtonStyle.secondary,
                       custom_id="lv:perms")
    async def perms(self, i, b):
        await i.response.send_message(embed=perms_embed(i.user.id),
                                      view=PermsView(i.user.id), ephemeral=True)

    @discord.ui.button(label="Stop", emoji="🛑", style=discord.ButtonStyle.danger,
                       custom_id="lv:stop")
    async def stop_all(self, i, b):
        await i.response.defer(ephemeral=True)
        err = await stop(i.user.id)
        await i.followup.send(err or "🛑 Stopped.", ephemeral=True)


# ---------------------------------------------------------------- slash commands

@bot.tree.command(name="lovense", description="Open your Lovense menu")
async def lovense_cmd(i: discord.Interaction):
    await i.response.send_message(embed=hub_embed(), view=Hub(), ephemeral=True)


@bot.tree.command(name="control", description="Open a control panel for someone who allowed you")
@app_commands.describe(user="Whose toys (leave empty for your own)")
async def control_cmd(i: discord.Interaction, user: Optional[discord.User] = None):
    await open_panel(i, (user or i.user).id)


@bot.tree.command(name="stop", description="Immediately stop your toys")
async def stop_cmd(i: discord.Interaction):
    await i.response.defer(ephemeral=True)
    err = await stop(i.user.id)
    await i.followup.send(err or "🛑 Stopped.", ephemeral=True)


@bot.tree.command(name="lovense_hub", description="Post the permanent Lovense menu in this channel")
@app_commands.default_permissions(manage_guild=True)
async def hub_cmd(i: discord.Interaction):
    await i.response.send_message(embed=hub_embed(), view=Hub())


# ---------------------------------------------------------------- Lovense callback webhook

def connected_embed(uid: int) -> discord.Embed:
    toys = db.toys(uid)
    e = discord.Embed(title="✅ Connected!" if toys else "⚠️ Paired, but no toys yet",
                      colour=discord.Colour.green() if toys else discord.Colour.orange())
    e.description = ("\n".join(toy_line(t) for t in toys.values()) if toys else
                     "Turn your toys on in the Lovense Remote app and keep it open.")
    if toys:
        e.set_footer(text="Use /lovense → My toys to start.")
    return e


async def on_callback(request: web.Request) -> web.Response:
    if not hmac.compare_digest(request.match_info["key"], CALLBACK_KEY):
        return web.Response(status=403)
    try:
        data = await request.json()
        uid = int(data["uid"])
    except Exception:
        return web.Response(status=400)
    toys = data.get("toys") or {}
    if isinstance(toys, list):
        toys = {t.get("id", str(n)): t for n, t in enumerate(toys)}
    db.set_toys(uid, toys)
    log.info("callback uid=%s toys=%s", uid, [t.get("name") for t in toys.values()])
    inter = pending.get(uid)
    if inter:
        try:
            await inter.edit_original_response(embed=connected_embed(uid), view=None)
            if toys:
                pending.pop(uid, None)
        except discord.HTTPException:
            pending.pop(uid, None)
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- startup

@bot.event
async def setup_hook():
    await lovense.start()
    bot.add_view(Hub())
    app = web.Application()
    app.add_routes([web.post("/lovense/callback/{key}", on_callback),
                    web.get("/health", lambda r: web.Response(text="ok"))])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await bot.tree.sync()
    log.info("Callback server on :%s", PORT)


@bot.event
async def on_ready():
    log.info("Logged in as %s", bot.user)


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
