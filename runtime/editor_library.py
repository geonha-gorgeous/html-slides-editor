"""Versioned, on-device component publication for the loopback editor."""

from contextlib import closing
import json
import re
import sqlite3
from urllib.parse import urlsplit

IDENTITY = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
MAX_COMPONENTS = 40
MAX_BYTES = 12 * 1024 * 1024


def is_identity(value):
    """Accept only UUID-shaped editor component and version identifiers."""
    return isinstance(value, str) and IDENTITY.fullmatch(value) is not None


def component_payload(value):
    """Validate the bounded store envelope. The client sanitizes actual layer markup."""
    if not isinstance(value, dict):
        raise ValueError
    component_id, version = value.get("id"), value.get("version")
    name, html, ancestors = value.get("name"), value.get("html"), value.get("ancestors")
    if not is_identity(component_id) or not is_identity(version):
        raise ValueError
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 80 or not isinstance(html, str) or not html:
        raise ValueError
    if not isinstance(ancestors, list) or len(ancestors) > 64 or not all(map(is_identity, ancestors)):
        raise ValueError
    if version in ancestors or len(set(ancestors)) != len(ancestors):
        raise ValueError
    description, url = value.get("description", ""), value.get("url", "")
    properties = value.get("properties", [])
    if not isinstance(description, str) or len(description) > 600 or not isinstance(url, str) or len(url) > 1024:
        raise ValueError
    if url and (urlsplit(url).scheme not in {"https", "http"} or not urlsplit(url).hostname):
        raise ValueError
    if not isinstance(properties, list) or len(properties) > 64:
        raise ValueError
    validated = []
    for prop in properties:
        if not isinstance(prop, dict) or not is_identity(prop.get("slot")) or prop.get("type") not in ("visible", "text"):
            raise ValueError
        if not isinstance(prop.get("name"), str) or not 0 < len(prop["name"].strip()) <= 80:
            raise ValueError
        validated.append({key: prop[key] for key in ("slot", "type", "name")})
    variants = {}
    if value.get("variantSet") or value.get("variant"):
        for field in ("variantSet", "variant"):
            if not isinstance(value.get(field), str) or not 0 < len(value[field].strip()) <= 80:
                raise ValueError
            variants[field] = value[field].strip()
    return {
        **variants,
        **({"description": description} if description else {}),
        **({"url": url} if url else {}),
        **({"properties": validated} if validated else {}),
        "id": component_id, "version": version, "name": name.strip(),
        "ancestors": ancestors, "html": html,
    }


