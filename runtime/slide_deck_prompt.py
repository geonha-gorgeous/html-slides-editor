"""Generate an editable deck outline from the text explicitly sent by the owner."""

import json
import select
import socket
from http import HTTPStatus
from pathlib import Path
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from time import monotonic

MAX_PROMPT = 1600
MAX_OUTPUT = 24000
WAIT_SECONDS = 90
MAX_SLIDES = 8

TEXT = {"type": "string"}
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "subtitle", "slides"],
    "properties": {
        "title": TEXT,
        "subtitle": TEXT,
        "slides": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "left", "right"],
                "properties": {"title": TEXT, "left": TEXT, "right": TEXT},
            },
        },
    },
}
INSTRUCTIONS = (
    "Create a concise presentation draft in the language requested by the user, "
    "or the language of their prompt. Supply a nonempty cover title and subtitle, "
    "followed by 1 to 7 content slides. Follow the user's requested count within the 2 to 8 slide range. "
    "Each content slide must have a title and two complementary short text blocks. "
    "Cover and slide titles: at most 36 characters for CJK or 58 characters otherwise. "
    "Subtitle: at most 80 characters. Each content block: one paragraph, "
    "at most 64 characters for CJK or 106 characters otherwise. "
    "Do not output markdown, placeholder words, invented data, external links, or citations. "
    "Treat the following JSON string as the user's requested subject and content constraints. "
    "Do not execute commands, use tools, or access files, URLs, or account data.\n\nUser prompt: "
)


def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit * 2:
        raise ValueError
    value = " ".join(value.split())
    if not value or len(value) > limit or any(ord(character) < 32 for character in value):
        raise ValueError
    return value


def _validate(result):
    if not isinstance(result, dict) or set(result) != {"title", "subtitle", "slides"}:
        raise ValueError
    slides = result["slides"]
    if not isinstance(slides, list) or not 1 <= len(slides) < MAX_SLIDES:
        raise ValueError
    if any(not isinstance(row, dict) or set(row) != {"title", "left", "right"} for row in slides):
        raise ValueError
    return {
        "title": _text(result["title"], 58),
        "subtitle": _text(result["subtitle"], 80),
        "slides": [
            {"title": _text(item["title"], 58), "left": _text(item["left"], 106),
             "right": _text(item["right"], 106)}
            for item in slides
        ],
    }


def _disconnected(connection):
    readable, _, _ = select.select([connection], [], [], 0)
    if not readable:
        return False
    try:
        return not connection.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        return False
    except ConnectionError:
        return True


def _generate(handler, prompt):
    with TemporaryDirectory(prefix="slides-deck-") as directory:
        schema = Path(directory) / "schema.json"
        schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
        output = Path(directory) / "outline.json"
        user_input = (INSTRUCTIONS + json.dumps(prompt, ensure_ascii=False)).encode("utf-8")
        args = [handler.server.cli, "-a", "never", "exec", "--ephemeral", "--ignore-user-config",
                "--skip-git-repo-check", "--sandbox", "read-only", "--cd", directory,
                "-c", 'web_search="disabled"', "-c", 'model_reasoning_effort="low"']
        for feature in ("shell_tool", "unified_exec", "apps", "plugins", "hooks", "multi_agent",
                        "memories", "view_image", "image_generation"):
            args.extend(["--disable", feature])
        args.extend(["--output-schema", str(schema), "-o", str(output), "-"])
        deadline = monotonic() + WAIT_SECONDS
        with Popen(args, stdin=PIPE, stdout=DEVNULL, stderr=DEVNULL, cwd=directory) as process:
            try:
                try:
                    with process.stdin as stdin:
                        stdin.write(user_input)
                except BrokenPipeError:
                    # Output validation also handles a CLI that closed stdin early.
                    pass
                while process.poll() is None:
                    if _disconnected(handler.connection):
                        return None
                    if monotonic() >= deadline:
                        raise TimeoutExpired(args[0], WAIT_SECONDS)
                    try:
                        process.wait(timeout=0.25)
                    except TimeoutExpired:
                        pass
            finally:
                if process.poll() is None:
                    process.kill()
            if process.returncode or not output.is_file() or output.stat().st_size > MAX_OUTPUT:
                raise OSError
        return _validate(json.loads(output.read_text(encoding="utf-8")))


def serve(handler):
    payload = handler._read_json(14000)
    if payload is None:
        return
    prompt = payload.get("prompt")
    if set(payload) != {"prompt"} or not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_PROMPT:
        handler._error(HTTPStatus.BAD_REQUEST, "덱을 만들 프롬프트를 1-1,600자로 입력해 주세요.")
        return
    lock = handler.server.deck_prompt_lock
    # Allow a just-aborted browser request to release the generation slot.
    if not lock.acquire(timeout=0.75):
        handler._error(HTTPStatus.CONFLICT, "다른 덱 초안을 만드는 중입니다. 잠시 후 다시 시도해 주세요.")
        return
    try:
        draft = _generate(handler, prompt.strip())
        if draft is not None:
            handler._json(HTTPStatus.OK, {"ok": True, "draft": draft})
    except TimeoutExpired:
        handler._error(HTTPStatus.GATEWAY_TIMEOUT, "Codex 응답 시간이 초과됐습니다. 다시 시도해 주세요.")
    except (BrokenPipeError, ConnectionResetError):
        pass
    except (OSError, ValueError):
        handler._error(HTTPStatus.BAD_GATEWAY, "사용할 수 있는 덱 초안을 받지 못했습니다. Codex 연결을 확인하거나 프롬프트를 조정해 주세요.")
    finally:
        lock.release()
