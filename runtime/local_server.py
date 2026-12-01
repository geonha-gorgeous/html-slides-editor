"""Serve the local HTML slide editor and queue explicit review directions in Codex."""

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import sqlite3
from subprocess import DEVNULL, PIPE, TimeoutExpired, run
from threading import Lock, Thread
from urllib.parse import urlsplit

import bridge_payload
import owner_room
import presenter_note_draft
from collaboration_server import CollaborationServer, MAX_MODEL

ROOT = Path(__file__).resolve().parent.parent
DIRECTIONS_PATH = "/api/directions"
DRAFTS_PATH = "/api/direction-drafts"
RECOVERY_PATH = "/api/editor-recovery"
PERSONAL_COMMENTS_PATH = "/api/personal-comments"
RECENT_DECKS_PATH = "/api/recent-decks"
LIBRARY_PATH = "/api/component-library"
ROOM_PATH = "/api/shared-room"
LIBRARY_LIMIT = 12 * 1024 * 1024
CONTENT_POLICY = (
    "default-src 'none'; script-src 'self'; worker-src blob:; style-src 'self' 'unsafe-inline' data:; "
    "img-src 'self' data: blob:; font-src 'self' data:; media-src data:; frame-src 'self' about: https://embed.figma.com https://www.figma.com https://www.youtube-nocookie.com; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


class EditorServer(ThreadingHTTPServer):
    """Bind one editor instance to a single, explicitly selected Codex thread."""

    daemon_threads = True

    def __init__(self, cli, thread_id, thread_title, port, store, collaboration):
        super().__init__(("127.0.0.1", port), EditorHandler)
        self.cli = cli
        self.store = store
        self.collaboration = collaboration
        self.resources = collaboration.resources
        self.network_room_server = None
        self.room_lock = Lock()
        from editor_library import ComponentLibrary
        self.library = ComponentLibrary(store.directory)
        self.thread_id = thread_id
        self.thread_title = thread_title
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.queue_lock = Lock()
        self.note_draft_lock = Lock()
        self.deck_prompt_lock = Lock()

    def create_room(self, payload):
        """Start an isolated private-network share listener only on an explicit room request."""
        if payload.get("network") is not True or not self.collaboration.host.startswith("127."):
            return self.collaboration.create(payload.get("document"))
        with self.room_lock:
            if self.network_room_server is None:
                # A UDP route lookup selects the primary IPv4 interface without sending a packet.
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.connect(("192.0.2.1", 9))
                    address = probe.getsockname()[0]
                if address.startswith("127."):
                    raise OSError("No private network interface")
                server = CollaborationServer(address, self.store, self.resources)
                Thread(target=server.serve_forever, daemon=True).start()
                self.network_room_server = server
            return self.network_room_server.create(payload.get("document"))

    def stop_network_rooms(self):
        if self.network_room_server is not None:
            self.network_room_server.shutdown()
            self.network_room_server.server_close()


class EditorHandler(BaseHTTPRequestHandler):
    """Accept directions only from the browser origin serving this editor."""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, _format, *_args):
        # Do not retain request details or user directions in the terminal log.
        return

    def _send(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CONTENT_POLICY)
        try:
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # The browser can close while a draft or recovery request commits.
            pass

    def _json(self, status, value):
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", payload)

    def _error(self, status, message):
        self._json(status, {"error": message})

    def _check_origin(self, require_origin=False):
        host = self.headers.get_all("Host", [])
        origin = self.headers.get_all("Origin", [])
        if host == [self.server.host] and (
            origin == [self.server.origin] or (not origin and not require_origin)
        ):
            return True
        self._error(HTTPStatus.FORBIDDEN, "이 편집기에서 보낸 요청만 처리할 수 있습니다.")
        return False

    def _path(self):
        try:
            address = urlsplit(self.path)
        except ValueError:
            return ""
        return address.path if not address.scheme and not address.netloc else ""

    def do_GET(self):
        if not self._check_origin():
            return

        path = self._path()
        owner = owner_room.ROUTE.fullmatch(path)
        if owner:
            owner_room.serve(self, owner)
            return
        if path == DIRECTIONS_PATH:
            self._json(HTTPStatus.OK, {
                "threadId": self.server.thread_id if self.server.cli else None,
                "threadTitle": self.server.thread_title if self.server.cli else None,
                "message": self.direction_setup_message(),
            })
            return

        if path == LIBRARY_PATH:
            try:
                self._json(HTTPStatus.OK, self.server.library.get())
            except (OSError, ValueError):
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, "공유 라이브러리를 열 수 없습니다.")
            return

        filename = "index.html" if path in {"/", "/index.html"} else path.removeprefix("/")
        asset = self.server.resources.get(filename)
        if asset:
            self._send(HTTPStatus.OK, *asset)
            return
        self._error(HTTPStatus.NOT_FOUND, "요청한 파일을 찾을 수 없습니다.")

    do_HEAD = do_GET

    def _read_json(self, limit):
        """Read a bounded UTF-8 JSON object with an explicit content length."""
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "요청 형식을 확인해 주세요.")
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0]):
            self._error(HTTPStatus.BAD_REQUEST, "요청의 길이를 확인할 수 없습니다.")
            return None
        length = int(lengths[0])
        if length > limit:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "요청 내용이 너무 큽니다.")
            return None
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError
            return payload
        except TimeoutError:
            self._error(HTTPStatus.REQUEST_TIMEOUT, "요청을 받는 데 시간이 초과됐습니다.")
        except (ValueError, UnicodeError, RecursionError):
            self._error(HTTPStatus.BAD_REQUEST, "요청 내용을 확인해 주세요.")
        return None

    def direction_setup_message(self):
        if not self.server.cli:
            return "Codex CLI를 설치한 뒤 --thread 옵션으로 받을 대화를 지정해 주세요."
        if not self.server.thread_id:
            return "python3 run.py --thread <대화 UUID>로 실행하면 이곳에서 보낼 수 있습니다."
        return ""

    def do_POST(self):
        """Keep all draft, recovery, and send requests on the editor's own origin."""
        if not self._check_origin(require_origin=True):
            return
        path = self._path()
        if path in ("/api/image-prompt", "/api/presenter-note-draft", "/api/deck-prompt") and not self.server.cli:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "이 기능에는 로그인한 Codex CLI가 필요합니다.")
            return
        if path == DIRECTIONS_PATH and (not self.server.cli or not self.server.thread_id):
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, self.direction_setup_message())
            return
        if path == "/api/image-foreground":
            import image_foreground
            image_foreground.serve(self)
            return
        if path == "/api/image-prompt":
            import slide_image_prompt
            slide_image_prompt.serve(self)
            return
        if path == "/api/presenter-note-draft":
            presenter_note_draft.serve(self)
            return
        if path == "/api/deck-prompt":
            import slide_deck_prompt
            slide_deck_prompt.serve(self)
            return
        owner = owner_room.ROUTE.fullmatch(path)
        if owner:
            payload = self._read_json({"document": MAX_MODEL, "voice": 32768}.get(owner[2], 8192))
            if payload is not None:
                owner_room.serve(self, owner, payload)
            return
        if path not in (DIRECTIONS_PATH, DRAFTS_PATH, RECOVERY_PATH, PERSONAL_COMMENTS_PATH, RECENT_DECKS_PATH, LIBRARY_PATH, ROOM_PATH):
            self._error(HTTPStatus.NOT_FOUND, "요청한 기능을 찾을 수 없습니다.")
            return
        limits = {DRAFTS_PATH: bridge_payload.MAX_SMALL_BODY_BYTES, PERSONAL_COMMENTS_PATH: 96_000,
                  LIBRARY_PATH: LIBRARY_LIMIT, ROOM_PATH: MAX_MODEL}
        limit = limits.get(path, bridge_payload.MAX_DOCUMENT_BODY_BYTES)
        payload = self._read_json(limit)
        if payload is None:
            return
        try:
            if path == DRAFTS_PATH:
                result = self.server.store.draft(self.server.thread_id or "local", *bridge_payload.draft(payload))
            elif path == RECOVERY_PATH:
                result = self.server.store.recovery(*bridge_payload.recovery(payload))
            elif path == PERSONAL_COMMENTS_PATH:
                result = self.server.store.personal_comments(*bridge_payload.personal_comments(payload))
            elif path == RECENT_DECKS_PATH:
                result = self.server.store.recent_decks(*bridge_payload.recent_decks(payload))
            elif path == LIBRARY_PATH:
                result = self.server.library.publish(payload)
            elif path == ROOM_PATH:
                result = self.server.create_room(payload)
            else:
                self._send_direction(*bridge_payload.directions(payload))
                return
            self._json(HTTPStatus.OK, {"ok": True, **result})
        except (ValueError, UnicodeError):
            self._error(HTTPStatus.BAD_REQUEST, "요청 내용을 확인해 주세요.")
        except (OSError, sqlite3.Error):
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "편집기 저장 공간을 사용할 수 없습니다.")

    def _send_direction(self, message, snapshot):
        """Keep the previous message-only route and persist an optional export before queueing."""
        if not self.server.queue_lock.acquire(blocking=False):
            self._error(HTTPStatus.CONFLICT, "다른 디렉션을 보내는 중입니다. 잠시 뒤 다시 시도해 주세요.")
            return
        try:
            snapshot_path = self.server.store.snapshot(snapshot) if snapshot is not None else None
            if snapshot_path is not None:
                message += (f"\n\n편집본 HTML 절대 경로\n{snapshot_path}\n"
                            "이 파일에서 위의 페이지와 요소 식별자를 확인해 주세요.")
            self._queue(message, snapshot_path)
        finally:
            self.server.queue_lock.release()

    def _queue(self, message, snapshot_path):
        """Queue a text message in the configured session using the existing CLI."""
        try:
            result = run(
                [self.server.cli, "queue", "--thread", self.server.thread_id, f"--message={message}"],
                cwd=ROOT,
                stdin=DEVNULL,
                stdout=PIPE,
                stderr=PIPE,
                timeout=20,
                check=False,
            )
        except TimeoutExpired:
            self._error(
                HTTPStatus.GATEWAY_TIMEOUT,
                "Codex 응답이 늦습니다. 다시 보내기 전에 대기열에 등록됐는지 확인해 주세요.",
            )
            return
        except OSError:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "Codex 명령을 실행할 수 없습니다.")
            return

        if result.returncode:
            self._error(HTTPStatus.BAD_GATEWAY, "Codex가 해당 대화의 대기열에 디렉션을 등록하지 못했습니다.")
            return
        result = {"ok": True}
        if snapshot_path is not None:
            result["snapshotPath"] = str(snapshot_path)
        self._json(HTTPStatus.OK, result)
