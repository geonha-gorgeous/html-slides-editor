"""Private editor storage shared by loopback bridge instances for one project."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

from collaboration_comments import Comments

if sys.platform == "darwin":
    DEFAULT_DATA_DIR = Path.home() / "Library" / "Application Support" / "HTML Slides Editor"
elif os.name == "nt":
    DEFAULT_DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "HTML Slides Editor"
else:
    DEFAULT_DATA_DIR = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "html-slides-editor"
METADATA_COLUMNS = "document_key AS documentKey, title, filename, updated_at AS updatedAt, revision"


class EditorStore:
    """Keep draft, recovery, and immutable send snapshots outside the repository."""

    def __init__(self, data_dir, project):
        project_id = sha256(os.fsencode(project.resolve())).hexdigest()
        self.directory = data_dir.expanduser().resolve() / project_id
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.database = self.directory / "editor.sqlite3"
        with closing(self._connect()) as connection, connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS direction_drafts (
                    thread_id TEXT NOT NULL,
                    draft_key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    PRIMARY KEY (thread_id, draft_key)
                );
                CREATE TABLE IF NOT EXISTS personal_comments (
                    document_key TEXT PRIMARY KEY NOT NULL,
                    snapshot TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recent_decks (
                    key TEXT PRIMARY KEY NOT NULL,
                    title TEXT NOT NULL,
                    slides INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    color TEXT NOT NULL,
                    model TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recovery (
                    document_key TEXT PRIMARY KEY NOT NULL,
                    title TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    html TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    revision TEXT NOT NULL
                );
            """)
            self.database.chmod(0o600)

    def _connect(self):
        """Use a per-request connection so concurrent bridges share SQLite locking."""
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def draft(self, thread_id, action, key, value=None, revision=None,
              compare_revision=False, expected_revision=None):
        """Read or update a draft scoped to one Codex destination and editor project."""
        with closing(self._connect()) as connection, connection:
            if action == "read":
                row = connection.execute(
                    "SELECT value, revision FROM direction_drafts WHERE thread_id = ? AND draft_key = ?",
                    (thread_id, key),
                ).fetchone()
                return dict(row) if row else {"value": "", "revision": None}
            if action == "write" and compare_revision:
                if expected_revision is None:
                    result = connection.execute("""
                        INSERT INTO direction_drafts VALUES (?, ?, ?, ?)
                        ON CONFLICT (thread_id, draft_key) DO NOTHING
                    """, (thread_id, key, value, revision))
                else:
                    result = connection.execute("""
                        UPDATE direction_drafts SET value = ?, revision = ?
                        WHERE thread_id = ? AND draft_key = ? AND revision = ? AND revision <> ?
                    """, (value, revision, thread_id, key, expected_revision, revision))
                return {"written": bool(result.rowcount)}
            if action == "write":
                connection.execute("""
                    INSERT INTO direction_drafts VALUES (?, ?, ?, ?)
                    ON CONFLICT (thread_id, draft_key) DO UPDATE
                    SET value = excluded.value, revision = excluded.revision
                    WHERE direction_drafts.revision <> excluded.revision
                """, (thread_id, key, value, revision))
                return {"revision": revision}
            # Retain a revision-only record so a retry cannot bring back a sent draft.
            result = connection.execute("""
                UPDATE direction_drafts SET value = ''
                WHERE thread_id = ? AND draft_key = ? AND revision = ? AND value <> ''
            """, (thread_id, key, revision))
            return {"cleared": bool(result.rowcount)}

    def recovery(self, action, key=None, document=None, revision=None):
        """Keep one recovery copy per document and clear only the explicitly saved copy."""
        with closing(self._connect()) as connection, connection:
            if action == "list":
                rows = connection.execute(f"""
                    SELECT {METADATA_COLUMNS} FROM recovery WHERE html <> '' ORDER BY updated_at DESC
                """)
                return {"documents": [dict(row) for row in rows]}
            if action == "read":
                row = connection.execute(f"""
                    SELECT {METADATA_COLUMNS}, html FROM recovery WHERE document_key = ? AND html <> ''
                """, (key,)).fetchone()
                return {"document": dict(row) if row else None}
            if action == "write":
                updated_at = datetime.now(timezone.utc).isoformat()
                connection.execute("""
                    INSERT INTO recovery VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (document_key) DO UPDATE
                    SET title = excluded.title, filename = excluded.filename, html = excluded.html,
                        updated_at = excluded.updated_at, revision = excluded.revision
                    WHERE recovery.revision <> excluded.revision
                """, (key, document["title"], document["filename"], document["html"], updated_at, revision))
                return {"revision": revision}
            result = connection.execute("""
                UPDATE recovery SET html = '' WHERE document_key = ? AND revision = ? AND html <> ''
            """, (key, revision))
            return {"cleared": bool(result.rowcount)}

    def personal_comments(self, key, slide_ids, command):
        """Apply each private comment independently across concurrent launcher processes."""
        writing = command["op"] != "read"
        with closing(self._connect()) as connection, connection:
            if writing:
                connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT snapshot FROM personal_comments WHERE document_key = ?", (key,)).fetchone()
            comments = Comments()
            if row:
                restored = json.loads(row["snapshot"])
                comments.version = restored["version"]
                comments.threads = restored["threads"]
                comments.people = restored["people"]
                comments.posts = {post: tuple(entry) for post, entry in restored["posts"].items()}
            previous = comments.version
            result = comments.apply(command, slide_ids)
            if not writing:
                return result
            if comments.version != previous:
                snapshot = {
                    "version": comments.version, "threads": comments.threads,
                    "people": comments.people, "posts": comments.posts,
                }
                connection.execute("""
                    INSERT INTO personal_comments VALUES (?, ?)
                    ON CONFLICT (document_key) DO UPDATE SET snapshot = excluded.snapshot
                """, (key, json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))))
            return comments.apply({"op": "read"}, slide_ids)

    def recent_decks(self, action, key, entry, model):
        """Keep a bounded index separate from recovery copies and collaborative rooms."""
        with closing(self._connect()) as connection, connection:
            if action == "list":
                rows = connection.execute("""
                    SELECT key, title, slides AS count, updated_at AS updatedAt, color
                    FROM recent_decks ORDER BY updated_at DESC, key LIMIT 6
                """)
                return {"entries": [dict(row) for row in rows]}
            if action == "read":
                row = connection.execute("""
                    SELECT model AS value, updated_at AS updatedAt FROM recent_decks WHERE key = ?
                """, (key,)).fetchone()
                return {"model": dict(row) if row else None}
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""
                INSERT INTO recent_decks VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (key) DO UPDATE SET title = excluded.title, slides = excluded.slides,
                    updated_at = excluded.updated_at, color = excluded.color, model = excluded.model
                WHERE excluded.updated_at >= recent_decks.updated_at
            """, (key, *entry, model))
            connection.execute("""
                DELETE FROM recent_decks WHERE key IN (
                    SELECT key FROM recent_decks ORDER BY updated_at DESC, key LIMIT -1 OFFSET 6
                )
            """)
            return {"stored": True}

    def snapshot(self, document):
        """Write an independent read-only HTML artifact before handing its path to Codex."""
        directory = self.directory / "sent-snapshots"
        directory.mkdir(mode=0o700, exist_ok=True)
        moment = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = directory / f"slides-{moment}-{uuid4().hex}.html"
        with path.open("xb") as snapshot:
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(snapshot.fileno(), 0o600)
                snapshot.write(document["html"].encode("utf-8"))
                snapshot.flush()
                if hasattr(os, "fchmod"):
                    os.fchmod(snapshot.fileno(), 0o400)
                os.fsync(snapshot.fileno())
            except OSError:
                path.unlink(missing_ok=True)
                raise
        return path
