"""Maintain a shared document, its revocable capabilities, and audience voting state."""

import json
import re
from secrets import token_hex
from tempfile import NamedTemporaryFile
from pathlib import Path
from threading import Condition
from time import time
from uuid import uuid4

from editor_library import ComponentLibrary
from collaboration_activity import Activities, widgets
from collaboration_comments import Comments
from collaboration_presence import Presence
from collaboration_spotlight import Spotlight
from collaboration_voice import Voice

TOKEN = re.compile(r"[a-f0-9-]{36}")
SLIDE_ID = re.compile(r"[A-Za-z0-9_-]{1,150}")


def check_model(model):
    """Bound room documents and require stable deck identifiers."""
    if not isinstance(model, dict) or model.get("format") != "html-slides/1":
        raise ValueError
    title, slides = model.get("title"), model.get("slides")
    if not isinstance(title, str) or len(title) > 512 or not isinstance(slides, list) or not 1 <= len(slides) <= 500:
        raise ValueError
    ids = set()
    for slide in slides:
        if not isinstance(slide, dict) or not isinstance(slide.get("html"), str):
            raise ValueError
        identity = slide.get("id")
        if not isinstance(identity, str) or not SLIDE_ID.fullmatch(identity) or identity in ids:
            raise ValueError
        ids.add(identity)
        if not isinstance(slide.get("title"), str) or not isinstance(slide.get("presentation", {}), (dict, type(None))):
            raise ValueError
    return model


def audience_model(model):
    """Remove private notes, source metadata, and component definitions from the audience response."""
    allowed = ("id", "layoutId", "theme", "title", "section", "className", "case", "html")
    slides = []
    previous_section = object()
    starts_row = True
    for source in model["slides"]:
        section = source.get("section", "")
        if previous_section != section:
            starts_row = True
            previous_section = section
        settings = source.get("presentation") or {}
        if settings.get("skip") is True:
            continue
        slide = {name: source[name] for name in allowed if name in source}
        slide["presentation"] = {key: settings[key] for key in ("transition", "duration", "direction", "curve", "delay", "number", "poll", "prototype") if key in settings}
        prototype_options = settings.get("prototypeOptions")
        if isinstance(prototype_options, dict):
            ratio = prototype_options.get("ratio")
            if not isinstance(ratio, str) or not re.fullmatch(r"[1-9]\d{0,3}:[1-9]\d{0,3}", ratio):
                ratio = "16:9"
            audience = prototype_options.get("audience") is not False
            slide["presentation"]["prototypeOptions"] = {"ratio": ratio, "audience": audience}
            if not audience:
                slide["presentation"].pop("prototype", None)
        if starts_row:
            slide["startsNumberRow"] = True
            starts_row = False
        style = settings.get("numberStyle")
        if settings.get("number") is True and isinstance(style, dict):
            public_style = {
                "scope": "row" if style.get("scope") == "row" else "deck",
                "total": style.get("total") is True,
                "format": "parentheses" if style.get("format") == "parentheses" else "slash",
            }
            for axis in ("x", "y"):
                value = style.get(axis)
                if type(value) in (int, float) and 0 <= value <= 100:
                    public_style[axis] = value
            slide["presentation"]["numberStyle"] = public_style
        if cards := widgets(settings):
            slide["presentation"]["widgets"] = cards
        slides.append(slide)
    return {"format": model["format"], "title": model["title"], "slides": slides}


