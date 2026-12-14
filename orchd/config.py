"""Personal orchd settings: ~/.config/orchd/config.toml (ORCHD_CONFIG_DIR), next to init.toml.

    projects_dir = "/Users/me/projects"   # top-level; env ORCHD_PROJECTS wins, see paths.projects_dir
    [worker]
    model = "sol"        # any alias of the model catalog (orchd.models); with nothing set anywhere, sonnet
    [orch]
    model = "opus"       # opus, sonnet, or a full Claude model id; with nothing set, opus
    [models.terra]       # optional: override/add worker models (id, vendor, tier); see orchd/models.py
    [interface]          # optional: model/effort `orchd init` writes into the Desktop interface's .codex/config.toml
    model = "gpt-6.1-terra"
    effort = "low"

Worker model precedence: dispatch's explicit model (flag) > ORCHD_WORKER_MODEL (env) > config file > default.
Every layer is validated even when a higher one wins; a bad value raises ValueError naming its source.
Only None (flag) and an empty ORCHD_WORKER_MODEL count as "not given". A wrong-shaped file fails closed.
Orch model precedence: explicit model > ORCHD_ORCH_MODEL > [orch].model > opus.
Every write (worker.model, orch.model, projects_dir; the doctor's first-run prompt uses it too) goes through one in-place edit of
the one line (line endings, CRLF included, are kept byte for byte, a new file is 0600 in a 0700 directory, an existing file keeps its
mode) and refuses (writing nothing) unless the re-parsed result equals the old data apart from that key, so nothing else is rewritten.
ORCHD_CONFIG_FILE points at an exact file; it is a test/advanced hook and outranks ORCHD_CONFIG_DIR.
Review always uses the other vendor than the author (same tier when possible), so it has no setting.
"""
import json
import os
import re
import tempfile
from pathlib import Path

from . import paths
from .runtime import DEFAULT_ORCH_MODEL, ORCH_MODELS, WORKER_MODELS

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

FACTORY_WORKER_MODEL = "sonnet"
# Settings editable through the CLI. None denotes a top-level key.
KEYS = {"worker-model": ("worker", "model"), "orch-model": ("orch", "model"),
        "projects-dir": (None, "projects_dir")}
_ANY_TABLE = re.compile(r"^\s*\[")


def path(env=None, home=None):
    env = os.environ if env is None else env
    if env.get("ORCHD_CONFIG_FILE"):
        return Path(env["ORCHD_CONFIG_FILE"])
    return paths.config_dir(home, env) / "config.toml"


def path_source(env=None):
    env = os.environ if env is None else env
    if env.get("ORCHD_CONFIG_FILE"):
        return "ORCHD_CONFIG_FILE"
    return "ORCHD_CONFIG_DIR" if env.get("ORCHD_CONFIG_DIR") else "default"


def _read(env=None, home=None):
    """(text, data); ("", {}) when the file is absent."""
    file = path(env, home)
    if not file.exists():
        return "", {}
    if not file.is_file():
        raise ValueError(f"{file}: not a file")
    if tomllib is None:
        raise ValueError(f"{file} needs Python 3.11+ (tomllib) to read")
    try:
        with open(file, newline="", encoding="utf-8") as handle:  # keep \r\n as is (Path.read_text(newline=) is 3.13+)
            text = handle.read()
    except (OSError, UnicodeError) as error:
        raise ValueError(f"{file}: cannot read ({type(error).__name__})") from None
    try:
        return text, tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{file}: invalid TOML: {error}") from None


def _check_model(value, source):
    if not isinstance(value, str):
        raise ValueError(f"{source}: worker model must be a string, one of {', '.join(WORKER_MODELS)}")
    if value not in WORKER_MODELS:
        raise ValueError(f"{source}: unknown worker model {value!r}; use one of {', '.join(WORKER_MODELS)}")
    return value


def check_orch_model(value, source):
    if not isinstance(value, str):
        raise ValueError(f"{source}: Orch model must be a string")
    if value not in ORCH_MODELS and not re.fullmatch(r"claude-[a-z0-9]+(?:[._-][a-z0-9]+)*", value):
        raise ValueError(f"{source}: unknown model {value!r}; use opus, sonnet or a Claude model ID")
    return value


