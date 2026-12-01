"""Serve explicitly shared decks with separate editing and audience capabilities."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
import sqlite3
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from collaboration_room import Room, check_model, SLIDE_ID, TOKEN
from editor_library import MAX_BYTES as MAX_LIBRARY

MAX_MODEL = 32 * 1024 * 1024
ROOM_PATH = re.compile(r"/(edit|audience)/([a-f0-9]{48})/(.*)")
CSP = (
    "default-src 'none'; script-src 'self'; worker-src blob:; style-src 'self' 'unsafe-inline' data:; "
    "img-src 'self' data: blob:; font-src 'self' data:; media-src data:; "
    "frame-src 'self' about: https://embed.figma.com https://www.figma.com https://www.youtube-nocookie.com; connect-src 'self'; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)

class CollaborationServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, store, resources):
        host = ipaddress.IPv4Address(address)
        if not (host.is_loopback or host.is_private) or host.is_unspecified or host.is_multicast:
            raise ValueError("공유 주소는 이 컴퓨터의 사설 IPv4 주소여야 합니다.")
        super().__init__((str(host), 0), CollaborationHandler)
        self.host = f"{host}:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.rooms = {}
        self.store = store
        self.resources = resources
        self.lock = Lock()

    def create(self, document):
        model = check_model(document)
        with self.lock:
            if len(self.rooms) >= 24:
                raise ValueError("활성 공유방을 종료한 뒤 다시 시작해 주세요.")
            room = Room(model, self.store)
            for capability in (room.owner, room.editor, room.audience):
                self.rooms[capability] = room
        return {"owner": f"{self.origin}/edit/{room.owner}/", "editor": f"{self.origin}/edit/{room.editor}/",
                "audience": f"{self.origin}/audience/{room.audience}/"}

    def end(self, room):
        with self.lock, room.condition:
            room.closed = True
            for capability in (room.owner, room.editor, room.audience):
                self.rooms.pop(capability, None)
            room.notify()


class CollaborationHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def log_message(self, _format, *_args):
        return

    def send_data(self, code, payload, content_type="application/json"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        for key, value in (("Content-Type", content_type), ("Content-Length", str(len(data))),
                           ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
                           ("X-Content-Type-Options", "nosniff"), ("Content-Security-Policy", CSP)):
            self.send_header(key, value)
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def route(self):
        try:
            path = urlsplit(self.path)
        except ValueError:
            self.send_data(400, {})
            return None
        origins = self.headers.get_all("Origin", [])
        if self.headers.get_all("Host", []) != [self.server.host] or (
            (origins or self.command == "POST") and origins != [self.server.origin]
        ):
            self.send_data(403, {})
            return None
        match = ROOM_PATH.fullmatch(path.path) if not (path.scheme or path.netloc) else None
        if match:
            kind, capability, action = match.groups()
            with self.server.lock:
                room = self.server.rooms.get(capability)
            if room and ((capability == room.audience) == (kind == "audience")):
                return kind, capability, action, room, parse_qs(path.query)
        self.send_data(404, {})
        return None

    def do_GET(self):
        route = self.route()
        if not route:
            return
        kind, capability, action, room, query = route
        if action == "component-library":
            if kind != "edit":
                self.send_data(403, {})
                return
            try:
                self.send_data(200, {"ok": True, **room.library.get()})
            except (ValueError, OSError, sqlite3.Error):
                self.send_data(503, {})
            return
        if action == "state":
            try:
                cursor = int(query.get("after", ["-1"])[0])
                revision = int(query.get("revision", ["-1"])[0])
            except ValueError:
                self.send_data(400, {})
                return
            value = room.state(cursor, revision, kind == "audience", capability == room.owner)
            metadata = {"editor": f"{self.server.origin}/edit/{room.editor}/",
                        "audience": f"{self.server.origin}/audience/{room.audience}/"} if capability == room.owner else None
            if value is None:
                self.send_data(404, {})
            else:
                self.send_data(200, {**value, "owner": metadata})
            return
        filename = action or ("editor-audience.html" if kind == "audience" else "index.html")
        asset = self.server.resources.get(filename)
        if asset is None:
            self.send_data(404, {})
            return
        mime, data = asset
        self.send_data(200, data, mime)

    def read_payload(self, limit):
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0]):
            raise ValueError
        length = int(lengths[0])
        if length > limit or self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            raise ValueError
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError
        return payload

    def do_POST(self):
        route = self.route()
        if not route:
            return
        kind, capability, action, room, _query = route
        try:
            limits = {"document": MAX_MODEL, "component-library": MAX_LIBRARY, "voice": 32768}
            payload = self.read_payload(limits.get(action, 8192) if kind == "edit" else 8192)
            if action == "voice" and kind == "edit":
                self.send_data(200, room.voice_action(payload))
                return
            if action == "spotlight" and kind == "edit":
                self.send_data(200, room.spotlight_action(payload, capability == room.owner))
                return
            if action == "presence" and kind == "edit":
                self.send_data(200, {"editor": room.record_presence(payload)})
                return
            if action == "comments" and kind == "edit":
                self.send_data(200, room.comment(payload))
                return
            if action == "component-library" and kind == "edit":
                self.send_data(200, {"ok": True, **room.library.publish(payload)})
                return
            if action == "document" and kind == "edit" and type(payload.get("revision")) is int:
                result = room.update(check_model(payload.get("document")), payload["revision"])
                state = room.state(revision=payload["revision"] + 1 if result else -1)
                self.send_data(200 if result else 409, state or {})
                return
            if action == "end" and capability == room.owner:
                self.server.end(room)
                result = True
            elif action == "live" and kind == "edit":
                slide, step = payload.get("slide"), payload.get("step")
                result = room.present(None if slide is None else {"slide": slide, "step": step, "reveal": payload.get("reveal") is True,
                                                               "started": payload.get("started"), "settled": payload.get("settled") is True},
                                      payload.get("session"), capability == room.owner, payload.get("epoch")) if (
                    slide is None or isinstance(slide, str) and SLIDE_ID.fullmatch(slide) and type(step) is int and -1 <= step <= 99
                ) else None
            elif action == "vote" and kind == "audience":
                identity, voter, option = (payload.get(key) for key in ("poll", "voter", "option"))
                result = room.vote(identity, voter, option) if (
                    isinstance(identity, str) and isinstance(voter, str) and TOKEN.fullmatch(voter) and type(option) is int
                ) else None
            elif action == "activity-vote" and kind == "audience":
                slide, identity, voter, option = (payload.get(key) for key in ("slide", "widget", "voter", "option"))
                result = room.interact(slide, identity, voter=voter, option=option) if (
                    isinstance(slide, str) and SLIDE_ID.fullmatch(slide) and
                    isinstance(identity, str) and TOKEN.fullmatch(identity)
                    and isinstance(voter, str) and TOKEN.fullmatch(voter)
                    and "option" in payload and (option is None or type(option) is int)
                ) else None
            elif action == "activity-close" and capability == room.owner:
                slide, identity, closed = (payload.get(key) for key in ("slide", "widget", "closed"))
                result = room.interact(slide, identity, closed=closed) if (
                    isinstance(slide, str) and SLIDE_ID.fullmatch(slide) and isinstance(identity, str) and TOKEN.fullmatch(identity) and type(closed) is bool
                ) else None
            else:
                self.send_data(403, {})
                return
            self.send_data(200 if result else 400, {"ok": bool(result)})
        except PermissionError:
            self.send_data(403, {})
        except (OSError, sqlite3.Error):
            self.send_data(503, {})
        except (ValueError, UnicodeError, RecursionError, OverflowError):
            self.send_data(400, {})
