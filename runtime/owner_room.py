"""Route the local editing tab to the owner capability of its running collaboration server."""

from http.client import HTTPConnection
import json
import re
from urllib.parse import urlsplit

ROUTE = re.compile(r"/api/owned-room/([a-f0-9]{48})/(state|document|live|end|activity-close|comments|presence|spotlight|voice)")
STATE_QUERY = re.compile(r"revision=-?\d{1,10}")


def serve(handler, match, payload=None):
    """Forward only fixed actions to a room created by this editor process."""
    token, action = match.groups()
    if (handler.command == "GET") != (action == "state"):
        handler._error(405, "지원하지 않는 요청입니다.")
        return
    for server in (handler.server.collaboration, handler.server.network_room_server):
        if server is None:
            continue
        with server.lock:
            room = server.rooms.get(token)
        if room and room.owner == token:
            break
    else:
        handler._error(404, "공유방이 종료됐습니다.")
        return
    path = f"/edit/{token}/{action}"
    if action == "state":
        query = urlsplit(handler.path).query
        if query and not STATE_QUERY.fullmatch(query):
            handler._error(400, "공유 상태 요청을 확인해 주세요.")
            return
        if query:
            path += "?" + query
    headers = {"Origin": server.origin, "Content-Type": "application/json"}
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    connection = HTTPConnection(*server.server_address, timeout=12)
    try:
        connection.request(handler.command, path, body, headers)
        response = connection.getresponse()
        handler._send(response.status, "application/json; charset=utf-8", response.read())
    except OSError:
        handler._error(503, "공유방과 연결할 수 없습니다.")
    finally:
        connection.close()
