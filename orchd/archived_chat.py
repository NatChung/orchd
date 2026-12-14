"""Require positive Desktop archive evidence before releasing a chat binding."""
import json
import os
from pathlib import Path
import stat
import subprocess

from . import entry, paths


def _rollouts(directory, thread):
    # glob suppresses traversal errors. An unreadable active subtree is ambiguous.
    def fail(error):
        raise error

    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Missing or indirect sessions directory")
    for root, folders, files in os.walk(directory, onerror=fail):
        if any((Path(root) / name).is_symlink() for name in folders):
            raise ValueError("Indirect sessions subtree")
        for name in files:
            if name.startswith("rollout-") and (f"-{thread}." in name or f"-{thread}_" in name):
                yield Path(root) / name


def _header(file):
    limit = 1024 * 1024
    if file.name.endswith(".jsonl"):
        with file.open("rb") as stream:
            return json.loads(stream.readline(limit))
    if not file.name.endswith(".jsonl.zst"):
        raise ValueError("Unsupported rollout format")
    # Desktop can compress older sessions. Validate the whole frame, then read
    # only a bounded header. A missing decoder is never evidence of deletion.
    subprocess.run(["zstd", "-qt", "--", str(file)], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=15)
    with subprocess.Popen(["zstd", "-qdc", "--", str(file)], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as decoder:
        try:
            return json.loads(decoder.stdout.readline(limit))
        finally:
            decoder.kill()


def verified(thread):
    root = Path(os.environ.get("ORCHD_CODEX_SESSIONS") or
                Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions")
    try:
        found = False
        for file in _rollouts(root.parent / "archived_sessions", thread):
            if not stat.S_ISREG(file.lstat().st_mode):
                return False
            header = _header(file)
            meta = header.get("payload")
            if (header.get("type") != "session_meta" or meta.get("id") != thread
                    or meta.get("originator") != "Codex Desktop" or not isinstance(meta.get("cwd"), str)
                    or not Path(meta["cwd"]).is_absolute()
                    or Path(meta["cwd"]).resolve(strict=True) != paths.interface_home().resolve(strict=True)):
                return False
            found = True
        return found and not any(_rollouts(root, thread))
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return False


def binding(con, owner):
    rows = con.execute("SELECT id,thread_id FROM entries WHERE orch_id=?", (owner,)).fetchall()
    if len(rows) != 1:
        return None
    key, thread = rows[0]
    if key and entry.is_per_chat_id(key) and thread == key[5:] and verified(thread):
        return key, thread
    return None