def _check_projects_dir(value, source):
    if not isinstance(value, str) or not value:
        raise ValueError(f"projects_dir in {source} must be a non-empty string")
    if value != "~" and not value.startswith("~/") and not Path(value).is_absolute():
        raise ValueError("projects_dir must be an absolute path or start with ~/")
    return value


_CHECKS = {"worker-model": _check_model, "orch-model": check_orch_model, "projects-dir": _check_projects_dir}


def _check(value, source, key="worker-model"):
    return _CHECKS[key](value, source)


def _file_value(data, file, key, validate=True):
    """The file's value for a KEYS entry (validated unless told otherwise) or None; a wrong-shaped file raises."""
    table, name = KEYS[key]
    section = data
    if table is not None:
        if table not in data:
            return None
        section = data[table]
        if not isinstance(section, dict):
            raise ValueError(f"{file}: [{table}] must be a table, got {type(section).__name__}")
    if name not in section:
        return None
    return _check(section[name], str(file), key) if validate else section[name]


def gpt_only(env=None):
    section = _read(env)[1].get("profile", {})
    if not isinstance(section, dict):
        raise ValueError("[profile] must be a table")
    profile = section.get("provider", "mixed")
    if profile not in ("mixed", "gpt-only"):
        raise ValueError(f"unknown provider profile: {profile}")
    return profile == "gpt-only"


def orch_provider(env=None):
    section = _read(env)[1].get("orch", {})
    if not isinstance(section, dict):
        raise ValueError("[orch] must be a table")
    only = gpt_only(env)
    provider = section.get("provider", "codex" if only else "claude")
    if provider not in ("codex", "claude") or (only and provider != "codex"):
        raise ValueError("Invalid [orch].provider: use codex or claude (GPT-only requires codex)")
    return provider


def mixed_codex(env=None):
    return orch_provider(env) == "codex" and not gpt_only(env)


def review_model(env=None):
    from . import models
    section = _read(env)[1].get("review", {})
    if not isinstance(section, dict):
        raise ValueError("[review] must be a table")
    value = section.get("model")
    if value is None:
        return None
    if not isinstance(value, str) or value not in models.catalog(env):
        raise ValueError("[review].model must be a configured worker alias")
    return value


def worker_model(explicit=None, env=None):
    """(model alias, source) with source one of flag, env, file, default."""
    env = os.environ if env is None else env
    flag = None if explicit is None else _check_model(explicit, "flag (dispatch model)")
    raw = env.get("ORCHD_WORKER_MODEL")
    from_env = _check_model(raw, "ORCHD_WORKER_MODEL") if raw else None
    from_file = _file_value(_read(env)[1], path(env), "worker-model")
    for value, source in ((flag, "flag"), (from_env, "env"), (from_file, "file")):
        if value is not None:
            return value, source
    return ("sol" if gpt_only(env) else FACTORY_WORKER_MODEL), "default"


def orch_model(explicit=None, env=None):
    """(Claude alias or resolved model ID, source) for a newly launched Orch."""
    if orch_provider(env) == "codex":
        from . import models
        env = os.environ if env is None else env
        raw = env.get("ORCHD_ORCH_MODEL")
        setting = _read(env)[1].get("orch", {}).get("model")
        for value, source in ((explicit, "flag"), (raw, "env"), (setting, "file"), ("astra", "default")):
            if value is not None:
                if not isinstance(value, str):
                    raise ValueError("Codex Orch model must be a string")
                alias = models.alias_for(value, env)
                if alias is None and re.fullmatch(r"gpt-[a-z0-9]+(?:[._-][a-z0-9]+)*", value) and not gpt_only(env):
                    return value, source
                if alias is None or models.vendor_of(alias, env) != "codex":
                    raise ValueError(f"Codex Orch requires a configured GPT model: {value}")
                return models.catalog(env)[alias]["id"], source
    if explicit is not None:
        return check_orch_model(explicit, "flag (Orch model)"), "flag"
    env = os.environ if env is None else env
    raw = env.get("ORCHD_ORCH_MODEL")
    from_env = check_orch_model(raw, "ORCHD_ORCH_MODEL") if raw else None
    from_file = _file_value(_read(env)[1], path(env), "orch-model")
    if from_env is not None:
        return from_env, "env"
    if from_file is not None:
        return from_file, "file"
    return DEFAULT_ORCH_MODEL, "default"


