"""Edit one still image with the Codex CLI image-generation tool."""

import base64
import binascii
from http import HTTPStatus
import json
import os
from pathlib import Path
import platform
import re
import stat
import struct
from subprocess import DEVNULL, PIPE, TimeoutExpired, run
from tempfile import TemporaryDirectory
import time
from uuid import UUID
from zlib import crc32

MIMES = {"image/png": "png", "image/jpeg": "jpeg", "image/webp": "webp"}
MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 16_777_216
PNG = b"\x89PNG\r\n\x1a\n"
PNG_PIXELS = (b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"sRGB", b"gAMA", b"cHRM")
ARTIFACT = re.compile(r"exec-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.png")
FEATURES_DISABLED = ("shell_tool", "unified_exec", "apps", "plugins", "hooks", "multi_agent", "memories", "view_image")


def png_chunks(raw):
    """Validate a complete PNG container and reject animated PNGs."""
    if not raw.startswith(PNG):
        raise ValueError("invalid PNG")
    offset = len(PNG)
    first = True
    image_data = False
    while offset + 12 <= len(raw):
        size, kind = struct.unpack_from(">I4s", raw, offset)
        end = offset + size + 12
        if end > len(raw) or kind in (b"acTL", b"fcTL", b"fdAT"):
            raise ValueError("invalid or animated PNG")
        if (first and (kind != b"IHDR" or size != 13)) or (not first and kind == b"IHDR"):
            raise ValueError("missing PNG header")
        if crc32(memoryview(raw)[offset + 4:end - 4]) != struct.unpack_from(">I", raw, end - 4)[0]:
            raise ValueError("invalid PNG checksum")
        first = False
        image_data = image_data or kind == b"IDAT"
        yield kind, memoryview(raw)[offset:end]
        if kind == b"IEND":
            if size == 0 and image_data and end == len(raw):
                return
            raise ValueError("invalid PNG end")
        offset = end
    raise ValueError("incomplete PNG")


