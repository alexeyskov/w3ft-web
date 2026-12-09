"""The launcher's chat: ready-made phrases only, no free text.

A message carries a phrase identifier (chat_phrases.json), which every page
shows in its own language, the sender's nickname and a colour from a fixed
palette. Nicknames are Latin letters and digits, nothing offensive
(names.py), and may repeat: they are labels, not accounts. A page with a
live connection to a public lobby ("Public lobby N") may also announce the LAN
game its player hosts: the server names the lobby itself from that connection,
so a page cannot invent one. Games in lobbies that players created and in room
codes are not announced. An announcement is removed as soon as the game can
no longer be joined: it started or was cancelled, its session ended, or its
host left the lobby (the relay tells, game_closed). The last 50 messages are
kept, also across restarts (chat.json in WC3_CHAT_DIR), and cleared every
Monday at 00:00 Moscow time.
"""
from __future__ import annotations

import asyncio
from collections import deque
import datetime
import json
import logging
import os
from pathlib import Path
import threading
import time
import unicodedata

from aiohttp import WSMsgType, web

from .names import NAME_LENGTH, clean_name, offensive
from .relay import Relay

PHRASES = json.loads((Path(__file__).with_name("chat_phrases.json")).read_text(encoding="utf-8"))
PHRASE_IDS = frozenset(phrase["id"] for group in PHRASES["groups"] for phrase in group["phrases"])
# Warcraft's player colours; each page picks its own shade for a dark background.
COLORS = ("red", "blue", "teal", "purple", "yellow", "orange", "green", "pink",
          "gray", "lightblue", "darkgreen", "brown")
HISTORY = 50
# The week of the history starts on Monday at 00:00 in Moscow (UTC+3, no daylight saving).
MOSCOW = datetime.timezone(datetime.timedelta(hours=3), "MSK")
log = logging.getLogger(__name__)


def week_of(timestamp):
    """The Monday (Moscow time) that starts the week of a Unix time."""
    day = datetime.datetime.fromtimestamp(timestamp, MOSCOW).date()
    return day - datetime.timedelta(days=day.weekday())


def next_week(timestamp):
    """The Unix time of the next Monday 00:00 in Moscow."""
    return datetime.datetime.combine(week_of(timestamp) + datetime.timedelta(days=7), datetime.time(), MOSCOW).timestamp()


def clean_text(value, limit):
    """The text without surrounding spaces, or None when it is not acceptable."""
    if not isinstance(value, str):
        return None
    value = unicodedata.normalize("NFC", value).strip()
    if not 1 <= len(value) <= limit or "|" in value:
        return None
    if any(unicodedata.category(char)[0] == "C" for char in value):
        return None
    return value