class Room:
    """Serialize concurrent writes and wake subscribers only when state changes."""

    def __init__(self, model, store):
        self.condition = Condition()
        self.model = model
        self.public = audience_model(model)
        self.revision = self.event = 1
        self.live = None
        self.votes = {}
        self.activities = Activities()
        self.comments = Comments()
        self.presence = Presence()
        self.spotlight = Spotlight()
        self.voice = Voice()
        self.closed = False
        self.store = store
        self.recovery_key = "import-" + str(uuid4())
        directory = store.directory / "room-libraries" / self.recovery_key
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.library = ComponentLibrary(directory)
        self.activity_file = directory / "activity.json"
        self.activity_identity = str(uuid4())
        previous = model.get("documentKey")
        if isinstance(previous, str) and re.fullmatch(r"import-[a-f0-9-]{36}", previous):
            prior = store.directory / "room-libraries" / previous / "activity.json"
            if prior.is_file():
                try:
                    snapshot = json.loads(prior.read_text(encoding="utf-8"))
                    self.activities.restore(snapshot["activities"])
                    self.votes = snapshot["legacy"]
                    self.activity_identity = snapshot["identity"]
                except (KeyError, TypeError, ValueError, OSError):
                    self.activities, self.votes = Activities(), {}
                else:
                    self.persist_activity()
        self.archive(model)
        self.owner, self.editor, self.audience = (token_hex(24) for _ in range(3))

    def persist_activity(self):
        snapshot = {"identity": self.activity_identity, "legacy": self.votes, "activities": self.activities.snapshot()}
        temp = None
        try:
            with NamedTemporaryFile("w", dir=self.activity_file.parent, encoding="utf-8", delete=False) as target:
                temp = Path(target.name)
                json.dump(snapshot, target, ensure_ascii=False, separators=(",", ":"))
            temp.replace(self.activity_file)
        finally:
            if temp:
                temp.unlink(missing_ok=True)

    def archive(self, model):
        """Keep accepted collaborative edits recoverable from the private local launcher."""
        data = json.dumps({**model, "documentKey": self.recovery_key}, ensure_ascii=False, separators=(",", ":"))
        data = data.replace("<", "\\u003c")
        html = '<!doctype html><script id="html-slides-document" type="application/json">' + data + '</script>'
        title = model["title"]
        name = re.sub(r'[\\/:*?"<>|]', "-", title)[:90] + "-공유본.html"
        self.store.recovery("write", self.recovery_key,
                            {"title": "공유본 · " + title, "filename": name, "html": html}, str(uuid4()))

    def state(self, cursor=-1, revision=-1, public=False, owner=False):
        with self.condition:
            if cursor == self.event and not self.closed:
                self.condition.wait_for(lambda: self.event != cursor or self.closed, timeout=8)
            if self.closed:
                return None
            results = self.results()
            if public and results and not self.live["reveal"]:
                results = None
            value = {"event": self.event, "revision": self.revision, "live": self.live, "results": results,
                     "activities": self.activity_results(), "activityIdentity": self.activity_identity}
            if self.live:
                value["motionElapsed"] = max(0, int(time() * 1000) - self.live["started"])
            if not public:
                value["commentVersion"] = self.comments.version
                value["presence"] = self.presence.snapshot()
                self.spotlight.expire(value["presence"])
                value["spotlight"] = self.spotlight.snapshot()
            if owner:
                value["activityHistory"] = self.activity_history()
            if revision != self.revision:
                value["document"] = self.public if public else self.model
            return value

    def voice_action(self, data):
        with self.condition:
            token = data.get("session")
            editor = self.spotlight.sessions.get(token) if isinstance(token, str) else None
            if self.closed or editor is None:
                raise PermissionError
            return self.voice.action(editor, data)

    def spotlight_action(self, data, owner):
        with self.condition:
            if self.closed:
                raise ValueError
            if data.get("op") == "join":
                return self.spotlight.enroll(data.get("author"), self.comments.people)
            result = self.spotlight.action(data, owner, self.presence.snapshot())
            self.notify()
            return result

    def record_presence(self, payload):
        with self.condition:
            if self.closed:
                raise ValueError
            sender = self.presence.record(payload, {s["id"] for s in self.model["slides"]}, self.comments.people)
            self.notify()
            return sender

    def comment(self, payload):
        with self.condition:
            if self.closed:
                raise ValueError
            previous = self.comments.version
            value = self.comments.apply(payload, {slide["id"] for slide in self.model["slides"]})
            if self.comments.version != previous:
                self.notify()
            return value

    def update(self, model, revision):
        with self.condition:
            if self.closed:
                return None
            if revision != self.revision:
                return False
            self.archive(model)
            self.model = model
            self.public = audience_model(model)
            self.revision += 1
            self.notify()
            return True

    def present(self, value, token=None, owner=True, epoch=None):
        with self.condition:
            if not self.spotlight.can_present(token, owner, epoch):
                raise PermissionError
            if self.closed:
                return None
            if value is not None:
                now = int(time() * 1000)
                started = value.get("started")
                if self.live and (self.live["slide"], self.live["step"]) == (value["slide"], value["step"]):
                    started = self.live["started"]
                elif type(started) is not int or not now - 30000 <= started <= now + 500:
                    started = now
                value = {**value, "started": min(now, started)}
            self.live = value
            self.notify()
            return True

    def active_poll(self):
        if not self.live:
            return None
        for slide in self.public["slides"]:
            if slide["id"] == self.live["slide"]:
                return slide["presentation"].get("poll")
        return None

    def results(self):
        poll = self.active_poll()
        if not isinstance(poll, dict) or not isinstance(poll.get("choices"), list):
            return None
        identity = poll.get("id")
        if not isinstance(identity, str) or not TOKEN.fullmatch(identity):
            return None
        counts = [0] * min(len(poll["choices"]), 8)
        for option in self.votes.get(identity, {}).values():
            if option < len(counts):
                counts[option] += 1
        return {"id": identity, "counts": counts}

    def vote(self, identity, voter, option):
        with self.condition:
            results = self.results()
            if self.closed or not results or identity != results["id"] or not 0 <= option < len(results["counts"]):
                return None
            if identity not in self.votes and len(self.votes) >= 200:
                return None
            entries = self.votes.setdefault(identity, {})
            if voter not in entries and len(entries) >= 1000:
                return None
            entries[voter] = option
            self.persist_activity()
            self.notify()
            return True

    def active_widgets(self):
        if not self.live:
            return []
        slide = next((slide for slide in self.public["slides"] if slide["id"] == self.live["slide"]), None)
        return slide["presentation"].get("widgets", []) if slide else []

    def activity_results(self):
        if not self.live:
            return []
        return self.activities.results(self.live["slide"], self.active_widgets())

    def activity_history(self):
        history = []
        for slide in self.public["slides"]:
            slide_id = slide["id"]
            cards = [widget for widget in slide["presentation"].get("widgets", [])
                     if (slide_id, widget["id"]) in self.activities.responses]
            for widget, row in zip(cards, self.activities.results(slide_id, cards, include_hidden=True)):
                if row["total"] and "counts" in row:
                    history.append({"slide": slide["id"], "widget": widget, "result": row})
        return history

    def interact(self, slide, identity, voter=None, option=None, closed=None):
        with self.condition:
            if self.closed or not self.live or slide != self.live["slide"]:
                return False
            widget = next((widget for widget in self.active_widgets() if widget["id"] == identity), None)
            if not widget:
                return False
            changed = (self.activities.reveal(slide, widget, closed) if voter is None
                       else self.activities.vote(slide, widget, voter, option))
            if changed:
                self.persist_activity()
                self.notify()
            return changed

    def notify(self):
        self.event += 1
        self.condition.notify_all()