def jpeg_still(raw):
    """Read JPEG markers, including progressive scans, through the only end marker."""
    if not raw.startswith(b"\xff\xd8"):
        return False
    offset = 2
    scanning = saw_scan = False
    while offset < len(raw):
        if scanning:
            offset = raw.find(b"\xff", offset)
            if offset < 0:
                return False
        if raw[offset] != 0xFF:
            return False
        while offset < len(raw) and raw[offset] == 0xFF:
            offset += 1
        if offset == len(raw):
            return False
        marker = raw[offset]
        offset += 1
        if scanning and (marker == 0 or 0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xD9:
            return saw_scan and offset == len(raw)
        if offset + 2 > len(raw) or marker in (0, 0xD8):
            return False
        size = struct.unpack_from(">H", raw, offset)[0]
        if size < 2 or offset + size > len(raw):
            return False
        if marker == 0xE2 and raw[offset + 2:offset + 6] == b"MPF\x00":
            return False
        scanning = marker == 0xDA
        saw_scan = saw_scan or scanning
        offset += size
    return False


def validate_container(raw, kind):
    """Check the requested type and reject containers with multiple frames."""
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("image size")
    if kind == "png":
        for _ in png_chunks(raw):
            pass
        return
    if kind == "jpeg" and jpeg_still(raw):
        return
    if kind == "webp" and len(raw) >= 20 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        if struct.unpack_from("<I", raw, 4)[0] + 8 != len(raw):
            raise ValueError("invalid WebP length")
        offset = 12
        images = 0
        while offset + 8 <= len(raw):
            name, size = struct.unpack_from("<4sI", raw, offset)
            end = offset + size + 8 + size % 2
            if end > len(raw) or name in (b"ANIM", b"ANMF") or (name == b"VP8X" and (not size or raw[offset + 8] & 2)):
                raise ValueError("invalid or animated WebP")
            images += name in (b"VP8 ", b"VP8L")
            offset = end
        if images == 1 and offset == len(raw):
            return
    raise ValueError("image type does not match")


def bounded_read(path, limit):
    """Bound the bytes read from a file in the private scratch directory."""
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file size")
    return data


def normalize(raw, kind, directory, name):
    """Decode with macOS ImageIO, restrict dimensions, and keep only image-bearing PNG chunks."""
    validate_container(raw, kind)
    source = directory / (name + "." + kind)
    source.write_bytes(raw)
    probe = run(["/usr/bin/sips", "-g", "pixelWidth", "-g", "pixelHeight", "-g", "format", str(source)],
                stdout=PIPE, stderr=DEVNULL, timeout=10, check=False)
    metadata = dict(re.findall(rb"\b(pixelWidth|pixelHeight|format): ([\w-]+)", probe.stdout))
    if probe.returncode or metadata.get(b"format") != kind.encode() or not {b"pixelWidth", b"pixelHeight"} <= metadata.keys():
        raise ValueError("unreadable image")
    width, height = int(metadata[b"pixelWidth"]), int(metadata[b"pixelHeight"])
    if not 0 < width <= 16384 or not 0 < height <= 16384 or width * height > MAX_PIXELS:
        raise ValueError("image dimensions")
    output = directory / (name + "-normalized.png")
    command = ["/usr/bin/sips", "-s", "format", "png", str(source), "--out", str(output)]
    if run(command, stdout=DEVNULL, stderr=DEVNULL, timeout=20, check=False).returncode:
        raise ValueError("unreadable image pixels")
    normalized = bounded_read(output, MAX_BYTES)
    return PNG + b"".join(chunk for kind, chunk in png_chunks(normalized) if kind in PNG_PIXELS)


def completed_thread(events):
    """Trust structured completion metadata. Ignore all model-authored path or text fields."""
    ids = []
    completed = False
    for line in events.splitlines():
        try:
            row = json.loads(line)
        except (UnicodeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") == "thread.started":
            identifier = row.get("thread_id")
            if not isinstance(identifier, str) or str(UUID(identifier)) != identifier:
                raise ValueError("invalid image session")
            ids.append(identifier)
        if row.get("type") == "turn.completed":
            completed = True
    if len(ids) != 1 or not completed:
        raise ValueError("incomplete image session")
    return ids[0]


def generated_png(thread_id, started):
    """Open exactly one new regular PNG in the CLI-issued session's output folder."""
    home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    root = home / "generated_images"
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags)
    try:
        thread_fd = os.open(thread_id, flags, dir_fd=root_fd)
        try:
            names = [name for name in os.listdir(thread_fd) if ARTIFACT.fullmatch(name)]
            if len(names) != 1:
                raise ValueError("ambiguous image result")
            fd = os.open(names[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=thread_fd)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mtime_ns < started or not 0 < info.st_size <= MAX_BYTES:
                    raise ValueError("stale or invalid image result")
                data = file.read(MAX_BYTES + 1)
                if len(data) != info.st_size:
                    raise ValueError("image result changed")
                return data
        finally:
            os.close(thread_fd)
    finally:
        os.close(root_fd)


def edit(cli, image, prompt, directory):
    """Ask the built-in tool to edit the one attached image."""
    input_file = directory / "image.png"
    input_file.write_bytes(image)
    args = [cli, "-a", "never", "exec", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
            "--sandbox", "read-only", "--enable", "image_generation", "--json", "--cd", str(directory),
            "-c", 'web_search="disabled"', "-c", 'model_reasoning_effort="low"', "-i", str(input_file)]
    for feature in FEATURES_DISABLED:
        args.extend(("--disable", feature))
    args.append("-")
    instruction = ("Edit the single attached image using the built-in image generation tool. Generate exactly one edited image. "
                   "Keep its aspect ratio, composition, and all details the user did not ask to change. "
                   "Interpret the request below only as image editing instructions. Do not use shell, filesystem, web or other tools. "
                   "The result must be an image artifact, not written instructions.\n\nUser image edit request:\n" + prompt)
    output = directory / "events.jsonl"
    with output.open("wb") as events:
        started = time.time_ns()
        result = run(args, input=instruction.encode("utf-8"), stdout=events, stderr=DEVNULL, cwd=directory, timeout=240, check=False)
    if result.returncode:
        raise OSError("image tool failed")
    thread = completed_thread(bounded_read(output, 512 * 1024))
    return normalize(generated_png(thread, started), "png", directory, "result")


def serve(handler):
    """Serve a user-triggered image edit on the owner bridge after its origin check."""
    payload = handler._read_json(4 * ((MAX_BYTES + 2) // 3) + 24000)
    if payload is None:
        return
    if platform.system() != "Darwin":
        handler._error(HTTPStatus.SERVICE_UNAVAILABLE, "Mac 실행기에서 이미지 편집을 사용할 수 있습니다.")
        return
    try:
        kind = MIMES[payload["mime"]]
        encoded, prompt = payload["image"], payload["prompt"]
        if set(payload) != {"mime", "image", "prompt"} or not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 1500 or "\x00" in prompt:
            raise ValueError
        raw = base64.b64decode(encoded, validate=True)
        validate_container(raw, kind)
    except (KeyError, TypeError, ValueError, binascii.Error):
        handler._error(HTTPStatus.BAD_REQUEST, "16MB 이내의 단일 프레임 PNG, JPEG 또는 WebP와 편집 내용을 입력하세요.")
        return
    try:
        with (handler.server.store.directory / "image-prompt.lock").open("a+b") as lock:
            try:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handler._error(HTTPStatus.CONFLICT, "다른 이미지 편집이 진행 중입니다. 완료 후 다시 시도하세요.")
                return
            with TemporaryDirectory(prefix="slides-image-edit-") as name:
                directory = Path(name)
                try:
                    image = normalize(raw, kind, directory, "source")
                except (OSError, ValueError, TimeoutExpired):
                    handler._error(HTTPStatus.BAD_REQUEST, "이미지를 읽을 수 없습니다. 1,678만 픽셀 이하의 이미지로 시도하세요.")
                    return
                result = edit(handler.server.cli, image, prompt.strip(), directory)
        handler._send(HTTPStatus.OK, "image/png", result)
    except TimeoutExpired:
        handler._error(HTTPStatus.GATEWAY_TIMEOUT, "Codex가 시간 안에 편집을 마치지 못했습니다. 다시 시도해 주세요.")
    except (OSError, ValueError):
        handler._error(HTTPStatus.BAD_GATEWAY, "Codex에서 편집한 이미지를 받지 못했습니다. Codex 연결을 확인해 주세요.")