class Chat:
    def __init__(self, relay: Relay | None = None, history: int = HISTORY, max_connections: int = 4096,
                 heartbeat: float = 30, phrase_interval: float = 2.0, phrase_burst: int = 6,
                 burst_window: float = 30.0, game_interval: float = 20.0, clock=time.monotonic,
                 directory=None, wall=time.time, save_delay: float = 1.0):
        self.relay = relay
        self.history = deque(maxlen=history)
        self.sockets: set[web.WebSocketResponse] = set()
        self.max_connections = max_connections
        self.heartbeat = heartbeat
        self.phrase_interval, self.phrase_burst, self.burst_window = phrase_interval, phrase_burst, burst_window
        self.game_interval = game_interval
        self.clock, self.wall = clock, wall
        self.next_id = 1
        # The history on disk: written a moment after a change (a burst is one
        # write), off the event loop, so relay traffic never waits for the disk.
        self.path = Path(directory) / "chat.json" if directory else None
        self.save_delay = save_delay
        self.version = self.saved_version = 0
        self.saving = None
        self.write_lock = threading.Lock()
        self.write_failed = False
        # Ids of the game announcements made through each relay connection.
        self.hosted: dict[web.WebSocketResponse, list[int]] = {}
        self.tasks: set[asyncio.Task] = set()
        self.week = week_of(wall())
        self.load()

    @staticmethod
    def restore(item):
        """A stored phrase, checked again: phrases and filters may have changed.
        Game announcements are not restored: a restart closed every LAN game."""
        if not isinstance(item, dict) or type(item.get("id")) is not int or type(item.get("time")) is not int:
            return None
        if item.get("kind") != "phrase" or item.get("phrase") not in PHRASE_IDS:
            return None
        if clean_name(item.get("name")) is None or item.get("color") not in COLORS:
            return None
        return {"id": item["id"], "time": item["time"], "kind": "phrase", "name": item["name"],
                "color": item["color"], "phrase": item["phrase"]}

    def load(self):
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("Cannot read the chat history; it starts empty", exc_info=True)
            return
        if not isinstance(data, dict):
            return
        if type(data.get("nextId")) is int and data["nextId"] > 0:
            self.next_id = data["nextId"]
        messages = data.get("messages")
        if data.get("week") != self.week.isoformat() or not isinstance(messages, list):
            self.version = 1  # last week's history: the file is rewritten empty
            return
        for item in messages[-self.history.maxlen:]:
            message = self.restore(item)
            if message is not None:
                self.history.append(message)
                self.next_id = max(self.next_id, message["id"] + 1)

    def snapshot(self):
        return {"week": self.week.isoformat(), "nextId": self.next_id, "messages": list(self.history)}

    def write(self, version, data):
        """Runs in a worker thread; an older snapshot never replaces a newer one."""
        with self.write_lock:
            if version <= self.saved_version:
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                temporary = self.path.with_name(self.path.name + ".partial")
                temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(temporary, self.path)
            except OSError:
                if not self.write_failed:
                    log.warning("Cannot save the chat history; the chat keeps working in memory", exc_info=True)
                self.write_failed = True
                return
            self.write_failed = False
            self.saved_version = version

    def changed(self):
        self.version += 1
        if self.path is not None and (self.saving is None or self.saving.done()):
            self.saving = asyncio.get_running_loop().create_task(self.save_later())

    async def save_later(self):
        await asyncio.sleep(self.save_delay)
        while self.saved_version < self.version:
            version = self.version
            await asyncio.to_thread(self.write, version, self.snapshot())
            if self.saved_version < version:
                break  # the disk failed; the next change tries again

    async def flush(self):
        if self.saving is not None and not self.saving.done():
            self.saving.cancel()
            await asyncio.gather(self.saving, return_exceptions=True)
        if self.path is not None and self.saved_version < self.version:
            await asyncio.to_thread(self.write, self.version, self.snapshot())

    async def renew(self):
        """A new week clears the history, in open pages too (a new welcome)."""
        week = week_of(self.wall())
        if week == self.week:
            return
        self.week, had_messages = week, bool(self.history)
        self.history.clear()
        self.hosted.clear()
        self.changed()
        if had_messages:
            await self.broadcast(json.dumps(self.welcome(), ensure_ascii=False))

    def game_closed(self, socket, reason=None):
        """Relay hook (synchronous, quick): the LAN game hosted through this
        relay connection can no longer be joined, so its announcement goes,
        from the history and from open pages."""
        ids = self.hosted.pop(socket, None)
        removed = [message for message in self.history if ids and message["id"] in ids]
        if not removed:
            return
        for message in removed:
            self.history.remove(message)
        self.changed()
        task = asyncio.get_running_loop().create_task(
            self.broadcast(json.dumps({"type": "remove", "ids": [message["id"] for message in removed]})))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def broadcast(self, text):
        await asyncio.gather(*(self.send(socket, text) for socket in list(self.sockets)))

    async def weekly(self):
        while True:
            # At most an hour at a time: a changed clock or a suspended host catches up.
            await asyncio.sleep(min(3600.0, max(1.0, next_week(self.wall()) - self.wall() + 1)))
            await self.renew()

    async def lifecycle(self, app):
        if self.saved_version < self.version:
            self.changed()
        task = asyncio.create_task(self.weekly())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await self.flush()

    def welcome(self):
        return {"type": "welcome", "phrases": PHRASES, "colors": list(COLORS), "nameLength": NAME_LENGTH,
                "messages": list(self.history)}

    def lobby(self, token):
        """The public lobby of a live relay connection, or None (also for
        created lobbies and room codes: their games stay out of the chat)."""
        if self.relay is None or not isinstance(token, str) or len(token) > 64 or not self.relay.has_presence_token(token):
            return None
        socket = self.relay.presence_tokens[token]
        for key, room in self.relay.rooms.items():
            if socket in room.peers.values():
                return {"id": key, "shared": room.shared} if room.shared else None
        return None

    def message(self, data):
        """A validated message to publish, or None."""
        if not isinstance(data, dict):
            return None
        name, color = clean_name(data.get("name")), data.get("color")
        if name is None or color not in COLORS:
            return None
        if data.get("type") == "say":
            if data.get("phrase") not in PHRASE_IDS:
                return None
            return {"kind": "phrase", "name": name, "color": color, "phrase": data["phrase"]}
        if data.get("type") == "game":
            game, map_name = clean_text(data.get("game"), 64), clean_text(data.get("map"), 96)
            lobby = self.lobby(data.get("token"))
            # The game's name is typed in the game, a map's comes from its file.
            if game is None or map_name is None or lobby is None or offensive(game) or offensive(map_name):
                return None
            return {"kind": "game", "name": name, "color": color, "game": game, "map": map_name, "lobby": lobby}
        return None

    async def publish(self, message, host=None):
        """host: the relay connection of an announced game (game_closed removes it)."""
        await self.renew()
        if host is not None and host.closed:
            return  # the host left meanwhile
        message = {"id": self.next_id, "time": int(self.wall() * 1000), **message}
        self.next_id += 1
        self.history.append(message)
        if host is not None:
            self.hosted.setdefault(host, []).append(message["id"])
        self.changed()
        await self.broadcast(json.dumps({"type": "message", "message": message}, ensure_ascii=False))

    @staticmethod
    async def send(socket, text):
        try:
            async with asyncio.timeout(2):
                await socket.send_str(text)
        except (TimeoutError, ConnectionError, RuntimeError):
            if not socket.closed:
                await socket.close()

    async def connect(self, request):
        Relay.check_origin(request)
        if len(self.sockets) >= self.max_connections:
            raise web.HTTPServiceUnavailable(text="Too many chat connections")
        socket = web.WebSocketResponse(max_msg_size=1024, heartbeat=self.heartbeat)
        await socket.prepare(request)
        self.sockets.add(socket)
        recent, last_game, received = deque(), float("-inf"), deque()
        try:
            await self.renew()
            await self.send(socket, json.dumps(self.welcome(), ensure_ascii=False))
            async for frame in socket:
                if frame.type != WSMsgType.TEXT:
                    break
                now = self.clock()
                # More than 20 frames in 10 s is not a person choosing phrases.
                received.append(now)
                while received and now - received[0] > 10:
                    received.popleft()
                if len(received) > 20:
                    await socket.close(code=1008, message=b"Rate limit")
                    break
                try:
                    data = json.loads(frame.data)
                except ValueError:
                    data = None
                message = self.message(data)
                if message is None:
                    await self.send(socket, json.dumps({"type": "rejected"}))
                    continue
                host = None
                if message["kind"] == "game":
                    if now - last_game < self.game_interval:
                        await self.send(socket, json.dumps({"type": "rejected", "reason": "rate"}))
                        continue
                    last_game = now
                    host = self.relay.presence_tokens.get(data["token"])
                else:
                    while recent and now - recent[0] > self.burst_window:
                        recent.popleft()
                    if (recent and now - recent[-1] < self.phrase_interval) or len(recent) >= self.phrase_burst:
                        await self.send(socket, json.dumps({"type": "rejected", "reason": "rate"}))
                        continue
                    recent.append(now)
                await self.publish(message, host)
        finally:
            self.sockets.discard(socket)
        return socket

    async def shutdown(self, app):
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await asyncio.gather(*(socket.close(code=1001, message=b"Server stopping") for socket in list(self.sockets)))
