#!/usr/bin/env python3
"""Launch the local HTML Slides Editor with optional Codex integration."""

import argparse
from pathlib import Path
import shutil
import sqlite3
import sys
from threading import Thread
from uuid import UUID
import webbrowser

ROOT = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "runtime"))
from collaboration_server import CollaborationServer
from editor_assets import EditorAssets
from editor_store import DEFAULT_DATA_DIR, EditorStore
from local_server import EditorServer

MAC_CODEX = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")


def main():
    parser = argparse.ArgumentParser(description="HTML Slides Editor")
    parser.add_argument("--port", type=int, default=0, help="local port (default: choose an available port)")
    parser.add_argument("--no-browser", action="store_true", help="print the URL without opening a browser")
    parser.add_argument("--thread", type=UUID, help="receive directions in a specific Codex chat")
    parser.add_argument("--thread-title", help="display name for the selected chat")
    parser.add_argument("--codex", metavar="PATH", help="path to the optional Codex CLI")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR, help="local editor data directory")
    parser.add_argument("--share-host", default="127.0.0.1", help="private IPv4 address for the separate room service")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.codex:
        cli = shutil.which(args.codex)
        if not cli:
            parser.error("The executable specified by --codex could not be found.")
    else:
        cli = shutil.which("codex") or (str(MAC_CODEX) if MAC_CODEX.is_file() else None)
    thread_id = str(args.thread) if args.thread else None
    try:
        resources = EditorAssets(ROOT)
        store = EditorStore(args.data_dir, ROOT)
        with CollaborationServer(args.share_host, store, resources) as rooms:
            with EditorServer(cli, thread_id, args.thread_title or thread_id, args.port, store, rooms) as editor:
                Thread(target=rooms.serve_forever, daemon=True).start()
                url = editor.origin + "/"
                print(f"HTML Slides Editor {url}", flush=True)
                print("Press Ctrl+C to stop the editor.", flush=True)
                try:
                    if not args.no_browser:
                        webbrowser.open(url)
                    editor.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    editor.stop_network_rooms()
                    rooms.shutdown()
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Unable to start HTML Slides Editor: {error}\n")


if __name__ == "__main__":
    main()
