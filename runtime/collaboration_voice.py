"""Targeted signaling for opted-in voice peers. Audio never passes through the room server."""
from time import monotonic
from uuid import uuid4

from collaboration_comments import identity


class Voice:
    def __init__(self):
        self.peers = {}
        self.sequence = 0

    def action(self, actor, data):
        now = monotonic()
        self.peers = {key: peer for key, peer in self.peers.items() if peer["seen"] > now - 25}
        op = data.get("op")
        peer = self.peers.get(actor)
        if op == "join":
            join_id = identity(data.get("attempt"))
            if peer is None or peer["attempt"] != join_id:
                peer = {"attempt": join_id, "call": str(uuid4()), "seen": now, "queue": [], "muted": False}
                self.peers[actor] = peer
            peer["seen"] = now
            return {"editor": actor, "call": peer["call"]}
        if not peer or peer["call"] != data.get("call"):
            raise PermissionError
        if op == "leave":
            del self.peers[actor]
            return {"ok": True}
        peer["seen"] = now
        if op == "mute" and type(data.get("muted")) is bool:
            peer["muted"] = data["muted"]
            return {"ok": True}
        if op == "poll":
            after = data.get("after", 0)
            if type(after) is not int or after < 0:
                raise ValueError
            peer["queue"] = [item for item in peer["queue"] if item["seq"] > after]
            return {"peers": [{"editor": k, "call": p["call"], "muted": p["muted"]}
                              for k, p in self.peers.items() if k != actor],
                    "signals": list(peer["queue"])}
        target = data.get("target")
        other = self.peers.get(target) if type(target) is int else None
        if op != "signal" or not other or actor == target or other["call"] != data.get("targetCall"):
            raise ValueError
        kind, payload = data.get("kind"), data.get("payload")
        if not isinstance(payload, dict):
            raise ValueError
        if kind in ("offer", "answer"):
            sdp = payload.get("sdp")
            if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp) > 24000:
                raise ValueError
            payload = {"type": kind, "sdp": sdp}
        elif kind == "candidate":
            candidate = payload.get("candidate")
            if not isinstance(candidate, str) or len(candidate) > 3000:
                raise ValueError
            payload = {k: payload[k] for k in ("candidate", "sdpMid", "sdpMLineIndex", "usernameFragment") if k in payload}
        else:
            raise ValueError
        if len(other["queue"]) >= 160:
            raise ValueError
        self.sequence += 1
        other["queue"].append({"seq": self.sequence, "from": actor, "call": peer["call"], "kind": kind, "payload": payload})
        return {"ok": True}
