"""Expose controller identity without disclosing conversation text or rollout paths."""
import datetime
import json
import os
from pathlib import Path
import re
import stat

from . import paths, store


def last_turn(row):
    """Latest persisted Codex turn, independent of the launch model. Unknown on ambiguity."""
    if not row or row["kind"] != "codex" or not row["session_id"]:
        return None
    thread = row["session_id"]
    if not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", thread):
        return None
    root = Path(os.environ.get("ORCHD_CODEX_SESSIONS") or
                Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions")
    try:
        # Read only the latest active segment. Never report a previous segment as current.
        files = [f for f in root.glob(f"**/rollout-*-{thread}*.jsonl*")
                 if f.name.endswith(f"-{thread}.jsonl") or f"-{thread}_" in f.name
                 or f"-{thread}.jsonl." in f.name]
        if not files:
            return None
        file = max(files, key=lambda f: (f.stat().st_mtime_ns, f.name))
        if (file.suffix != ".jsonl" or not stat.S_ISREG(file.lstat().st_mode)
                or not file.resolve().is_relative_to(root.resolve())):
            return None
        with file.open("rb") as stream:
            header = json.loads(stream.readline(1024 * 1024))
            meta = header["payload"]
            if (header["type"] != "session_meta" or meta["id"] != thread or not Path(meta["cwd"]).is_absolute()
                    or Path(meta["cwd"]).resolve() != paths.orch_home().resolve()):
                return None
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - 2 * 1024 * 1024)
            stream.seek(start)
            lines = stream.read(end - start).splitlines()
        for line in reversed(lines[1:] if start else lines):
            if b'"turn_context"' not in line:
                continue
            record = json.loads(line)
            if record.get("type") != "turn_context":
                continue
            model, at = record["payload"]["model"], record["timestamp"]
            if (not re.fullmatch(r"gpt-[A-Za-z0-9._-]{1,100}", model)
                    or datetime.datetime.fromisoformat(at).tzinfo is None):
                return None
            return dict(model=model, observed_at=at, source="turn_context.model")
    except (OSError, RuntimeError, AttributeError, KeyError, ValueError, TypeError):
        return None


def identity(con, owner):
    row = store.get_orch(con, owner)
    return dict(orch_id=owner, orch_model=row["model"] if row else None, orch_last_turn=last_turn(row))
