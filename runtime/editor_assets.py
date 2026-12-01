"""Serve the offline editor bundle through the owner's and the room's existing CSP."""

from pathlib import Path
import re

# The released file is both the offline app and the only asset manifest. Splitting its
# named, trusted blocks lets HTTP use the same scripts without permitting inline JS.
BLOCK = re.compile(r'<(script|style)\s+data-asset="([\w.-]+\.(js|css))"\s*>(.*?)</\1\s*>',
                   re.DOTALL | re.IGNORECASE)
MIME = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}


class EditorAssets:
    def __init__(self, directory):
        runtime = Path(__file__).resolve().parent
        self.files = {}
        source = (directory / "index.html").read_text(encoding="utf-8")

        def external(match):
            tag, filename, suffix, content = match.groups()
            if filename in self.files or (tag == "script") != (suffix == "js"):
                raise ValueError(f"Invalid bundled module: {filename}")
            self.files[filename] = content.encode("utf-8")
            if suffix == "js":
                return f'<script src="{filename}"></script>'
            return f'<link rel="stylesheet" href="{filename}">'

        shell = BLOCK.sub(external, source)
        if not self.files or "editor.js" not in self.files:
            raise ValueError("The index.html file is missing the editor's bundled modules.")
        self.files["index.html"] = shell.encode("utf-8")
        for name in ("editor-audience.html", "editor-audience.js"):
            self.files[name] = (runtime / name).read_bytes()

    def get(self, name):
        data = self.files.get(name)
        if data is None:
            return None
        return MIME[Path(name).suffix] + "; charset=utf-8", data