class ComponentLibrary:
    """Retain one published revision per component under a private project directory."""

    def __init__(self, directory):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "component-library.sqlite3"
        with closing(self._connect()) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS components (
                    id TEXT PRIMARY KEY NOT NULL,
                    version TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    bytes INTEGER NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS library_bundles (
                    id TEXT PRIMARY KEY NOT NULL, version TEXT NOT NULL,
                    payload TEXT NOT NULL, bytes INTEGER NOT NULL
                )
            """)
            self.path.chmod(0o600)

    def _connect(self):
        """Use one connection per bridge request, including across launcher instances."""
        return sqlite3.connect(self.path, timeout=10)

    def get(self):
        """Return all locally shared definitions. No remote room is consulted."""
        with closing(self._connect()) as connection, connection:
            rows = connection.execute("SELECT payload FROM components ORDER BY rowid")
            components = [json.loads(row[0]) for row in rows]
            bundles = connection.execute("SELECT payload FROM library_bundles ORDER BY rowid")
            return {"components": components, "bundles": [json.loads(row[0]) for row in bundles]}

    def publish(self, request):
        """Compare ancestry and enforce storage bounds in the same write transaction."""
        if not isinstance(request, dict):
            raise ValueError
        if request.get("action") == "publish-bundle":
            return self._publish_bundle(request)
        if request.get("action") == "remove":
            return self._remove(request.get("id"), request.get("version"))
        if request.get("action") is not None:
            raise ValueError
        component = component_payload(request.get("component"))
        component_id, version = component["id"], component["version"]
        payload = json.dumps(component, ensure_ascii=False, separators=(",", ":"))
        byte_size = len(payload.encode("utf-8"))
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT version, payload FROM components WHERE id = ?", (component_id,)).fetchone()
            if row and row[0] == version:
                return {"published": row[1] == payload}
            if row and row[0] not in component["ancestors"]:
                return {"published": False, "reason": "version-conflict"}
            count, used = connection.execute("""
                SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM components WHERE id <> ?
            """, (component_id,)).fetchone()
            bundled = connection.execute("SELECT COALESCE(SUM(bytes), 0) FROM library_bundles").fetchone()[0]
            if count >= MAX_COMPONENTS or used + bundled + byte_size + count + 100 > MAX_BYTES:
                return {'published': False, 'reason': 'capacity'}
            connection.execute("""
                INSERT INTO components VALUES (?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET version = excluded.version,
                    payload = excluded.payload, bytes = excluded.bytes
            """, (component_id, version, payload, byte_size))
            return {"published": True}

    def _publish_bundle(self, request):
        """Publish one complete, versioned library snapshot as a single transaction."""
        bundle, base = request.get("bundle"), request.get("base")
        if not isinstance(bundle, dict) or (base is not None and not is_identity(base)):
            raise ValueError
        own_id, version = bundle.get("id"), bundle.get("version")
        name, entries = bundle.get("name"), bundle.get("components")
        if not is_identity(own_id) or not is_identity(version) or not isinstance(name, str) or not 0 < len(name.strip()) <= 80:
            raise ValueError
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_COMPONENTS:
            raise ValueError
        declared = bundle.get("ancestors", [])
        if not isinstance(declared, list) or len(declared) > 64 or not all(map(is_identity, declared)) or version in declared:
            raise ValueError
        components = [component_payload(item) for item in entries]
        if len({item["id"] for item in components}) != len(components):
            raise ValueError
        clean = {"id": own_id, "name": name.strip(), "version": version, "components": components}
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT version, payload FROM library_bundles WHERE id = ?", (own_id,)).fetchone()
            previous = json.loads(row[1]) if row else None
            if previous and previous["name"] == clean["name"] and previous["components"] == components:
                return {"published": True, "version": row[0]}
            if (row[0] if row else None) != base or (row and row[0] == version):
                return {"published": False, "reason": "version-conflict"}
            if previous:
                old = {item["id"]: item for item in previous["components"]}
                for item in components:
                    prior = old.get(item["id"])
                    if prior and prior != item and prior["version"] not in item["ancestors"]:
                        return {"published": False, "reason": "component-conflict"}
            known = ([previous["version"]] + previous.get("ancestors", [])) if previous else []
            clean["ancestors"] = list(dict.fromkeys(known + declared))[:64]
            payload = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
            size = len(payload.encode("utf-8"))
            count, used = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM library_bundles WHERE id <> ?", (own_id,)
            ).fetchone()
            individual = connection.execute("SELECT COALESCE(SUM(bytes), 0) FROM components").fetchone()[0]
            if count >= MAX_COMPONENTS or used + individual + size + count + 100 > MAX_BYTES:
                return {"published": False, "reason": "capacity"}
            connection.execute("""
                INSERT INTO library_bundles VALUES (?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET version=excluded.version, payload=excluded.payload, bytes=excluded.bytes
            """, (own_id, version, payload, size))
            return {"published": True, "version": version}

    def _remove(self, component_id, version):
        """Remove only the version explicitly selected by the editor."""
        if not is_identity(component_id) or not is_identity(version):
            raise ValueError
        with closing(self._connect()) as connection, connection:
            result = connection.execute("DELETE FROM components WHERE id = ? AND version = ?", (component_id, version))
            return {"removed": bool(result.rowcount)}
