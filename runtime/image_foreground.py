"""Run the system Vision foreground mask on this Mac without sending image data off-device."""
import base64
import binascii
import platform
import shutil
import struct
import subprocess
import tempfile
from http import HTTPStatus
from pathlib import Path
from threading import Lock, Semaphore

_build = Lock()
_jobs = Semaphore(1)
_dir = None
SWIFT = Path(__file__).with_suffix('.swift')
LIMIT = 24 * 1024 * 1024


def available():
    version = platform.mac_ver()[0].split('.')[0]
    return platform.system() == 'Darwin' and version.isdigit() and int(version) >= 14 and shutil.which('swiftc') is not None


def program():
    global _dir
    with _build:
        if _dir is None:
            folder = tempfile.TemporaryDirectory(prefix='slides-foreground-')
            try:
                subprocess.run(['swiftc', '-O', str(SWIFT), '-o', str(Path(folder.name) / 'foreground')],
                               check=True, timeout=90, capture_output=True)
            except (OSError, subprocess.SubprocessError):
                folder.cleanup()
                raise
            _dir = folder
        return str(Path(_dir.name) / 'foreground')


def serve(handler):
    body = handler._read_json(LIMIT)
    if body is None:
        return
    if body.get('action') == 'capabilities':
        handler._json(HTTPStatus.OK, {'vision': available()})
        return
    if not available():
        handler._error(HTTPStatus.SERVICE_UNAVAILABLE, '이 Mac에서 전경 인식을 사용할 수 없습니다.')
        return
    try:
        raw = base64.b64decode(body['png'], validate=True)
        if body.get('action') != 'mask' or raw[:8] != b'\x89PNG\r\n\x1a\n' or raw[12:16] != b'IHDR':
            raise ValueError
        width, height = struct.unpack('>II', raw[16:24])
        if max(width, height) > 16384 or not width or not height or width * height > 16777216:
            raise ValueError
    except (KeyError, TypeError, ValueError, binascii.Error, struct.error):
        handler._error(HTTPStatus.BAD_REQUEST, '지원하는 크기의 PNG 이미지를 선택하세요.')
        return
    if not _jobs.acquire(timeout=10):
        handler._error(HTTPStatus.TOO_MANY_REQUESTS, '다른 이미지의 전경을 인식하고 있습니다. 잠시 후 다시 시도하세요.')
        return
    try:
        result = subprocess.run([program()], input=raw, capture_output=True, timeout=60)
        if result.returncode or not result.stdout.startswith(b'\x89PNG'):
            handler._error(HTTPStatus.UNPROCESSABLE_ENTITY, '피사체를 구분하지 못했습니다. 가장자리 배경색 방식을 사용할 수 있습니다.')
        else:
            handler._send(HTTPStatus.OK, 'image/png', result.stdout)
    except (OSError, subprocess.SubprocessError):
        handler._error(HTTPStatus.SERVICE_UNAVAILABLE, 'Mac의 전경 인식을 실행할 수 없습니다.')
    finally:
        _jobs.release()
