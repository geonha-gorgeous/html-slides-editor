"""Validate data submitted to the slide editor's local bridge."""

import re
from uuid import UUID

MAX_HTML_BYTES = 32 * 1024 * 1024
MAX_SMALL_BODY_BYTES = 65536
MAX_DOCUMENT_BODY_BYTES = MAX_HTML_BYTES + 1048576
MAX_MESSAGE_LENGTH = 8000
COMMENT_DOCUMENT_KEY = re.compile(r"(?:original-v[\d-]+|import-(?:[a-f0-9]{64}|[a-f0-9-]{36}))", re.I)
COMMENT_SLIDE_ID = re.compile(r"[a-zA-Z0-9_-]{1,150}")


def _text(value, limit, *, allow_empty=False):
    """Keep bounded UTF-8 strings and exclude the CLI's unsupported null byte."""
    if not isinstance(value, str) or len(value) > limit or "\x00" in value or not (allow_empty or value.strip()):
        raise ValueError
    value.encode("utf-8")
    return value


def _revision(value):
    """Keep the exact canonical revision token across write and conditional clear."""
    if not isinstance(value, str) or len(value) != 36 or str(UUID(value)) != value:
        raise ValueError
    return value


def _document(payload):
    """Accept the portable editor export as data, with no caller-selected paths."""
    if not isinstance(payload, dict):
        raise ValueError
    html = _text(payload.get("html"), MAX_HTML_BYTES)
    if not html.lstrip()[:15].lower().startswith("<!doctype html>") or 'id="html-slides-document"' not in html:
        raise ValueError
    if len(html.encode("utf-8")) > MAX_HTML_BYTES:
        raise ValueError
    return {
        "documentKey": _text(payload.get("documentKey"), 4096),
        "title": _text(payload.get("title"), 512),
        "filename": _text(payload.get("filename"), 1024),
        "html": html,
    }


def directions(payload):
    """Retain compatibility with message-only requests from the existing editor."""
    message = _text(payload.get("message"), MAX_MESSAGE_LENGTH)
    snapshot = payload.get("snapshot")
    return message, _document(snapshot) if snapshot is not None else None


def draft(payload):
    """Validate read, write, and compare-and-clear operations on one draft."""
    action = payload.get("action")
    if action not in ("read", "write", "clear"):
        raise ValueError
    key = _text(payload.get("key"), 4096)
    value = _text(payload.get("value"), 3000, allow_empty=True) if action == "write" else None
    revision = _revision(payload.get("revision")) if action != "read" else None
    compare_revision = action == "write" and "expectedRevision" in payload
    expected_revision = payload.get("expectedRevision") if compare_revision else None
    if expected_revision is not None:
        _revision(expected_revision)
    return action, key, value, revision, compare_revision, expected_revision


def recovery(payload):
    """Validate recovery metadata and round-trippable HTML on write."""
    action = payload.get("action")
    if action not in ("list", "read", "write", "clear"):
        raise ValueError
    key = _text(payload.get("documentKey"), 4096) if action != "list" else None
    document = _document(payload) if action == "write" else None
    revision = _revision(payload.get("revision")) if action in ("write", "clear") else None
    return action, key, document, revision


def personal_comments(payload):
    """Validate the local slide document before changing a thread."""
    key = _text(payload.get("documentKey"), 100)
    slides = payload.get("slides")
    command = payload.get("command")
    if (not COMMENT_DOCUMENT_KEY.fullmatch(key) or not isinstance(slides, list) or not 1 <= len(slides) <= 500
            or any(not isinstance(slide, str) or not COMMENT_SLIDE_ID.fullmatch(slide) for slide in slides)
            or not isinstance(command, dict)):
        raise ValueError
    operation = command.get("op")
    if operation not in ("read", "create", "reply", "resolve"):
        raise ValueError
    if operation in ("create", "reply"):
        command = {**command, "text": _text(command.get("text"), 1500),
                   "author": "00000000-0000-0000-0000-000000000000"}
    return key, set(slides), command


def recent_decks(payload):
    """Bound a private recent-deck index entry and its inert editor model."""
    action = payload.get("action")
    if action == "list":
        return action, None, None, None
    if action == "read":
        key = _text(payload.get("key"), 100)
        if not COMMENT_DOCUMENT_KEY.fullmatch(key):
            raise ValueError
        return action, key, None, None
    entry = payload.get("entry")
    if action != "write" or not isinstance(entry, dict):
        raise ValueError
    key = _text(entry.get("key"), 100)
    title = _text(entry.get("title"), 512)
    count, updated_at = entry.get("count"), entry.get("updatedAt")
    color = entry.get("color")
    if (not COMMENT_DOCUMENT_KEY.fullmatch(key) or type(count) is not int or not 1 <= count <= 500
            or type(updated_at) is not int or not 0 < updated_at < 10**14
            or not isinstance(color, str) or not re.fullmatch(r"#[\da-fA-F]{6}", color)):
        raise ValueError
    model = _text(payload.get("model"), MAX_HTML_BYTES)
    if not model.startswith('{"format":"html-slides/1",') or len(model.encode("utf-8")) > MAX_HTML_BYTES:
        raise ValueError
    return action, key, (title, count, updated_at, color), model