def worker_backend(model):
    """Default for a new dispatch after resolving its model; stored attempts are unchanged."""
    from . import models
    return "app-server" if models.vendor_of(model) == "codex" else "exec"


FACTORY_INTERFACE = ("gpt-6.1-terra", "low")


def interface_settings(env=None, home=None):
    """(model, effort) for the interface's Codex config: [interface] model/effort in the file, else the factory pair."""
    file = path(env, home)
    section = _read(env, home)[1].get("interface", {})
    if not isinstance(section, dict):
        raise ValueError(f"{file}: [interface] must be a table")
    out = []
    for key, default in zip(("model", "effort"), FACTORY_INTERFACE):
        value = section.get(key, default)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{file}: [interface] {key} must be a non-empty string")
        out.append(value)
    return tuple(out)


def file_projects_dir(env=None, home=None):
    """projects_dir as written in the config file (validated), or None; used by paths.projects_dir."""
    return _file_value(_read(env, home)[1], path(env, home), "projects-dir")


def intake_producers(env=None, home=None):
    """{producer: {providers, accounts}} from [intake.producers.NAME] (read only; edit the file by hand).
    Absent means no producer is allowed. A wrong-shaped section raises ValueError, so intake fails closed."""
    file = path(env, home)
    section = _read(env, home)[1].get("intake", {})
    if not isinstance(section, dict) or not isinstance(section.get("producers", {}), dict):
        raise ValueError(f"{file}: [intake.producers] must be tables")
    out = {}
    for name, grant in section.get("producers", {}).items():
        if not isinstance(grant, dict):
            raise ValueError(f"{file}: [intake.producers.{name}] must be a table")
        lists = grant.get("providers"), grant.get("accounts")
        if not all(isinstance(v, list) and v and all(isinstance(i, str) for i in v)
                                                  for v in lists):
            raise ValueError(f"{file}: [intake.producers.{name}] needs non-empty string lists providers and accounts")
        out[name] = dict(providers=lists[0], accounts=lists[1])
    return out



def channel_notify_window(source_id, env=None, home=None):
    """Validated notification window in seconds for a channel source."""
    from .intake_notify import DEFAULT_WINDOW
    file = path(env, home)
    channels = _read(env, home)[1].get("channels", {})
    if not isinstance(channels, dict) or not isinstance(channels.get("notify", {}), dict):
        raise ValueError(f"{file}: [channels.notify] must be tables")
    windows = {}
    for name, section in channels.get("notify", {}).items():
        if not isinstance(section, dict):
            raise ValueError(f"{file}: [channels.notify.{name}] must be a table")
        value = section.get("window_seconds")
        if type(value) is not int or value < 0:
            raise ValueError(f"{file}: [channels.notify.{name}] window_seconds must be a non-negative integer")
        windows[name] = value
    return windows.get(source_id, DEFAULT_WINDOW)

def _edit(text, table, name, value):
    """Set (str) or remove (None) one key by editing lines in place; table None is the top level."""
    eol = "\r\n" if "\r\n" in text else "\n"  # inserted lines follow the file's own style
    lines = text.split("\n")
    lines = [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])
    new = None if value is None else f"{name} = {json.dumps(value, ensure_ascii=False)}{eol}"
    key = re.compile(rf"^\s*{re.escape(name)}\s*=")
    if table is None:
        start, end = -1, next((i for i, line in enumerate(lines) if _ANY_TABLE.match(line)), len(lines))
    else:
        header = re.compile(rf"^\s*\[\s*{re.escape(table)}\s*\]\s*(#.*)?$")
        start = next((i for i, line in enumerate(lines) if header.match(line)), None)
        if start is None:
            if new is None:
                return text
            sep = "" if not text else (eol if text.endswith("\n") else eol * 2)
            return text + sep + f"[{table}]" + eol + new
        end = next((i for i in range(start + 1, len(lines)) if _ANY_TABLE.match(lines[i])), len(lines))
    at = next((i for i in range(start + 1, end) if key.match(lines[i])), None)
    if at is None:
        if new is not None:
            lines.insert(start + 1, new)  # top level: first line of the file, above any tables
    elif new is None:
        del lines[at]
    else:
        lines[at] = new.rstrip("\r\n") + ("\r\n" if lines[at].endswith("\r\n") else "\n")  # keep that line's own ending
    return "".join(lines)


