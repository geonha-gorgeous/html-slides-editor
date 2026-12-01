"""Short-lived cursor positions for editors in the same room."""
import re
from time import monotonic

from collaboration_comments import identity


def valid_view(view):
    if not isinstance(view, list) or len(view) not in (3, 5):
        return False
    scale = view[0]
    if scale != "fit" and (not isinstance(scale, str) or not re.fullmatch(r"[0-4](?:\.\d{1,2})?", scale)
                           or not 0.1 <= float(scale) <= 4):
        return False
    return (all(type(n) in (int, float) and 0 <= n <= 1 for n in view[1:3]) and
            all(type(n) in (int, float) and -20 <= n <= 20 for n in view[3:]))


class Presence:
    def __init__(self):
        self.clients = {}
        self.chat = {}

    def record(self, data, slide_ids, people):
        author = identity(data.get("author"))
        slide = data.get("slide")
        if not isinstance(slide, str) or slide not in slide_ids:
            raise ValueError
        point = data.get("point")
        if point is not None and (not isinstance(point, list) or len(point) != 2 or
                                  any(type(n) not in (int, float) or not 0 <= n <= 100 for n in point)):
            raise ValueError
        view = data.get("view")
        if view is not None and not valid_view(view):
            raise ValueError
        following = data.get("following")
        if following is not None and (type(following) is not int or not 1 <= following <= len(people)):
            raise ValueError
        ordinal = people.setdefault(author, len(people) + 1)
        if "chat" in data:
            text = data["chat"]
            if not isinstance(text, str) or len(text) > 160:
                raise ValueError
            if text.strip():
                self.chat[ordinal] = (monotonic() + 7, text.strip())
            else:
                self.chat.pop(ordinal, None)
        self.clients[ordinal] = (monotonic(), {
            "editor": ordinal, "slide": slide, "point": point, "presenting": data.get("presenting") is True,
            "view": view, "following": following if following != ordinal else None,
        })
        return ordinal

    def snapshot(self):
        oldest = monotonic() - 18
        self.clients = {k: v for k, v in self.clients.items() if v[0] >= oldest}
        now = monotonic()
        self.chat = {peer: message for peer, message in self.chat.items() if peer in self.clients and message[0] > now}
        totals = {}
        for _, peer in self.clients.values():
            lead = peer["following"]
            if lead:
                totals[lead] = totals.get(lead, 0) + 1
        return [{**peer, "followers": totals.get(ordinal, 0),
                 **({"chat": self.chat[ordinal][1]} if ordinal in self.chat else {})}
                for ordinal, (_, peer) in self.clients.items()]
