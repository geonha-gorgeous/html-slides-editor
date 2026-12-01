"""Editor-only, slide-anchored conversations in the lifetime of one sharing room."""

from copy import deepcopy
from uuid import UUID


def identity(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError
    return value


class Comments:
    def __init__(self):
        self.version = 0
        self.threads = {}
        self.posts = {}
        self.people = {}

    def apply(self, data, slide_ids):
        """The caller holds the room condition; retrying a post by ID adds it once."""
        action = data.get("op")
        if action == "read":
            return {"version": self.version, "threads": deepcopy([
                thread for thread in self.threads.values() if thread["slide"] in slide_ids
            ])}
        thread_id = identity(data.get("thread"))
        if action == "resolve":
            thread = self.threads.get(thread_id)
            if not thread or thread["slide"] not in slide_ids or type(data.get("resolved")) is not bool:
                raise ValueError
            if thread["resolved"] != data["resolved"]:
                thread["resolved"] = data["resolved"]
                self.version += 1
            return {"version": self.version}
        if action not in ("create", "reply"):
            raise ValueError
        slide = data.get("slide")
        if not isinstance(slide, str) or slide not in slide_ids:
            raise ValueError
        author, post = identity(data.get("author")), identity(data.get("post"))
        text = data.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 1500:
            raise ValueError
        if post in self.posts:
            if self.posts[post] != (thread_id, author, slide, text):
                raise ValueError
            return {"version": self.version}
        if action == "create":
            if thread_id in self.threads or any(type(data.get(key)) not in (int, float) or not 0 <= data[key] <= 100 for key in ("x", "y")):
                raise ValueError
            thread = {"id": thread_id, "slide": slide, "x": data["x"], "y": data["y"], "resolved": False, "messages": []}
            self.threads[thread_id] = thread
        else:
            thread = self.threads.get(thread_id)
            if not thread or thread["slide"] != slide or thread["resolved"]:
                raise ValueError
        ordinal = self.people.setdefault(author, len(self.people) + 1)
        thread["messages"].append({"id": post, "author": ordinal, "text": text})
        self.posts[post] = (thread_id, author, slide, text)
        self.version += 1
        return {"version": self.version}