def _save(old_text, old_data, key, value, env=None, home=None):
    file = path(env, home)
    table, name = KEYS[key]
    new_text = _edit(old_text, table, name, value)
    expected = {k: (dict(v) if k == table and isinstance(v, dict) else v) for k, v in old_data.items()}
    section = expected if table is None else (expected.setdefault(table, {}) if value is not None else expected.get(table))
    if value is not None:
        section[name] = value
    elif isinstance(section, dict):
        section.pop(name, None)
    try:
        ok = tomllib.loads(new_text) == expected
    except tomllib.TOMLDecodeError:
        ok = False
    if not ok:
        raise ValueError(f"{file}: cannot edit {name} safely here (dotted or inline form?); "
                         "edit the file by hand. Nothing was written")
    if new_text == old_text:
        return
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=file.name + ".", suffix=".tmp")  # 0600, unique per writer
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            handle.write(new_text)
        if file.exists():
            os.chmod(tmp, file.stat().st_mode & 0o777)
        os.replace(tmp, file)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _key(key):
    if key not in KEYS:
        raise ValueError(f"unknown config key {key!r}; use one of {', '.join(KEYS)}")
    return key


def set_value(key, value, env=None, home=None):
    _key(key)
    if key == "orch-model" and orch_provider(env) == "codex":
        orch_model(value, env)
    else:
        _check(value, "value", key)
    text, data = _read(env, home)
    _file_value(data, path(env, home), key, validate=False)  # a bad current value must stay fixable
    _save(text, data, key, value, env, home)


def unset_value(key, env=None, home=None):
    _key(key)
    text, data = _read(env, home)
    _file_value(data, path(env, home), key, validate=False)  # a bad current value must stay fixable
    _save(text, data, key, None, env, home)


def get_value(key, env=None):
    """(effective value as a string, source) for any KEYS entry."""
    env = os.environ if env is None else env
    if _key(key) == "worker-model":
        return worker_model(env=env)
    if key == "orch-model":
        return orch_model(env=env)
    if env.get("ORCHD_PROJECTS"):
        return str(paths.projects_dir(env=env)), "env"
    return str(paths.projects_dir(env=env)), ("file" if file_projects_dir(env) is not None else "default")


def show(env=None):
    from . import models
    model, source = worker_model(env=env)
    orch, orch_source = orch_model(env=env)
    projects, projects_source = get_value("projects-dir", env)
    return {"file": str(path(env)), "file-source": path_source(env),
            "worker-model": {"value": model, "source": source},
            "orch-provider": orch_provider(env),
            "orch-model": {"value": orch, "source": orch_source, "model-id": ORCH_MODELS.get(orch, orch)},
            "worker-backend": {"value": worker_backend(model), "source": "model-default"},
            "projects-dir": {"value": projects, "source": projects_source},
            "models": {a: dict(e) for a, e in models.catalog(env).items()},
            "interface": dict(zip(("model", "effort"), interface_settings(env))),
            "review": review_model(env) or ("independent GPT worker" if gpt_only(env) else "always the other vendor than the author, same tier when possible (terra<->sonnet, "
                      "sol->sonnet, fable<->astra by default)")}


def continuation_policy(repo, task_type, env=None):
    """Protected instance opt-in; does not retroactively lease existing tasks."""
    file=path(env)
    section=_read(env)[1].get('continuation',{})
    if not isinstance(section,dict) or set(section)-{'repositories','task_types','require_origin','owner'}:
        raise ValueError(f'{file}: invalid continuation policy')
    repos=section.get('repositories',[]);types=section.get('task_types',['code','docs','ops'])
    required=section.get('require_origin',True);owner=section.get('owner','review-feedback')
    if (not isinstance(repos,list) or any(not isinstance(v,str) or not v for v in repos)
            or not isinstance(types,list) or any(v not in ('code','docs','ops','review','test') for v in types)
            or type(required) is not bool or not isinstance(owner,str) or not owner.strip()):
        raise ValueError(f'{file}: invalid continuation policy')
    return dict(owner=owner,require_origin=required) if repo in repos and task_type in types else None
