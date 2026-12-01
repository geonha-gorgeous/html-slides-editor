"""Validate authored live widgets and report only the activity data each role may see."""

import re

WIDGET_ID = re.compile(r"[a-f0-9-]{36}")
STAMP_IDS = frozenset(("like", "heart", "clap", "spark", "question", "thinking"))
MAX_WIDGETS = 16


def widgets(settings):
    """Return a bounded, inert description of each widget attached to a slide."""
    value = settings.get("widgets")
    if not isinstance(value, list):
        return []
    result = []
    seen = set()
    for item in value[:MAX_WIDGETS]:
        if not isinstance(item, dict):
            continue
        identity, kind, title = (item.get(key) for key in ("id", "kind", "title"))
        if not isinstance(identity, str) or not WIDGET_ID.fullmatch(identity) or identity in seen:
            continue
        if kind not in ("alignment", "stamps", "poll") or not isinstance(title, str) or not title.strip():
            continue
        x, y, width = (item.get(key) for key in ("x", "y", "width"))
        if any(type(dimension) is not int for dimension in (x, y, width)):
            continue
        width = max(340, min(1000, width))
        data = {"id": identity, "kind": kind, "title": title.strip()[:120],
                "width": width, "x": max(0, min(1440 - width, x)), "y": max(0, min(710, y))}
        if kind == "alignment":
            ends = item.get("ends")
            if not isinstance(ends, list) or len(ends) != 2 or any(not isinstance(end, str) or not end.strip() for end in ends):
                continue
            steps = item.get("steps")
            data.update(ends=[end.strip()[:44] for end in ends], steps=steps if type(steps) is int and steps in (3, 5, 7) else 5)
        elif kind == "poll":
            options = item.get("options")
            if not isinstance(options, list) or not 2 <= len(options) <= 8 or any(
                not isinstance(option, str) or not option.strip() for option in options
            ):
                continue
            options = [option.strip()[:100] for option in options]
            if len(set(options)) != len(options):
                continue
            data["options"] = options
        else:
            stamps = item.get("stamps")
            if not isinstance(stamps, list) or any(not isinstance(stamp, str) or stamp not in STAMP_IDS for stamp in stamps):
                continue
            stamps = list(dict.fromkeys(stamps))
            if not 2 <= len(stamps) <= 6:
                continue
            data["stamps"] = stamps
        seen.add(identity)
        result.append(data)
    return result


class Activities:
    """Store responses by slide and widget and show anonymous alignment aggregates on closure."""

    def __init__(self):
        self.responses = {}
        self.closed = set()
        self.participants = {}

    def snapshot(self):
        return {
            "votes": [[slide, item, voters] for (slide, item), voters in self.responses.items()],
            "closed": [list(key) for key in sorted(self.closed)],
            "participants": self.participants,
        }

    def restore(self, snapshot):
        self.responses = {(slide, item): voters for slide, item, voters in snapshot["votes"]}
        self.closed = {tuple(key) for key in snapshot["closed"]}
        self.participants = snapshot["participants"]

    def ballot(self, slide, widget):
        key = (slide, widget["id"])
        if key not in self.responses:
            if len(self.responses) >= 250:
                return None
            self.responses[key] = {}
        return self.responses[key]

    def vote(self, slide, widget, voter, option):
        key = (slide, widget["id"])
        kind = widget["kind"]
        if kind == "alignment":
            if key in self.closed or type(option) is not int or not 0 <= option < widget["steps"]:
                return False
        elif kind == "poll":
            if type(option) is not int or not 0 <= option < len(widget["options"]):
                return False
        elif option is not None and (type(option) is not int or not 0 <= option < len(widget["stamps"])):
            return False

        ballot = self.ballot(slide, widget)
        if ballot is None or (voter not in ballot and len(ballot) >= 1000):
            return False
        if kind == "stamps" and voter not in self.participants and option is not None:
            if len(self.participants) >= 2000:
                return False
            self.participants[voter] = len(self.participants) + 1
        if option is None:
            ballot.pop(voter, None)
        else:
            ballot[voter] = option
        return True

    def reveal(self, slide, widget, closed):
        if widget["kind"] not in ("alignment", "poll") or type(closed) is not bool:
            return False
        if self.ballot(slide, widget) is None:
            return False
        key = (slide, widget["id"])
        if closed:
            self.closed.add(key)
        else:
            self.closed.discard(key)
        return True

    def results(self, slide, widgets_, include_hidden=False):
        result = []
        for widget in widgets_:
            identity, kind = widget["id"], widget["kind"]
            key = (slide, identity)
            options = self.responses.get(key, {})
            closed = key in self.closed
            row = {"id": identity, "kind": kind, "slide": slide, "total": len(options), "closed": closed}
            if kind == "stamps" or closed or include_hidden:
                counts = [0] * (widget["steps"] if kind == "alignment" else len(widget["options"] if kind == "poll" else widget["stamps"]))
                piles = [[] for _ in counts]
                for voter, option in options.items():
                    if 0 <= option < len(counts):
                        counts[option] += 1
                        if kind == "stamps" and len(piles[option]) < 8:
                            piles[option].append(self.participants[voter])
                row["counts"] = counts
                if kind == "stamps":
                    row["piles"] = piles
            result.append(row)
        return result
