"""Per-editor invitations and exclusive presenter control within a shared room."""
from secrets import token_urlsafe
from uuid import uuid4

from collaboration_comments import identity


class Spotlight:
    def __init__(self):
        self.sessions = {}
        self.by_author = {}
        self.lanes = {name: {"lead": None, "request": None, "epoch": 0} for name in ("canvas", "stage")}

    def enroll(self, author, people):
        # The tab's private random author ID never appears in room state or comments.
        author = identity(author)
        if author not in self.by_author:
            editor = people.setdefault(author, len(people) + 1)
            token = token_urlsafe(32)
            self.by_author[author] = token
            self.sessions[token] = editor
        token = self.by_author[author]
        return {"session": token, "editor": self.sessions[token]}

    def snapshot(self):
        return {name: {**lane, "request": dict(lane["request"]) if lane["request"] else None}
                for name, lane in self.lanes.items()}

    def can_present(self, token, owner, epoch):
        lane = self.lanes["stage"]
        if epoch is not None and epoch != lane["epoch"]:
            return False
        if lane["lead"] is None:
            return owner
        return isinstance(token, str) and self.sessions.get(token) == lane["lead"]

    def action(self, data, owner, peers):
        lane_name = data.get("lane")
        token = data.get("session")
        if not isinstance(token, str) or token not in self.sessions or lane_name not in ("canvas", "stage"):
            raise PermissionError
        me = self.sessions[token]
        lane = self.lanes[lane_name]
        operation = data.get("op")
        pending = lane["request"]
        candidates = {p["editor"] for p in peers if lane_name == "canvas" or p.get("presenting")}
        if operation == "reclaim" and lane_name == "stage" and owner:
            lane["lead"] = lane["request"] = None
        elif operation == "stop" and lane["lead"] == me:
            lane["lead"] = lane["request"] = None
        elif operation == "self" and lane_name == "canvas" and me in candidates and not pending and lane["lead"] in (None, me):
            lane["lead"] = me
        elif operation == "ask":
            target = data.get("target")
            if type(target) is not int or target not in candidates or me not in candidates or target == me:
                raise ValueError
            if pending or (lane_name == "stage" and not self.can_present(token, owner, None)):
                raise PermissionError
            lane["request"] = {"id": str(uuid4()), "source": me, "target": target}
        elif operation in ("accept", "decline", "cancel"):
            if not pending or data.get("request") != pending["id"]:
                raise ValueError
            if (operation == "cancel" and pending["source"] != me) or (operation != "cancel" and pending["target"] != me):
                raise PermissionError
            if operation == "accept":
                if me not in candidates or pending["source"] not in candidates:
                    raise ValueError
                lane["lead"] = me
            lane["request"] = None
        else:
            raise PermissionError
        lane["epoch"] += 1
        return self.snapshot()

    def expire(self, peers):
        for name, lane in self.lanes.items():
            active = {p["editor"] for p in peers if name == "canvas" or p.get("presenting")}
            request = lane["request"]
            changed = False
            if lane["lead"] is not None and lane["lead"] not in active:
                lane["lead"] = None
                changed = True
            if request and (request["source"] not in active or request["target"] not in active):
                lane["request"] = None
                changed = True
            if changed:
                lane["epoch"] += 1
