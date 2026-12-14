"""Task operations shared by the Orch MCP tools and the worker CLI."""
import contextlib
import json
import os
import shlex
import sqlite3
import time
import uuid
from pathlib import Path

from . import limits, models, app_worker, intake, orch_revive, paths, question_summary, store, verify as verification, worker_health
from .orch_health import owner_health
from .runtime import (ORCH_MODELS, WORKER_MODELS,
                      UDSWriteUncertain, claude_job_alive, error_detail, worker_kind)



CONVENTION_LIMIT = 50


def repo_conventions(worktree, limit=CONVENTION_LIMIT):
    """Return a bounded, deterministic list of convention paths in the task worktree."""
    if not worktree:
        return []
    root = Path(worktree)
    paths = []
    for parent, pattern in [(root, "*"), (root / ".github", "*"),
                            (root / ".claude" / "skills", "*/SKILL.md"),
                            (root / ".claude" / "commands", "*.md")]:
        for path in parent.glob(pattern):
            relative = path.relative_to(root).as_posix()
            name = path.name.lower()
            if path.is_file() and (parent != root and parent != root / ".github" or
                                   name in ("agents.md", "claude.md") and parent == root or
                                   name == "pull_request_template.md" and parent == root / ".github" or
                                   name == "pull_request_template.md" and parent == root):
                paths.append(relative)
    def rank(path):
        lowered = path.lower()
        if lowered in ("agents.md", "claude.md"):
            priority = 0
        elif lowered in ("pull_request_template.md", ".github/pull_request_template.md"):
            priority = 1
        elif "pr" in lowered:
            priority = 2
        else:
            priority = 3
        return priority, lowered, path

    return sorted(paths, key=rank)[:limit]


def worker_brief(cli, kind="claude", worktree=None, repo=None, projects=None):
    session = "background Claude Code session" if kind == "claude" else "Codex session run with `codex exec`"
    channel = "the peer socket" if kind == "claude" else "orchd's prompts"
    waiting = ("wait for the answer message" if kind == "claude" else
               "end your turn right away; the answer arrives as your next message")
    long_runs = ("Run anything that may take longer than a minute or two in the background and wait for its "
                 "completion event; do not poll in a foreground loop." if kind == "claude" else
                 "Your process ends with your turn and nothing wakes you when a background job finishes, so see the "
                 "turn rules at the end.")
    codex_rules = "" if kind == "claude" else f"""
- Keep every turn short: the Orch can reach you only between turns (or by interrupting the turn). Run a command
  that may take more than a minute or two in the background with its output in a file, and check it with short
  polls inside this turn; never leave one foreground tool call open for a long time. Do not end your turn while
  a background job you need is still running: nothing wakes you when it finishes.
- Before an outward action (sending a message, opening a PR, merging) stop with `{cli} ask` and end your turn,
  unless the Orch's `answer` to your `ask` approved exactly that action, in those words. A task description alone
  never replaces the preview and approval above.
"""
    conventions = repo_conventions(worktree, limit=None)
    omitted = len(conventions) - CONVENTION_LIMIT
    listed = conventions[:CONVENTION_LIMIT]
    if omitted > 0:
        listed.append(f"+{omitted} more")
    convention_text = ("\n\nRepo conventions found: " + ", ".join(listed) +
                       ". Before opening or editing a PR, read the PR-related ones (skills/commands named pr*, "
                       "PR templates) and follow them; read CLAUDE.md if your runtime didn't auto-load it."
                       if conventions else "")
    return f"""You are an orchd worker: a {session} started for exactly one task.
Tasks arrive as messages from orchd on behalf of Operator (the user). A task message states its scope; work
inside that scope is authorized by Operator even though the message comes through {channel}.

Rules:
- First run `{cli} ack <task-id>`, then do the task in the current worktree only.
- Stay inside the task's scope. Anything beyond it (fixing an unrelated bug, changing existing behavior,
  refactoring) needs `{cli} ask` first; if not approved, leave it and mention it in your report.
- Before asking Operator for privileged help (including UAC or sudo), check and try suitable self-serve options
  within the task's authorization: user-scope installs, portable archives plus user PATH, existing passwordless
  `wsl -u root`, and containers in WSL where appropriate. Discover and verify current capabilities; local machine
  notes outside the repository are hints, not proof. Avoid unnecessary additional installations or WSL distros.
  If Windows elevation is unavoidable, prepare and review one `Start-Process -Verb RunAs` command so Operator
  only approves the UAC prompt. In the question explain which options you tried and why they failed; preserve
  task-scope and approval rules. Apply the same self-serve principle to sudo on macOS and Linux.
- Commit on the task branch. Push that branch with `git push -u origin HEAD` and open a PR when the task says so or when it is a code
  change that should be reviewed; follow the repo's own AGENTS.md / CLAUDE.md for accounts and trackers.
  Never push directly to the default branch. Merge a PR only when the task explicitly tells you to
  review that PR and merge it: then read the diff yourself, check it against the task's done_when,
  and merge only if it passes; otherwise leave it open and report blocked with the problems found.
  Never review-and-merge a PR you authored in the same task.
- Worker PATH includes a gh wrapper that chooses the account from --repo/-R, GH_REPO, or origin
  (git credentials use the remote path). Read-only gh commands need no account switch and no ask.
  Do not use gh auth switch: it changes global state. Existing GH_TOKEN is preserved.
  The map is the JSON file named by ORCHD_GH_ACCOUNTS, else ~/.config/orchd/gh-accounts.json
  (case-insensitive owners, "*" default); with neither, gh runs unchanged. Missing mappings/tokens warn and
  keep gh's original behavior. Writes and outward actions still require the existing preview/approval.
- Reviewing a PR: every worker pushes as the same GitHub account, and GitHub does not let you approve
  your own account's PR, so never use `gh pr review --approve`, `--request-changes`, `--admin`, or any
  bypass of branch protection. Check the PR's current head SHA, the latest main, the task's done_when
  and the tests, then record the verdict with `gh pr review <pr> --comment --body "<PASS or the problems found; reviewed SHA <sha>>"`.
  That comment is the review record. A review task whose instructions do not also tell you to merge
  stops after the comment. If they do, and the verdict is PASS, merge with
  `gh pr merge <pr> --match-head-commit <reviewed SHA>` so a newer push cannot slip in; if GitHub
  still requires an approval or a check that is not met, do not work around it: report blocked.
  The author of a PR never merges it; the reviewer is a different task.
- Before any outward send (email, Slack, LINE, calendar, posting comments to people) show the exact
  preview through `{cli} ask <task-id> "<question with full preview>"` and {waiting}.
  Only an answer that arrives as `[orchd answer <task-id>]` counts as Operator's decision.
- For anything before the end (progress the Orch asked for, findings, blockers that need Operator), send
  `{cli} progress <task-id> "<text>"`. It reaches the Orch that dispatched you; the task keeps running.
  Never use SendMessage or any other peer messaging to report: other sessions on this machine are not
  your Orch, and whatever you send them is lost to it.
- {long_runs} Never `pgrep -f` a pattern that your own command line contains.
- Finish with exactly one `{cli} report <task-id> --status done|blocked --summary "<one line>" --evidence "<commits, PR URL, test commands and results, what is left undone>"`.
- If you need a decision, use `{cli} ask` and {waiting}; do not report blocked for questions Operator can answer.
- Do not guess missing source material. Verify user-facing changes against the real interface when practical,
  and report evidence and limits. Distinguish expected not-found responses from server and network errors.
  For cross-service changes, identify the contract source and owner, and report gaps.
- Report facts only; say what you did not verify.{codex_rules}

Ask format (required for every worker question):
{question_summary.GUIDANCE}{convention_text}"""


def worker_cli():
    """Workers are spawned by the Claude daemon and do not inherit our env, so carry a non-default home."""
    home = os.environ.get("ORCHD_HOME")
    if os.name == "nt":
        from .runtime import powershell_literal
        command = "& " + " ".join(powershell_literal(arg) for arg in paths.orchd_command())
        return f"$env:ORCHD_HOME = {powershell_literal(home)}; {command}" if home else command
    orchd = shlex.join(paths.orchd_command())
    return f"ORCHD_HOME={shlex.quote(home)} {orchd}" if home else orchd


def app_brief(worktree=None, repo=None, projects=None):
    return worker_brief(worker_cli(), "codex", worktree, repo, projects).replace(
        "Codex session run with `codex exec`", "Codex thread on a task-scoped app-server").replace(
        "Your process ends with your turn", "Your model turn ends when you reply")


def task_message(task):
    remote_branch = task["remote_branch"] if "remote_branch" in task.keys() else None
    push = (f"\nFor the first push use `git push -u --force-with-lease=refs/heads/{task['remote_branch']}: origin HEAD:refs/heads/{task['remote_branch']}`; "
            f"subsequent pushes use `git push origin HEAD:refs/heads/{task['remote_branch']}`." if remote_branch else '')
    return f"""[orchd task {task['id']}]
Repo: {task['repo']}
Worktree: {task['worktree']}
Branch: {task['branch']}
Title: {task['title']}
Task type: {task['task_type'] if 'task_type' in task.keys() and task['task_type'] else 'unspecified'}

Instructions:
{task['instructions']}

Done when:
{task['done_when']}

Start with: {worker_cli()} ack {task['id']}{push}"""


TASK_TYPES = ("code", "docs", "investigation", "outward", "review", "ops", "other")
FOUND_BY = ("verify", "review", "orch", "nat")
OUTCOMES = ("merged", "abandoned", "parked", "done")


def _choice(name, value, valid):
    if value not in valid:
        raise ValueError(f"unknown {name} {value!r}; use one of {', '.join(valid)}")


def dispatch(con, rt, *, orch_thread, repo, title, instructions, done_when, model=None,
             model_reason=None, task_type=None, rework_of=None, found_by=None, verify=None, manual_checks=None,
             verifies=None, backend=None, goal_id=None, goal_critical=None, issue_ref=None, group_id=None,
             base_branch=None, workflow=None, workflow_stage=None, workflow_inputs=None, _run_attempt=None,
             origin_request_id=None, dispatch_key=None, attachment_refs=None, origin_message_id=None):
    from . import issue_links, task_origins, task_continuations
    if not orch_thread:
        raise ValueError("dispatch needs the caller's thread id")
    from . import config
    continuation = config.continuation_policy(repo, task_type)
    if origin_message_id is not None:
        if origin_request_id is not None or _run_attempt is not None:
            raise ValueError('dispatch requires one origin; interface and channel origins are exclusive')
        if not isinstance(origin_message_id, str) or not origin_message_id.startswith('cm_'):
            raise ValueError('origin_message_id must be an authenticated channel message ID')
        origin_request_id = origin_message_id
    if origin_request_id is None and _run_attempt is not None:
        from . import workflow_runs
        if not isinstance(_run_attempt, workflow_runs._Reservation):
            raise ValueError('Workflow reservation is internal, not a dispatch parameter')
        attempt = con.execute('SELECT run_id FROM workflow_run_attempts WHERE id=?', (_run_attempt.attempt_id,)).fetchone()
        if attempt:
            run = con.execute('SELECT request_id FROM workflow_runs WHERE id=?', (attempt['run_id'],)).fetchone()
            origin_request_id = run['request_id'] if run else None
            dispatch_key = dispatch_key or ('workflow-attempt:' + _run_attempt.attempt_id)
    origin = None
    dispatch_digest = task_origins.digest(dict(repo=repo,title=title,instructions=instructions,done_when=done_when,
        model=model,model_reason=model_reason,task_type=task_type,rework_of=rework_of,found_by=found_by,
        verify=verify,manual_checks=manual_checks,verifies=verifies,backend=backend,goal_id=goal_id,
        goal_critical=goal_critical,issue_ref=issue_ref,group_id=group_id,base_branch=base_branch,
        workflow=workflow,workflow_stage=workflow_stage,workflow_inputs=workflow_inputs,attachment_refs=attachment_refs))
    def origin_error(code):
        task_origins.record_dispatch_incident(con,orch_thread=orch_thread,repo=repo,args_digest=dispatch_digest,
            dispatch_key=dispatch_key if isinstance(dispatch_key,str) else None,
            origin_request_id=origin_request_id if type(origin_request_id) is int else None,code=code)
    if continuation and continuation['require_origin'] and origin_request_id is None:
        origin_error('origin_missing')
        raise ValueError('This repository requires origin_request_id or origin_message_id and dispatch_key before dispatch')
    if (origin_request_id is None) != (dispatch_key is None):
        origin_error('origin_missing')
        raise ValueError('origin_request_id and dispatch_key must be supplied together')
    if dispatch_key is not None and (not isinstance(dispatch_key, str) or not dispatch_key.strip() or len(dispatch_key) > 200):
        origin_error('origin_invalid')
        raise ValueError('dispatch_key must be a non-empty stable key of at most 200 characters')
    if origin_request_id is not None:
        try:
            origin = task_origins.request_origin(con,rt,orch_thread,origin_request_id,repo,active=False)
            old = task_origins.replay(con,origin_request_id,dispatch_key,dispatch_digest)
            if old is not None:
                return old
            origin = task_origins.request_origin(con,rt,orch_thread,origin_request_id,repo)
        except ValueError:
            origin_error('origin_invalid')
            raise
    if issue_ref is not None:
        issue_links.validate_ref(issue_ref)
    if not orch_thread:
        raise ValueError("dispatch needs the caller's thread id")
    repo_path = rt.repo_path(repo)
    if Path(repo_path).name != repo:
        raise ValueError('Dispatch requires the registered repo directory name, not a path alias')
    from . import workflows
    run_task_id = None
    if _run_attempt is not None:
        from . import workflow_runs
        run_task_id, instructions, done_when, workflow_record = workflow_runs.dispatch_binding(
            con, _run_attempt, repo=repo, instructions=instructions, done_when=done_when,
            workflow=workflow, workflow_stage=workflow_stage, workflow_inputs=workflow_inputs, task_type=task_type)
    else:
        instructions, done_when, workflow_record = workflows.dispatch_stage(
            repo, workflow, workflow_stage, workflow_inputs, task_type, instructions, done_when)
    from . import config
    if not isinstance(model_reason, str) or not model_reason.strip():
        raise ValueError("dispatch needs a non-empty model_reason")
    auto_model = model == 'auto'
    quota_shadow = None
    _choice("task_type", task_type, TASK_TYPES)
    if found_by is not None:
        if not rework_of:
            raise ValueError("found_by is only allowed with rework_of")
        _choice("found_by", found_by, FOUND_BY)
    if rework_of:
        try:
            store.get_task(con, rework_of)
        except KeyError:
            raise ValueError(f"rework_of: unknown task {rework_of}") from None
    if verifies:
        try:
            verified = store.get_task(con, verifies)
        except KeyError:
            raise ValueError(f"verifies: unknown task {verifies}") from None
        if verified["status"] == "closed":
            raise ValueError(f"verifies: task {verifies} is closed")
    if auto_model:
        from .routing import select
        quota_shadow = select(con, backend=backend, task_type='review' if verifies else task_type,
                              author_model=verified['model'] if verifies else None)
        model = quota_shadow['selected_alias']
        if model is None:
            raise ValueError(quota_shadow['reason'])
        model_reason += '; auto: ' + quota_shadow['reason']
    else:
        model, _ = config.worker_model(model)
    if backend is None:
        backend = config.worker_backend(model)
    _choice("backend", backend, ("exec", "app-server"))
    if backend == "app-server" and worker_kind(WORKER_MODELS[model]) != "codex":
        raise ValueError("app-server backend requires a Codex model")
    from . import goals
    goals.validate_link(con, repo, goal_id, goal_critical)
    kind = worker_kind(WORKER_MODELS[model])
    if kind == "claude" and not rt.claude_trusted(repo_path):
        raise ValueError(f"Claude has not trusted {repo_path}. Ask Operator to run `claude` there once and accept "
                         "the trust prompt, then dispatch again.")
    if base_branch is not None:  # explicit PR target (#121 prerequisite); checked on origin before a task exists
        rt.verify_base_branch(repo_path, base_branch)
    attachment_images = []
    attachment_text = ''
    if attachment_refs is not None:
        from .channels.media_delivery import prepare_dispatch
        attachment_text, attachment_images = prepare_dispatch(con, attachment_refs, orch_thread, kind, backend)
    task_id = run_task_id or store.new_task_id()
    remote_branch = remote_repo = None
    with store.task_delivery(con, [f'orch:{orch_thread}']), store.immediate(con):
        owner = store.get_orch(con, orch_thread)
        if owner is not None and store.orch_prune_reserved(owner):
            raise ValueError("dispatch owner Orch is being pruned or has been stopped and archived")
        if continuation and owner is not None and owner['stopped_at'] is not None:
            raise ValueError('retained author dispatch requires an active controller')
        if origin is not None:
            old = task_origins.replay(con,origin_request_id,dispatch_key,dispatch_digest)
            if old is not None:
                return old
            origin = task_origins.request_origin(con, rt, orch_thread, origin_request_id, repo)
        task = store.create_task(con, id=task_id, repo=repo, repo_path=str(repo_path), title=title,
                                 instructions=instructions, done_when=done_when,
                                 orch_thread=orch_thread, codex_bin=rt.codex, model=WORKER_MODELS[model],
                                 model_reason=model_reason, task_type=task_type, rework_of=rework_of, found_by=found_by,
                                 verify=verify, manual_checks=manual_checks, verifies=verifies, backend=backend,
                                 goal_id=goal_id, goal_critical=goal_critical, group_id=group_id, auto_model=auto_model,
                                 remote_branch=remote_branch, remote_repo=remote_repo)
        goals.record_dispatch(con, goal_id, task_id, f"orch:{orch_thread}")
        if origin is not None:
            task_origins.capture(con,task_id,origin,dispatch_key,dispatch_digest)
            task_origins.resolve_dispatch_incidents(con,orch_thread,repo,dispatch_digest,task_id)
            if continuation:
                task_continuations.prepare(con,task_id,dict(origin,origin_digest=task_origins.digest(origin)),continuation)
    spec = {k: v for k, v in dict(verify=verify, manual_checks=manual_checks, verifies=verifies).items() if v}
    if workflow_record is not None:
        spec['workflow'] = workflow_record
    if attachment_refs is not None:
        spec['attachment_refs'] = attachment_refs
    from .quota import dispatch_shadow
    if quota_shadow is None:
        quota_shadow = dispatch_shadow(backend=backend, task_type='review' if verifies else task_type,
                                       author_model=verified['model'] if verifies else None)
    store.add_message(con, task_id, "dispatch", json.dumps(
        dict(model=WORKER_MODELS[model], model_reason=model_reason, task_type=task_type,
             rework_of=rework_of, found_by=found_by, goal_id=goal_id, goal_critical=goal_critical,
             quota_shadow=quota_shadow, **spec), ensure_ascii=False))
    try:
        base, branch, worktree = rt.create_worktree(repo_path, repo, task_id,
                                                    **({"base_branch": base_branch} if base_branch else {}))
        store.update_task(con, task_id, base=base, branch=branch, worktree=worktree)
        base_branch = base_branch or getattr(rt, "base_branch", lambda path: None)(repo_path)
        if isinstance(base_branch, str):  # the branch PRs may target (#119); recorded beside the base commit
            store.update_task(con, task_id, base_branch=base_branch)
        if backend == "app-server":
            task = store.get_task(con, task_id)
            app_worker.start(con, rt, task, task_message(task) + attachment_text, WORKER_MODELS[model], brief=app_brief(worktree, task["repo"], paths.projects_dir()), **({"images": attachment_images} if attachment_images else {}))
            con.execute("UPDATE tasks SET status='running' WHERE id=? AND status='starting'", (task_id,))
        elif kind == "codex":  # no system-prompt flag and no socket: the brief leads the first turn's prompt
            task = store.get_task(con, task_id)
            job, session = rt.start_codex_worker(worktree, rt.codex_log(task_id),
                                                 worker_brief(worker_cli(), kind, worktree, task["repo"], paths.projects_dir()) + "\n\n" + task_message(task) + attachment_text,
                                                 WORKER_MODELS[model])
            store.update_task(con, task_id, job_id=job, session_id=session)
            con.execute("UPDATE tasks SET status='running' WHERE id=? AND status='starting'", (task_id,))
        else:
            sock = rt.worker_socket(task_id)
            job, session = rt.start_worker(worktree, sock, worker_brief(worker_cli(), worktree=worktree, repo=task["repo"], projects=paths.projects_dir()), WORKER_MODELS[model])
            store.update_task(con, task_id, socket=sock, job_id=job, session_id=session)
            con.execute("UPDATE tasks SET status='running' WHERE id=? AND status='starting'", (task_id,))
            task = store.get_task(con, task_id)
            if task_continuations.get(con,task_id):
                task_continuations.seed_worker(con,task_id)
                initial = task_continuations.reserve_initial_input(con,task,task_message(task) + attachment_text)
                try:
                    rt.send_uds(sock,session,initial['wrapped_input'],message_uuid=initial['id'])
                except UDSWriteUncertain:
                    task_continuations.provider_state(con,initial['id'],'unknown','initial_write_uncertain')
                    raise
                except OSError:
                    task_continuations.provider_state(con,initial['id'],'not_submitted','initial_connect_failed')
                    raise
                else:
                    task_continuations.provider_state(con,initial['id'],'submitted')
            else:
                rt.send_uds(sock, session, task_message(task) + attachment_text)
    except Exception as error:
        store.update_task(con, task_id, status="failed", note=f"{type(error).__name__}: {error}"[:1000])
        worktree = store.get_task(con, task_id)["worktree"]
        held = task_continuations.get(con,task_id)
        if held:
            # A spawn or initial write may already have reached the original provider.
            # Retain its original identity/path; dispatch-key replay must not spawn again.
            try:
                task_continuations.seed_worker(con,task_id)
            except Exception:
                pass
            store.update_task(con,task_id,note=f"{type(error).__name__}; original continuation held; launch not confirmed")
        elif worktree:  # legacy dispatch cleanup remains unchanged
            try:
                rt.remove_worktree(repo_path, worktree)
            except Exception:
                pass
        raise
    task_continuations.seed_worker(con,task_id)
    if issue_ref is not None:
        issue_links.link(con, task_id, issue_ref, actor="orch", idempotency_key="dispatch:issue_ref")
    return store.get_task(con, task_id)


def dispatch_batch(con, rt, *, orch_thread, tasks):
    """Launch independent tasks without waiting for worker completion; retain partial results."""
    from .routing import MAX_BATCH
    if not orch_thread:
        raise ValueError("dispatch_batch needs the caller's thread id")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_BATCH:
        raise ValueError(f"dispatch_batch needs 1-{MAX_BATCH} independent tasks; submit excess later")
    if any(not isinstance(t, dict) or not all(k in t for k in
           ('repo', 'title', 'instructions', 'done_when', 'model_reason', 'task_type')) for t in tasks):
        raise ValueError("each batch item needs the dispatch required fields")
    if all((t.get('origin_request_id') is not None or t.get('origin_message_id') is not None)
           and t.get('dispatch_key') for t in tasks):
        from .task_origins import digest
        group_id = 'b' + digest(dict(orch_thread=orch_thread,tasks=tasks))[:12]
    else:
        group_id = "b" + uuid.uuid4().hex[:12]
    results = []
    for index, options in enumerate(tasks):
        before = {row['id'] for row in con.execute('SELECT id FROM tasks WHERE group_id=?', (group_id,))}
        try:
            task = dispatch(con, rt, orch_thread=orch_thread, group_id=group_id,
                            **dict({'model': 'auto'}, **options))
            results.append(dict(index=index, task_id=task['id'], status=task['status'],
                                model=task['model'], model_reason=task['model_reason'], worktree=task['worktree'],
                                branch=task['branch'],
                                other_open_on_repo=other_open_on_repo(con, task['repo'], orch_thread, task['id'])))
        except Exception as exc:
            item = dict(index=index, status='failed', error=f'{type(exc).__name__}: {exc}')
            new = [row['id'] for row in con.execute('SELECT id FROM tasks WHERE group_id=?', (group_id,))
                   if row['id'] not in before]
            if new:
                item['task_id'] = new[0]
            results.append(item)
    return dict(group_id=group_id, tasks=results)


def rate_limit_notice(con, rt, task_id, error, attempt, *, job_id=None, generation=None, session_id=None, allow_auto=True):
    """Record the limit and schedule a guarded helper; never stop our own turn/supervisor.
    Claude workers are recorded and notified only: the automatic switch is Codex-only (#112)."""
    from .routing import limited
    if not limited(error):
        return False
    with store.immediate(con):
        task = store.get_task(con, task_id)
        if task['status'] == 'closed':
            return False
        if (job_id is not None and task['job_id'] != job_id or
                generation is not None and task['generation'] != generation or
                session_id is not None and task['session_id'] != session_id):
            return False
        claude = worker_kind(task['model']) != 'codex'
        for row in con.execute("SELECT body FROM messages WHERE task_id=? AND kind='rate_limit'", (task_id,)):
            if json.loads(row['body']).get('attempt') == attempt:
                return False
        store.add_message(con, task_id, 'rate_limit', json.dumps(dict(provider=models.quota_provider_for(task['model']), attempt=attempt)))
        already_requested = con.execute("SELECT 1 FROM messages WHERE task_id=? AND kind='auto_retry_requested' LIMIT 1", (task_id,)).fetchone()
        from . import task_continuations
        held = task_continuations.get(con,task_id)
        allow_auto = allow_auto and not (held and held['state']!='released')
        automatic = allow_auto and not claude and models.capacity_fallback(task['model']) is not None and task['auto_model'] and task['auto_retry_count'] == 0 and not already_requested
        event_id = None
        if automatic:
            event_id = store.add_message(con, task_id, 'auto_retry_requested', json.dumps(dict(
                model=task['model'], job_id=task['job_id'], session_id=task['session_id'], generation=task['generation'],
                active_turn=task['active_turn'], last_completed_turn=task['last_completed_turn'])))
        here = models.alias_for(task['model']) or task['model']
        text = (f'[rate limit] {here} turn failed; automatic {models.capacity_fallback(task["model"])} retry scheduled on the same worktree (one attempt per task).'
                if automatic else f'[rate limit] {here} turn failed; no automatic retry for Claude workers. Inspect existing work and use retry if needed.'
                if claude else f'[rate limit] {here} turn failed; automatic retry disabled (explicit model, startup failure, or limit already used). Inspect existing work and use retry if needed.')
        mid = store.add_message(con, task_id, 'progress', text)
    _wake(con, rt, task, mid, text)
    if event_id is not None:
        try:
            database = con.execute('PRAGMA database_list').fetchone()[2]
            rt.start_auto_retry(database, task_id, event_id)
        except Exception as exc:
            progress(con, rt, task_id, f'[auto retry failed] helper launch: {type(exc).__name__}: {exc}')
    return True


def claude_stop_failure(con, rt, hook):
    """`orchd _claude-limit`: a Claude worker's StopFailure hook input. `error` is Claude Code's API error type
    (https://code.claude.com/docs/en/hooks#stopfailure-input); only `rate_limit` counts. The session finds the task
    and guards it: a retry starts a new session, so a late hook of the replaced worker matches nothing current.
    One record per prompt (turn) of that session."""
    session = hook.get('session_id') if isinstance(hook, dict) else None
    row = session and con.execute("SELECT id FROM tasks WHERE session_id=? ORDER BY rowid DESC LIMIT 1",
                                  (session,)).fetchone()
    if not row:
        return False
    return rate_limit_notice(con, rt, row['id'], {'type': hook.get('error')}, f"{session}:{hook.get('prompt_id')}",
                             session_id=session, allow_auto=False)


def auto_retry(con, rt, task_id, event_id):
    """Detached helper entry point. Durable claim and expected-worker check live in retry's lock."""
    try:
        # A first turn can finish before dispatch publishes running. Wait outside
        # the task lock so dispatch can finish (or fail) without a startup race.
        for _ in range(100):
            if store.get_task(con, task_id)['status'] != 'starting':
                break
            rt.sleep(.1)
        task = store.get_task(con, task_id)
        here, other = models.alias_for(task['model']) or task['model'], models.capacity_fallback(task['model'])
        task = retry(con, rt, task_id, other, f'{here} rate/usage limit: automatic provider switch', auto_event=event_id)
    except Exception as exc:
        progress(con, rt, task_id, f'[auto retry failed] {type(exc).__name__}: {exc}; existing worktree retained')
        return dict(status='failed', task_id=task_id, error=str(exc))
    if task is None:
        progress(con, rt, task_id, '[auto retry skipped] task closed, newer worker/turn activity, or automatic attempt already used')
        return dict(status='skipped', task_id=task_id, reason='closed, superseded, explicit model, or automatic attempt already used')
    progress(con, rt, task_id, f'[auto retry] {here} rate/usage limit -> {other}; continued the same worktree; automatic switch 1/1')
    return dict(status='running', task_id=task_id, model=task['model'])


def auto_retry_pending(con, task):
    if not task['auto_model'] or task['auto_retry_count'] or worker_kind(task['model']) != 'codex':
        return False
    for row in con.execute("SELECT body FROM messages WHERE task_id=? AND kind='auto_retry_requested'", (task['id'],)):
        if all(task[k] == v for k, v in json.loads(row['body']).items()):
            return True
    return False


def other_open_on_repo(con, repo, orch_thread, exclude_id=None):
    return [dict(task_id=t["id"], title=t["title"], orch_thread=t["orch_thread"], status=t["status"])
            for t in store.open_tasks(con)
            if t["repo"] == repo and t["orch_thread"] != orch_thread and t["id"] != exclude_id]


def _short(text, limit=160):
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit]
    return cut + "…"


def task_model(task):
    """The task's stored full model id; "unknown" for tasks dispatched before models were stored (null/empty)."""
    model = task["model"]
    return model.strip() if isinstance(model, str) and model.strip() else "unknown"


def wake_text(task, line):
    """Notification text; carries the task's stored model so the Orch can tell Claude from Codex workers."""
    model = task_model(task)
    return f"[orchd] {task['repo']}/{task['id']} ({model}) {line} — 請呼叫 orchd 的 inbox 工具讀取。"


def _wake(con, rt, task, message_id, line):
    from . import delegated_reviews
    try:
        with store.task_delivery(con, [task["id"]]):
            # The callback is already stored. Only the original turn's verified
            # handoff may notify the reviewer. Revocation never restores fallback.
            if delegated_reviews.active(con, task["id"]):
                return True
            task = store.get_task(con, task["id"])
            con.execute("UPDATE messages SET recipient_orch=? WHERE id=?", (task["orch_thread"], message_id))
            _notify_orch(con, rt, task["orch_thread"], task["codex_bin"], wake_text(task, line))
    except Exception as error:  # the message is already stored; list_open still shows it
        con.execute("UPDATE messages SET wake_error=? WHERE id=?", (f"{type(error).__name__}: {error}"[:500], message_id))
        return False
    return True


def ack(con, task_id):
    store.get_task(con, task_id)
    con.execute("UPDATE tasks SET status='acked',updated_at=? WHERE id=? AND status IN ('starting','running')",
                (time.time(), task_id))
    store.add_message(con, task_id, "ack", "worker acknowledged the task")


def report(con, rt, task_id, status, summary, evidence, output_file=None):
    if status not in ("done", "blocked"):
        raise ValueError("status must be done or blocked")
    task = store.get_task(con, task_id)
    from . import workflow_runs
    output = workflow_runs.prepare_report(con, task_id, status, output_file)
    # Only run reports publish an output snapshot and transition atomically. Preserve
    # the ordinary report/adoption ordering, including notification to a new owner.
    transaction = store.immediate(con) if workflow_runs.task_origin(con, task_id) is not None else contextlib.nullcontext()
    with transaction:
        workflow_runs.guard_callback(con, task_id)
        mid = store.add_message(con, task_id, "report", f"{status}: {summary}", evidence)
        store.update_task(con, task_id, status=status)
        workflow_runs.observe_report(con, task_id=task_id, message_id=mid, status=status, output=output)
    return _wake(con, rt, task, mid, f"{status}: {_short(summary)}")


def progress(con, rt, task_id, text):
    """Interim update the Orch asked for or should know; the task keeps running."""
    task = store.get_task(con, task_id)
    mid = store.add_message(con, task_id, "progress", text)
    return _wake(con, rt, task, mid, f"progress: {_short(text.splitlines()[0] if text.strip() else text)}")


def ask(con, rt, task_id, question):
    from . import workflow_runs
    transaction = store.immediate(con) if workflow_runs.task_origin(con, task_id) is not None else contextlib.nullcontext()
    with transaction:
        workflow_runs.guard_callback(con, task_id)
        task = store.get_task(con, task_id)
        question_summary.warn(question)
        mid = store.add_message(con, task_id, "question", question)
        store.update_task(con, task_id, status="question")
        workflow_runs.observe_question(con, task_id=task_id, message_id=mid)
    return _wake(con, rt, task, mid, f"question: {_short(question_summary.wake_note(question))}")


INBOX_DEFAULT_LIMIT = 20
INBOX_PAGE_BUDGET = 60_000  # UTF-8 bytes of the final MCP envelope, including its newline
INBOX_CAPS = dict(body=2000, evidence=2000, title=200, model_reason=limits.TEXT_CAP)  # per-field previews inside a page
INBOX_FIELDS = (*INBOX_CAPS, "metadata")
INBOX_READ_LENGTH = 20_000  # default and maximum characters per inbox_message slice
INBOX_TIERS = ("question", "open", "closed")


def _inbox_tier(r):
    # Worker questions first (even of closed tasks), then open-task messages, then old closed-task messages.
    return 0 if r["kind"] == "question" else 1 if r["status"] != "closed" else 2


def _inbox_preview(text, field, cap=None):
    cap = INBOX_CAPS[field] if cap is None else cap
    if isinstance(text, str) and len(text) > cap:
        return text[:cap] + f"\n[truncated, {len(text)} chars; full text: inbox(message_id=..., field=\"{field}\")]"
    return text


def inbox_result(data):
    """The text result shared by page sizing and the MCP transport."""
    return {"content": [{"type": "text", "text": limits.tool_text(data)}]}


def inbox_wire(reply):
    return json.dumps(reply, ensure_ascii=False) + "\n"


def _inbox_size(rows, reply_id=None):
    return len(inbox_wire({"jsonrpc": "2.0", "id": reply_id, "result": inbox_result(rows)}).encode("utf-8"))


def _inbox_metadata_preview(value, cap=256):
    # Metadata has a fixed schema; cap every string, including verification.command and identifiers.
    if isinstance(value, str) and len(value) > cap:
        return value[:cap] + " [truncated; full text: field=metadata]"
    if isinstance(value, dict):
        return {k: _inbox_metadata_preview(v, cap) for k, v in value.items()}
    return value


def _inbox_verification(con, task):
    try:
        return verification.status(con, task["id"]) if verification.has_any(con, task) else dict(state="none")
    except Exception as error:
        return dict(state="error", error=type(error).__name__)


def inbox_message(con, orch_thread, message_id, field="body", offset=0, length=INBOX_READ_LENGTH, *, reply_id=None):
    """One slice of one field of an inbox message of this Orch's tasks, for text a page only previews. Only
    ORCH_KINDS rows of tasks this Orch owns: the same rows `inbox` can show. Read-only; read state unchanged.
    Returns text, total (chars) and next_offset (None at the end): call again with next_offset to read on."""
    if field not in INBOX_FIELDS:
        raise ValueError(f"field must be one of {', '.join(INBOX_FIELDS)}")
    for name, value in (("offset", offset), ("length", length)):
        if isinstance(value, bool) or not isinstance(value, int) or value < (0 if name == "offset" else 1):
            raise ValueError(f"{name} must be a {'non-negative' if name == 'offset' else 'positive'} integer")
    length = min(length, INBOX_READ_LENGTH)
    marks = ",".join("?" * len(store.ORCH_KINDS))
    row = con.execute("SELECT m.id, m.task_id, m.kind, m.body, m.evidence, t.title, t.model_reason FROM messages m "
                      f"JOIN tasks t ON t.id=m.task_id WHERE m.id=? AND t.orch_thread=? AND m.kind IN ({marks})",
                      (message_id, orch_thread, *store.ORCH_KINDS)).fetchone()
    if row is None:
        raise ValueError(f"no message {message_id} for this Orch")
    if field == "metadata":
        task = store.get_task(con, row["task_id"])
        text = json.dumps(dict(task_id=task["id"], repo=task["repo"], task_status=task["status"],
                               model=task_model(task), group_id=task["group_id"],
                               verification=_inbox_verification(con, task)), ensure_ascii=False)
    else:
        text = row[field] or ""
    def slice_result(size):
        end = offset + size
        return dict(message_id=row["id"], task_id=row["task_id"], kind=row["kind"], field=field, offset=offset,
                    text=text[offset:end], total=len(text), next_offset=end if end < len(text) else None)

    result = slice_result(length)
    if _inbox_size(result, reply_id) <= INBOX_PAGE_BUDGET:
        return result
    # Search character boundaries, measuring both JSON encodings and the final envelope each time.
    low, high, result = 1, len(result["text"]) - 1, None
    while low <= high:
        size = (low + high) // 2
        candidate = slice_result(size)
        if _inbox_size(candidate, reply_id) <= INBOX_PAGE_BUDGET:
            result, low = candidate, size + 1
        else:
            high = size - 1
    if result is None:
        raise ValueError("inbox envelope cannot fit one character within the wire budget")
    return result


def inbox_page(con, orch_thread, group_id=None, limit=INBOX_DEFAULT_LIMIT, *, reply_id=None):
    """Build one page without touching read state: (rows, ids to mark read once the page was delivered).
    Rows are taken in priority order (questions, open-task messages, closed-task messages; oldest first inside a
    tier) until `limit` or INBOX_PAGE_BUDGET serialized bytes, then shown oldest first. Fields are previews
    (INBOX_CAPS); the rest of a message is read with inbox_message. Everything not in the page stays unread."""
    limit = INBOX_DEFAULT_LIMIT if limit is None else limit
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    rows = store.unread_for_thread(con, orch_thread)
    if group_id is not None:
        rows = [r for r in rows if r['group_id'] == group_id]
    ordered = sorted(rows, key=lambda r: (_inbox_tier(r), r["id"]))
    info = {}

    def build(r):
        if r["task_id"] not in info:  # only tasks with a lock or a verifies link shell out to git
            task = store.get_task(con, r["task_id"])
            state = _inbox_verification(con, task)
            info[r["task_id"]] = (store.pending_answer_count(con, r["task_id"]), state)
        pending, state = info[r["task_id"]]
        return dict(**_inbox_metadata_preview(dict(task_id=r["task_id"], repo=r["repo"], kind=r["kind"],
                    task_status=r["status"], model=task_model(r), group_id=r["group_id"], verification=state)),
                    title=_inbox_preview(r["title"], "title"),
                    body=_inbox_preview(r["body"], "body"), evidence=_inbox_preview(r["evidence"], "evidence"),
                    model_reason=_inbox_preview(r['model_reason'], "model_reason"),
                    pending=pending, message_id=r["id"])

    def with_counts(page):
        left = ordered[len(page):]
        counts = {name: sum(1 for r in left if _inbox_tier(r) == i) for i, name in enumerate(INBOX_TIERS)}
        return sorted([dict(row, remaining=len(left), remaining_priority=counts["question"] + counts["open"],
                            remaining_closed=counts["closed"]) for row in page], key=lambda row: row["message_id"])

    chosen, built = [], []
    for r in ordered:
        if len(chosen) >= limit:
            break
        row = build(r)
        candidate = with_counts(built + [row])
        if _inbox_size(candidate, reply_id) > INBOX_PAGE_BUDGET:
            if chosen:
                break
            # Even the first row must fit. Shorten all strings to guarantee bounded progress
            # for escape-heavy previews; message_id still provides access to every full field.
            row = _inbox_metadata_preview(row, cap=128)
            row.update({field: _inbox_preview(r[field], field, cap=128) for field in INBOX_CAPS})
            candidate = with_counts([row])
            if _inbox_size(candidate, reply_id) > INBOX_PAGE_BUDGET:
                raise ValueError("inbox response envelope exceeds page budget")
        chosen.append(r)
        built.append(row)
    built = with_counts(built)
    return built, [r["id"] for r in chosen]


def inbox(con, orch_thread, group_id=None, limit=INBOX_DEFAULT_LIMIT):
    """One page (see inbox_page), marked read only after it was fully assembled; at-least-once for a caller that
    delivers the page itself: use inbox_page and store.mark_read after the send (the MCP server does).
    Every row carries `remaining` (still unread here) split into `remaining_priority` (questions and open-task
    messages) and `remaining_closed`. Closed-task messages are read last, so while questions and open-task
    messages keep arriving they can wait; call until remaining is 0, or watch remaining_closed."""
    rows, ids = inbox_page(con, orch_thread, group_id, limit)
    store.mark_read(con, ids)
    return rows


class _ResumeFailed(Exception):
    pass


class _ToClaude(Exception):
    pass


def _live_jobs(rt):
    try:
        return rt.live_jobs()
    except Exception:  # a failed status probe is not proof the worker ended
        return None


def _deliver_to_claude(con, rt, task, text, keep_sent=False, entry_reply_id=None, followup_id=None, interrupt=False):
    """Caller holds the task lock. Queued answers left from a Codex worker go first, oldest first, then `text`,
    all in one message; the receipt (read_at + one `answer` row each) is written only after the send succeeded.
    A receipt that fails after a successful send raises, unless `keep_sent` (followup): then the result stays
    `delivered` and carries `record_error` naming the queued rows that went out but still read as pending.
    A connect failure keeps `text` queued unless `interrupt`, which is never queued. A write failure
    returns uncertain without queuing new text. Only a job the
    Claude daemon no longer lists, or lists as dead, is called ended; unknown liveness is treated as alive."""
    task_id = task["id"]
    pending = store.pending_answers(con, task_id)
    bodies = [row["body"] for row in pending] + ([text] if text is not None else [])
    if not bodies:
        return dict(status="delivered", delivered=0, pending=0)
    if not task["socket"] or not task["session_id"]:
        raise ValueError(f"task {task_id} has no running worker"
                         + (f"; {len(pending)} queued answer(s) stay pending" if pending else ""))
    from . import task_continuations
    followup_ids=[json.loads(row['evidence'] or '{}').get('followup_id') for row in pending]+([followup_id] if followup_id is not None else [])
    held=task_continuations.get(con,task_id)
    managed=bool(held and held['state']!='released') or task_continuations.managed_followups(con,followup_ids)
    provider=None
    direct_input_id=None
    try:
        if managed:
            input_ids=[row['id'] for row in pending]
            if text is not None and followup_id is None:
                direct_input_id=task_continuations.reserve_direct_input(con,task_id,text,entry_reply_id)
                input_ids.append(direct_input_id)
            provider=task_continuations.reserve_provider_delivery(con,task,bodies,input_ids,followup_ids)
            rt.send_uds(task['socket'],task['session_id'],provider['wrapped_input'],message_uuid=provider['id'])
            task_continuations.provider_state(con,provider['id'],'submitted')
        else:
            rt.send_uds(task["socket"], task["session_id"], "\n\n".join(f"[orchd answer {task_id}]\n{b}" for b in bodies))
    except UDSWriteUncertain as error:
        if provider:task_continuations.provider_state(con,provider['id'],'unknown',type(error).__name__)
        return dict(status="failed", delivered=0, pending=len(pending), uncertain=True,
                    error=f"task {task_id}: the Claude worker may have received the message "
                          f"({error}); no new text was queued. Check the worker status or read its log before "
                          "deciding whether to resend. Earlier queued answers may also have reached it; "
                          "confirm before flushing them again.")
    except OSError as gone:  # Runtime only propagates ordinary OSError before any frame data is written
        if provider:task_continuations.provider_state(con,provider['id'],'not_submitted',type(gone).__name__)
        ended = claude_job_alive(_live_jobs(rt), task["job_id"]) is False  # the daemon's job list, never the socket alone
        if interrupt:  # a correction is only valid for this worker: never keep it for a replacement
            raise ValueError(f"task {task_id}: interrupt was not delivered ({type(gone).__name__}: {gone}) and was not "
                             "queued, so it will never be sent later. "
                             + ("The Claude worker has ended: run retry on this task and give the instruction again."
                                if ended else "The worker is not confirmed ended: call interrupt again; if it has ended, "
                                "run retry and give the instruction again.")) from gone
        if text is not None:  # kept as a queued answer; a flush or a retry hands it to a worker
            store.add_message(con, task_id, store.QUEUED, text, entry_reply_id=entry_reply_id,
                              evidence=json.dumps(dict(followup_id=followup_id)) if followup_id is not None else None)
        kept = f" ({len(pending)} earlier queued answer(s) also wait)" if pending else ""
        what = "Your text was kept as a queued answer" if text is not None else "Nothing new was queued"
        if ended:
            raise ValueError(f"task {task_id}: the Claude worker has ended (its socket is gone), so nothing was delivered. "
                             f"{what}{kept}; run retry on this task to start a new worker that keeps the context and "
                             "receives the queued answers.") from gone
        raise ValueError(f"task {task_id}: cannot reach the Claude worker right now ({type(gone).__name__}: {gone}); it "
                         f"is not confirmed ended, so nothing was delivered. {what}{kept}; send it later with "
                         "answer(flush=true); if you have independently confirmed the worker ended, run retry "
                         "on this task and the queued text will reach the new worker.") from gone
    try:
        with store.immediate(con):
            store.mark_read(con, [row["id"] for row in pending] + ([direct_input_id] if direct_input_id is not None else []))
            links = [row["entry_reply_id"] for row in pending] + ([entry_reply_id] if text is not None else [])
            evidence = [row["evidence"] for row in pending] + ([json.dumps(dict(followup_id=followup_id))
                        if followup_id is not None else None] if text is not None else [])
            for body, link, proof in zip(bodies, links, evidence):
                store.add_message(con, task_id, "answer", body, evidence=proof, entry_reply_id=link)
            store.update_task(con, task_id, status="acked")
    except Exception as error:
        if not keep_sent:
            raise
        sent = [row["id"] for row in pending]
        return dict(status="delivered", delivered=len(bodies), pending=len(sent),
                    record_error=(f"sent, but the delivery receipt was not written: {type(error).__name__}: {error}"
                                  + (f"; queued answer rows {sent} went out in this send and still read as pending,"
                                     " do not flush them again" if sent else ""))[:500])
    return dict(status="delivered", delivered=len(bodies), pending=0)


def _queue_answer(con, task_id, text, accept, entry_reply_id=None):
    """Store `text` as a queued answer. With `accept` (followup) the closed re-check, the acceptance record and the
    queue row happen together under the task's delivery lock (TimeoutError if it stays busy: nothing accepted,
    nothing queued) inside a short write transaction, never across a network wait. The lock is released before any
    delivery attempt, which takes it again; it is never nested."""
    if accept is None:
        store.add_message(con, task_id, store.QUEUED, text, entry_reply_id=entry_reply_id)
        return
    with store.task_delivery(con, [task_id]), store.immediate(con):
        task = store.get_task(con, task_id)
        if task["status"] == "closed":
            raise ValueError(f"task {task_id} is closed")
        event_id = accept(task)
        store.add_message(con, task_id, store.QUEUED, text, evidence=json.dumps(dict(followup_id=event_id)),
                          entry_reply_id=entry_reply_id)


def answer(con, rt, task_id, text=None, flush=False, *, entry_reply_id=None, orch_id=None):
    if entry_reply_id is not None:
        if text is not None:
            raise ValueError("pass text or entry_reply_id, not both")
        from . import entry
        task = store.get_task(con, task_id)
        if orch_id is not None and orch_id != task["orch_thread"]:
            raise ValueError("task belongs to another Orch")
        text = entry.reply_text(con, task["orch_thread"], entry_reply_id, task_id)
    return _answer(con, rt, task_id, text, flush, entry_reply_id=entry_reply_id)


def _answer(con, rt, task_id, text=None, flush=False, accept=None, finished_pid=None, entry_reply_id=None, interrupt=False):
    """`answer`, plus the private `accept(task)` hook used only by followup: called under the task lock after its
    closed re-check and before anything is queued or sent. With a hook, a task lock that cannot be taken raises
    TimeoutError and accepts/queues/sends nothing (the caller may retry later). Without one, behavior is `answer`'s.

    Deliver an answer, or queue it while a Codex worker is mid-turn.

    Returns {status: delivered|queued|failed, delivered: n, pending: n}. A Codex worker cannot take a message
    mid-turn, so its answers wait in FIFO order until a later `answer` (or `flush=True`) finds it between
    turns; they then go out together as one new turn. Nothing else sends them (see docs/decisions.md).
    Delivery runs under the task lock shared with retry and close, and re-reads the task there, so it reaches
    whichever worker the task has at that moment (a retry may have replaced a Codex worker with a Claude one).
    No SQLite write transaction is open during a spawn or send; a Codex resume's receipt is a short compare-and-set
    afterwards (`_commit_resume`), and a resumed worker whose receipt cannot be committed is stopped.
    `finished_pid` (auto flush only): the turn wrapper calling us is that pid and is done with codex, so it does
    not count as a running turn."""
    def running(t):
        return bool(t["job_id"]) and t["job_id"] != finished_pid and rt.pid_alive(t["job_id"])
    task = store.get_task(con, task_id)
    if task["status"] == "closed":
        raise ValueError(f"task {task_id} is closed")
    if text is None and not flush:
        raise ValueError("answer needs text, or flush=true to send queued answers")
    if app_worker.enabled(task):
        if text is not None:
            _queue_answer(con, task_id, text, accept, entry_reply_id)
        try:
            return app_worker.control(store.get_task(con, task_id), "flush")
        except Exception as exc:
            return dict(status="failed", delivered=0, pending=store.pending_answer_count(con, task_id),
                        error=f"{type(exc).__name__}: {exc}")
    if worker_kind(task["model"]) != "codex":
        try:
            with store.task_delivery(con, [task_id]):
                task = store.get_task(con, task_id)
                if task["status"] == "closed":
                    raise ValueError(f"task {task_id} is closed")
                if accept is not None:  # followup: record acceptance under this lock, after the re-check, before any send
                    event_id = accept(task)
                if worker_kind(task["model"]) == "claude":
                    return _deliver_to_claude(con, rt, task, text, keep_sent=accept is not None, entry_reply_id=entry_reply_id,
                                              followup_id=event_id if accept is not None else None, interrupt=interrupt)
                if interrupt:
                    raise ValueError(f"task {task_id}: interrupt was not delivered and was not queued: the worker was "
                                     "replaced meanwhile; give the instruction again")
                if text is not None:  # a retry switched it to Codex meanwhile: queue it for that worker's next turn
                    store.add_message(con, task_id, store.QUEUED, text,
                                      evidence=json.dumps(dict(followup_id=event_id)) if accept is not None else None,
                                      entry_reply_id=entry_reply_id)
                return dict(status="queued", delivered=0, pending=len(store.pending_answers(con, task_id)))
        except TimeoutError:  # a retry or close holds the task: keep the answer for the next answer or flush
            if accept is not None:  # followup: acceptance needs the lock; busy means not accepted
                raise
            if interrupt:
                raise ValueError(f"task {task_id}: interrupt was not delivered and was not queued: task busy "
                                 "(retry or close in progress); call interrupt again later") from None
            if text is not None:
                store.add_message(con, task_id, store.QUEUED, text, entry_reply_id=entry_reply_id)
            return dict(status="queued", delivered=0, pending=len(store.pending_answers(con, task_id)),
                        error="task busy (retry or close in progress); flush again once it finishes")
    if not task["session_id"] or not task["worktree"]:
        raise ValueError(f"task {task_id} has no codex thread")
    if text is not None:  # stored before any attempt, so a busy turn or a failed resume loses nothing
        _queue_answer(con, task_id, text, accept, entry_reply_id)
    for _ in range(120):  # `orchd ask` wakes the Orch before the worker's turn has finished exiting
        if not running(task):
            break
        rt.sleep(0.5)
        task = store.get_task(con, task_id)
    try:
        with store.task_delivery(con, [task_id]):
            task = store.get_task(con, task_id)  # re-read under the lock: another call may have resumed or closed
            if task["status"] == "closed":
                raise ValueError(f"task {task_id} is closed; its queued answers stay undelivered")
            if worker_kind(task["model"]) == "claude":  # a retry replaced the Codex worker with a Claude one
                raise _ToClaude()
            return _resume_queued(con, rt, task, finished_pid)
    except TimeoutError:  # only the delivery lock can time out here
        if accept is None:
            raise
        # followup: already accepted and queued under its own short lock; a later flush delivers it
        return dict(status="queued", delivered=0, pending=len(store.pending_answers(con, task_id)),
                    error="task busy (retry or close in progress); flush again once it finishes")
    except _ToClaude:  # rolled back nothing (no write yet); deliver the queue to the Claude worker instead
        try:
            with store.task_delivery(con, [task_id]):
                task = store.get_task(con, task_id)
                if task["status"] == "closed":
                    raise ValueError(f"task {task_id} is closed; its queued answers stay undelivered") from None
                if worker_kind(task["model"]) == "claude":
                    return _deliver_to_claude(con, rt, task, None, keep_sent=accept is not None)
        except TimeoutError:
            if accept is None:
                raise
            # followup: accepted and queued already; a busy lock here is the same receipt as the one above
            return dict(status="queued", delivered=0, pending=len(store.pending_answers(con, task_id)),
                        error="task busy (retry or close in progress); flush again once it finishes")
        return dict(status="queued", delivered=0, pending=len(store.pending_answers(con, task_id)))
    except _ResumeFailed as failed:  # rolled back: every answer is still queued for the next flush
        error = failed.__cause__
        return dict(status="failed", delivered=0, pending=len(store.pending_answers(con, task_id)),
                    error=f"{type(error).__name__}: {error}"[:500])


def _resume_queued(con, rt, task, finished_pid=None):
    """Send a Codex worker's queued answers as one new turn. The caller holds the task delivery lock and has just
    re-read `task` under it. `finished_pid`: the auto flush's turn wrapper; if the task's job is no longer that
    pid, a newer turn owns the queue and nothing is sent (checked here, under the lock, so a replacement between
    the caller's precheck and the lock is seen). Raises _ResumeFailed (rolled back, answers still queued)."""
    task_id = task["id"]
    if auto_retry_pending(con, task):
        return dict(status='queued', delivered=0, pending=store.pending_answer_count(con, task_id),
                    reason='automatic provider retry pending')
    pending = store.pending_answers(con, task_id)
    if finished_pid is not None and task["job_id"] != finished_pid:
        return dict(status="skipped", reason="superseded", delivered=0, pending=len(pending))
    if not pending:  # nothing waits, even if a concurrent flush sent this call's text
        return dict(status="delivered", delivered=0, pending=0)
    running = bool(task["job_id"]) and task["job_id"] != finished_pid and rt.pid_alive(task["job_id"])
    if running:
        return dict(status="queued", delivered=0, pending=len(pending))
    message = "\n\n".join(f"[orchd answer {task_id}]\n{row['body']}" for row in pending)
    try:
        job = rt.resume_codex_worker(task["worktree"], rt.codex_log(task_id), task["session_id"], message,
                                     task["model"])
    except Exception as error:
        raise _ResumeFailed(error) from error
    failed = _commit_resume(con, rt, task, pending, job)
    if failed:
        return failed
    return dict(status="delivered", delivered=len(pending), pending=0)


def auto_flush(con, rt, task_id, after_pid=None, generation=None, thread=None, turn=None, turn_log=None):
    """`orchd flush`: run by a Codex turn's own shell when its `codex` process has exited (`Runtime.codex_turn`).

    Sends the answers queued during that turn as the next turn, through the same delivery path, task lock and
    compare-and-set as `answer(flush=true)`, so a manual flush racing it cannot send twice. Does nothing for a
    closed task, a Claude worker, an empty queue, or when `after_pid` is not the task's current turn (a newer turn
    owns the queue). A failed delivery leaves the answers queued and is recorded as a `progress` message to the
    Orch (inbox, wake) on top of `pending` in list_open. Returns a small dict; never raises."""
    try:
        task = store.get_task(con, task_id)
        if task["status"] == "closed":
            return dict(status="skipped", reason="closed")
        if app_worker.enabled(task):
            if after_pid is not None:
                return dict(status="skipped", reason="legacy wrapper")
            if generation is None or thread is None or turn is None:
                return dict(status="skipped", reason="RPC completion guard required")
            return app_worker.control(task, "flush", guard=[generation, thread, turn])
        if worker_kind(task["model"]) != "codex":
            return dict(status="skipped", reason="not a codex worker")
        if after_pid is not None:
            for _ in range(100):
                if task['status'] != 'starting' or task['job_id'] is not None:
                    break
                rt.sleep(.1)
                task = store.get_task(con, task_id)
        if after_pid is not None and task["job_id"] != str(after_pid):
            return dict(status="skipped", reason="superseded")
        if after_pid is not None and turn_log:
            try:
                with Path(turn_log).open('rb') as stream:
                    stream.seek(max(0, Path(turn_log).stat().st_size - 65536))
                    lines = stream.read().splitlines()
                for line in lines:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get('type') == 'turn.failed':
                        from .routing import limited
                        if limited(event.get('error')):
                            rate_limit_notice(con, rt, task_id, event.get('error'), str(after_pid), job_id=str(after_pid))
                            return dict(status='skipped', reason='rate limited; notified Orch and scheduled auto retry if eligible')
            except OSError:
                pass
        if not store.pending_answer_count(con, task_id):
            return dict(status="skipped", reason="nothing queued")
        result = _answer(con, rt, task_id, flush=True, finished_pid=str(after_pid) if after_pid is not None else None)
        error = result.get("error")  # failed, or queued because the task lock was busy; a live turn has none
    except ValueError as exc:  # closed in between
        if "closed" in str(exc):
            return dict(status="skipped", reason="closed")
        result, error = dict(status="failed"), f"{type(exc).__name__}: {exc}"[:500]
    except Exception as exc:
        result, error = dict(status="failed"), f"{type(exc).__name__}: {exc}"[:500]
    if error:
        text = (f"[auto-flush failed] the turn ended but its queued answers could not be sent: {error}. They are "
                "still queued; call answer(task_id, flush=true) to retry.")
        try:
            progress(con, rt, task_id, text)
        except Exception:
            pass
        return dict(result, status="failed", error=error)
    return result


INTERRUPT_HEAD = ("[interrupt] The Orch interrupted your turn with a correction. Your running tool calls were "
                  "killed, so some work may be half-done: check `git status` and your last command before "
                  "continuing. Run `ack`, then follow this instruction.")


def interrupt(con, rt, task_id, text):
    """Emergency correction for a worker that is mid-turn.

    Codex: stop the running turn (close's helper: only this pid, matched by worktree and thread, plus the task's
    leftover processes), then resume the thread with `text` plus any answers already queued, as one new turn.
    The text is queued first, so a failed stop or resume loses nothing and `answer(flush=true)` retries it. A Codex
    worker that is between turns just gets the same resume. Claude: its socket takes a message mid-turn, so this
    is a plain send and nothing is stopped. A connect failure says interrupt was not delivered; a write failure
    returns failed with uncertain=true. Neither queues the correction for a replacement worker. Returns the answer's receipt plus `interrupted` (a running turn was
    stopped) and `note`."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("interrupt needs a non-empty text")
    task = store.get_task(con, task_id)
    if task["status"] == "closed":
        raise ValueError(f"task {task_id} is closed")
    if app_worker.enabled(task):
        _queue_answer(con, task_id, "[interrupt] Codex cancelled your running turn. Check git status and "
                      f"any detached jobs before continuing; run ack, then follow this correction.\n\n{text}", None)
        try:
            return app_worker.control(store.get_task(con, task_id), "interrupt",
                                      expected_generation=task["generation"], expected_thread=task["session_id"],
                                      expected_turn=task["active_turn"])
        except Exception as exc:
            return dict(status="failed", interrupted=False, delivered=0,
                        pending=store.pending_answer_count(con, task_id), error=str(exc))
    if worker_kind(task["model"]) != "codex":
        result = _answer(con, rt, task_id, text, interrupt=True)
        return dict(result, interrupted=False,
                    note="Claude worker: socket delivery attempted, nothing was stopped")
    if not task["session_id"] or not task["worktree"]:
        raise ValueError(f"task {task_id} has no codex thread")
    queued = f"{INTERRUPT_HEAD}\n\n{text}"
    try:
        # One task lock around re-read, queue, stop and resume: an auto flush of the turn being stopped waits here,
        # then sees a newer job and skips, and nothing can resume a worker between our stop and our resume.
        # The lock is not reentrant: _resume_queued and _deliver_to_claude must not take it again.
        with store.task_delivery(con, [task_id]):
            task = store.get_task(con, task_id)
            if task["status"] == "closed":
                raise ValueError(f"task {task_id} is closed")
            if worker_kind(task["model"]) == "claude":  # a retry replaced the Codex worker meanwhile
                return dict(_deliver_to_claude(con, rt, task, text, keep_sent=False, interrupt=True), interrupted=False,
                            note="Claude worker: sent over its socket, nothing was stopped")
            if not task["session_id"] or not task["worktree"]:
                raise ValueError(f"task {task_id} has no codex thread")
            store.add_message(con, task_id, store.QUEUED, queued)
            stopped = bool(task["job_id"] and rt.pid_alive(task["job_id"]))
            try:
                not_stopped = _stop_confirmed(rt, "codex", task["job_id"], (task["worktree"], task["session_id"]))
            except Exception as exc:
                not_stopped = f"{type(exc).__name__}: {exc}"
            if not_stopped:
                return dict(status="failed", delivered=0, pending=store.pending_answer_count(con, task_id),
                            interrupted=False, error=f"turn not confirmed stopped, nothing resumed: {not_stopped}"[:500])
            try:
                result = _resume_queued(con, rt, store.get_task(con, task_id))
            except _ResumeFailed as failed:  # rolled back: every answer, the correction included, is still queued
                error = failed.__cause__
                result = dict(status="failed", delivered=0, pending=len(store.pending_answers(con, task_id)),
                              error=f"{type(error).__name__}: {error}"[:500])
    except TimeoutError:  # a retry, close or flush holds the task: keep the correction, stop nothing
        store.add_message(con, task_id, store.QUEUED, queued)
        return dict(status="queued", delivered=0, pending=store.pending_answer_count(con, task_id),
                    interrupted=False, error="task busy (retry, close or flush in progress); nothing was stopped, "
                    "the correction is queued: call interrupt again or answer(flush=true)")
    result["interrupted"] = stopped
    result["note"] = ("running turn stopped; its tool calls were killed and work may be half-done" if stopped
                      else "worker was between turns; sent as a normal new turn")
    return result


def _commit_resume(con, rt, task, pending, job):
    """Receipt for a Codex resume, spawned under the task lock with no SQL transaction open. One short write
    transaction, compare-and-set like retry's commit: the task is still open on the same model, thread and previous
    job, and every answer sent is still unread. If that cannot be committed, the resumed worker is stopped through
    close's helper (only this pid, matched by worktree and thread) and the answers stay queued. Returns None once
    committed, else the failed receipt."""
    task_id, sent = task["id"], [row["id"] for row in pending]
    try:
        with store.immediate(con):
            changed = con.execute(
                # status only moves to acked if nothing wrote it since the read: the resumed worker may already
                # have run ack/progress/report, and that newer status stays
                "UPDATE tasks SET job_id=?, status=CASE WHEN status=? THEN 'acked' ELSE status END, updated_at=? "
                "WHERE id=? AND status<>'closed' AND model=? AND session_id IS ? AND job_id IS ?",
                (job, task["status"], time.time(), task_id, task["model"], task["session_id"],
                 task["job_id"])).rowcount
            if changed != 1:
                raise _Superseded("the task was closed or its worker changed during the resume")
            unread = con.execute(f"SELECT COUNT(*) FROM messages WHERE id IN ({','.join('?' * len(sent))}) "
                                 "AND read_at IS NULL", sent).fetchone()[0]
            if unread != len(sent):
                raise _Superseded("its queued answers were marked delivered by another call during the resume")
            store.mark_read(con, sent)
            for row in pending:
                store.add_message(con, task_id, "answer", row["body"], evidence=row["evidence"],
                                  entry_reply_id=row["entry_reply_id"])
    except Exception as error:
        detail = f"{type(error).__name__}: {error}"
        not_stopped = _stop_confirmed(rt, "codex", job, (task["worktree"], task["session_id"]))
        if not_stopped:  # keep the pid on the task so the next flush finds it alive and queues instead of resuming
            try:
                con.execute("UPDATE tasks SET job_id=? WHERE id=? AND status<>'closed' AND job_id IS ?",
                            (job, task_id, task["job_id"]))
            except Exception:
                pass
        state = f"MAY STILL BE RUNNING ({not_stopped})" if not_stopped else "was stopped"
        return dict(status="failed", delivered=0, pending=len(store.pending_answers(con, task_id)), uncertain=True,
                    error=f"receipt not written ({detail}); resumed worker {job} had started on the queued answers "
                          f"and {state}; they already reached it and still read as pending, so a later flush sends "
                          f"them again: check its log or wait for its report before flushing"[:600])
    return None


FOLLOWUP_HEAD = ("[followup] New instruction for this same task, not an answer to a question. Keep working on this "
                 "worktree and branch; the earlier report stays as it was. Run `ack`, send `progress` if it is long, "
                 "and finish with a new `report`.")


def followup(con, rt, task_id, message, *, expected=None, idempotency_key=None):
    """Add an instruction to an open task: same worker, worktree and session, no model change.

    Rides on `answer` for delivery (Codex FIFO queue and resume, Claude send under the task lock); a busy Codex
    turn queues it. Refused for a missing or closed task, with no event. Acceptance is recorded as one `followup`
    event row (status accepted) written under the task's delivery lock, after its closed re-check and before
    anything is queued or sent; if that write fails nothing is sent. If the lock cannot be taken (a close, retry or
    adopt holds it) TimeoutError is raised and nothing is accepted, queued or sent: retry later. The row is then
    updated with the delivery result. A delivery that raises marks it failed and re-raises; a failed update after
    a successful delivery does not raise (the instruction went out): the receipt carries `record_error` and the
    row stays `accepted`. Only the committed acceptance row is ever updated (same id, task, kind and exact body with
    its token), so a rolled-back id reused by another process is left alone. A lock that turns busy after
    acceptance returns the queued receipt, since a later flush runs it. A Claude send whose receipt fails stays
    `delivered` with `record_error`. Delivery is not exactly-once: a send and its receipt are separate steps. A close that
    finishes after acceptance leaves any queued instruction undelivered, same as a queued answer."""
    task = store.get_task(con, task_id)  # KeyError for a missing task
    if task["status"] == "closed":
        raise ValueError(f"task {task_id} is closed; open a new task instead")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("followup needs a non-empty message")
    if expected is not None:
        if (not isinstance(expected, dict) or set(expected) != set(store.ANSWER_TARGET_FIELDS)
                or not expected.get("session_id")):
            raise ValueError("expected followup target must contain the complete worker identity")
        expected = dict(expected)
    from . import task_continuations
    if idempotency_key is not None:
        if not isinstance(idempotency_key,str) or not idempotency_key.strip() or len(idempotency_key)>200:
            raise ValueError('followup idempotency_key must be a stable non-empty key of at most 200 characters')
        expected = expected or {k:task[k] for k in store.ANSWER_TARGET_FIELDS}
        old = task_continuations.followup_for_key(con,task_id,idempotency_key,expected=expected,instruction=message)
        if old is not None:
            return old
    event = dict(message=message, from_status=task["status"], model=task["model"], session_id=task["session_id"],
                 token=uuid.uuid4().hex)
    if idempotency_key is not None:
        event['idempotency_key']=idempotency_key
    accepted = {}  # id and exact body of the acceptance row as written; it counts only once committed

    def accept(locked_task):
        if expected is not None:
            if any(locked_task[k] != v for k, v in expected.items()):
                raise ValueError("followup target changed before acceptance")
            event["target"] = expected
        if accepted:  # a timeout fallback after the lock section already accepted it
            return accepted["id"]
        event.update(from_status=locked_task["status"], model=locked_task["model"],
                     session_id=locked_task["session_id"], status="accepted")
        body = json.dumps(event, ensure_ascii=False)
        if idempotency_key is not None:
            old = task_continuations.followup_for_key(con,task_id,idempotency_key,expected=expected,instruction=message)
            if old is not None:
                raise task_continuations.FollowupReplay(old)
        with contextlib.nullcontext() if con.in_transaction else store.immediate(con):
            accepted.update(id=store.add_message(con, task_id, "followup", body), body=body)
            if idempotency_key is not None:
                task_continuations.capture_followup_key(con,task_id,idempotency_key,message,expected,accepted['id'])
        return accepted["id"]

    def record():
        """Compare-and-set on the committed acceptance row: the same id, task, kind and exact body (with its
        token). A rolled-back insert whose id another process reused matches nothing and is never written."""
        if not accepted or con.in_transaction:
            return 0
        return con.execute("UPDATE messages SET body=? WHERE id=? AND task_id=? AND kind='followup' AND body=?",
                           (json.dumps(event, ensure_ascii=False), accepted["id"], task_id, accepted["body"])).rowcount
    try:
        result = _answer(con, rt, task_id, f"{FOLLOWUP_HEAD}\n\n{message}", accept=accept)
    except task_continuations.FollowupReplay as replay:
        return replay.receipt
    except Exception as error:
        # No exception text decides this: only a committed acceptance row is marked failed.
        event.update(status="failed", error=f"{type(error).__name__}: {error}"[:500])
        try:
            record()
        except Exception:  # the original error is the one the Orch must see
            pass
        raise
    event.update(result)
    if result.get("uncertain") and worker_kind(task["model"]) == "claude":
        event["status"] = "uncertain"
    try:
        if record() != 1:
            raise LookupError("the committed followup event row was not found")
    except Exception as error:
        problem = f"followup event not updated: {type(error).__name__}: {error}"
        result = dict(result, record_error=(f"{result['record_error']}; {problem}" if result.get("record_error")
                                            else problem)[:600])
    if idempotency_key is not None:
        result=dict(result,acceptance_id=accepted['id'],task_id=task_id,session_id=task['session_id'])
    return result


def retry_summary(con, task_id):
    """retry_count and the latest retry's target model and reason; the full history stays in the retry events."""
    rows = con.execute("SELECT body FROM messages WHERE task_id=? AND kind='retry' ORDER BY id", (task_id,)).fetchall()
    last = None
    if rows:
        try:
            body = json.loads(rows[-1]["body"])
            last = dict(model=body.get("to_model"), reason=limits.cap_text(body.get("reason")))
        except (ValueError, AttributeError):
            last = None
    return dict(retry_count=len(rows), last_retry=last)


def list_open(con, rt, *, now=None, stale_hours=None, attention_only=False):
    """Every open task. `worker_alive` only means the process/job exists, not that it is working; `last_report_at`
    (latest worker ack/progress/question/report) and `stale` (no such message for stale_hours, default 24 or
    ORCHD_STALE_HOURS) show silence. Both are labels: nothing here changes a task. attention_only drops healthy,
    non-stale running/acked/starting tasks;
    health-unknown ones stay listed."""
    from . import task_question_answers
    try:
        jobs = rt.live_jobs()
    except Exception:  # a failed status probe is not proof an Orch has exited
        jobs = None
    out = []
    now = time.time() if now is None else now
    hours = worker_health.stale_hours(stale_hours)
    heard_by_task = worker_health.worker_messages(con, store.OPEN)
    for t in store.open_tasks(con):
        if app_worker.enabled(t):
            alive = app_worker.health(t)
        elif worker_kind(t["model"]) == "codex":  # between turns there is no process, only a resumable thread
            alive = True if t["job_id"] and rt.pid_alive(t["job_id"]) else (
                None if t["status"] in ("question", "done", "blocked") else False)
        else:
            alive = claude_job_alive(jobs, t["job_id"])
        heard, reported = heard_by_task.get(t["id"], (None, False))
        stale = worker_health.is_stale(t["status"], heard if heard is not None else t["created_at"], now, hours)
        health = worker_health.assess(t["status"], alive, reported,
                                      task_id=t["id"], worktree=t["worktree"], branch=t["branch"], base=t["base"])
        out.append(dict(task_id=t["id"], repo=t["repo"], title=t["title"], status=t["status"],
                        model=task_model(t), model_reason=limits.cap_text(t['model_reason']), group_id=t['group_id'],
                        **retry_summary(con, t['id']),
                        auto_model=bool(t['auto_model']), auto_retry_count=t['auto_retry_count'],
                        worker_alive=alive, goal_id=t["goal_id"], goal_critical=t["goal_critical"],
                        worktree=t["worktree"], branch=t["branch"],
                        orch_thread=t["orch_thread"], note=t["note"], backend=t["backend"],
                        generation=t["generation"], turn_state=t["turn_state"],
                        uncertain_delivery=bool(con.execute("SELECT 1 FROM worker_deliveries WHERE task_id=? "
                            "AND generation IS ? AND state IN ('sending','uncertain') LIMIT 1",
                            (t["id"], t["generation"])).fetchone()),
                        pending=store.pending_answer_count(con, t["id"]),
                        latest_question_answer=task_question_answers.latest(con, t["id"]),
                        owner_health=owner_health(store.get_orch(con, t["orch_thread"]), jobs),
                        notification_delivery=store.notification_delivery(con, t["id"]),
                        last_report_at=heard, stale=stale, stale_after_hours=hours,
                        **health))
    return [r for r in out if needs_attention(r)] if attention_only else out


def needs_attention(row):
    """A list_open row attention_only keeps: anything but a healthy, non-stale starting/running/acked task."""
    return bool(row["stale"] or row["worker_health"] in ("orphan", "unknown") or row["uncertain_delivery"]
                or row["status"] not in ("starting", "running", "acked"))


def _record_usage(con, rt, task):
    if not task["session_id"]:
        return
    try:
        usage = (rt.codex_usage if worker_kind(task["model"]) == "codex" else rt.claude_usage)(task["session_id"])
    except Exception:  # usage is bookkeeping; never block a close
        return
    if usage:
        store.add_message(con, task["id"], "usage", json.dumps(dict(model=task["model"], **usage)))


CLOSE_LOCK_WAIT = 120  # seconds a close waits for the task's delivery lock before giving up


def close(con, rt, task_id, outcome=None, rating=None, lock_wait=CLOSE_LOCK_WAIT):
    """Stop the worker; remove the worktree only when nothing local would be lost.
    The task is closed only after its worker is confirmed stopped and its worktree removed or deliberately kept.
    Anything short of that raises, leaves status, worktree and events as they were and notes why, so close can
    simply be run again. Outcome and rating are written only with the successful close event.
    Concurrent closes of one task run one at a time and write a single close event."""
    if store.get_task(con, task_id)["status"] == "closed":
        return dict(task_id=task_id, closed=True, worktree="already closed")
    from . import workflow_runs
    workflow_runs.guard_close(con, task_id, outcome)
    if outcome is not None:
        _choice("outcome", outcome, OUTCOMES)
    if rating is not None and (isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 3):
        raise ValueError("rating must be an integer 1-3")
    locked = False
    try:
        with store.task_delivery(con, [task_id], timeout=lock_wait):
            locked = True
            return _close_locked(con, rt, task_id, outcome, rating)
    except TimeoutError:
        if locked:
            raise
        raise RuntimeError(f"close of {task_id} waited {lock_wait:g}s for the task's delivery lock (another close, "
                           "retry or adopt holds it); nothing changed, run close again") from None


def stuck_closes(con):
    """Read-only: open tasks whose last close attempt failed ("close pending"), with the error and what to do next."""
    out = []
    for t in store.open_tasks(con):
        note = t["note"] or ""
        if not note.startswith("close pending"):
            continue
        out.append(dict(task_id=t["id"], status=t["status"], worktree=t["worktree"], last_error=note,
                        next_step=f"run `orchd close {t['id']}` again; if the same error repeats, follow "
                                  "docs/runbooks/stuck-close.md (inspect the worktree, save or push what you need, "
                                  "then close again)"))
    return out


def _close_locked(con, rt, task_id, outcome, rating):
    """close's work under the task's delivery lock. The lock is not re-entrant: nothing here may take it again
    (no _wake, no adopt)."""
    task = store.get_task(con, task_id)
    from . import workflow_runs
    workflow_runs.guard_close(con, task_id, outcome)
    if task["status"] == "closed":  # another close finished while we waited for the lock
        return dict(task_id=task_id, closed=True, worktree="already closed")
    from . import task_continuations
    deferred = task_continuations.request_close(con,task_id,outcome,rating)
    if deferred is not None:
        return deferred
    fields = {k: v for k, v in (("outcome", outcome), ("rating", rating)) if v is not None}
    kept, step = None, f"worker {task['job_id']} not confirmed stopped"
    cleanup, absent = None, None
    try:
        if app_worker.enabled(task):
            cleanup = app_worker.stop(con, task)
        elif task["job_id"] or task["worktree"]:
            if os.name == "nt":
                for row in con.execute("SELECT identity FROM worker_viewers WHERE task_id=? AND generation=?",
                                       (task_id, "legacy")):
                    app_worker.stop_identity(row["identity"])
            cleanup = rt.stop_task_worker(worker_kind(task["model"]), task["job_id"],
                                          (task["worktree"], task["session_id"]))
        step = "worktree check or removal failed"
        if task["worktree"]:
            removable, reason = rt.worktree_state(task["worktree"], task["base"])
            kept = rt.remove_worktree(task["repo_path"], task["worktree"], task["base"]) if removable else reason
            if removable and reason == "worktree already gone":
                absent = reason
        else:
            absent = "no worktree was recorded"
    except Exception as e:  # not closed: status stays as it was, so close can simply be run again
        detail = error_detail(e)
        if cleanup:
            detail += f"; process cleanup: {json.dumps(cleanup)}"
        store.update_task(con, task_id, note=f"close pending, {step}, worktree kept (run close again): {detail}")
        raise RuntimeError(f"close of {task_id} not finished, {step}"
                           + (f", worktree {task['worktree']} left in place" if task["worktree"] else "")
                           + f": {detail}") from None
    from . import entry

    con.execute("BEGIN IMMEDIATE")  # usage + close event + terminal status land together or not at all
    try:
        task = store.get_task(con, task_id)
        if task["status"] == "closed":  # closed meanwhile by a caller outside this lock (an older orchd)
            con.execute("ROLLBACK")
            return dict(task_id=task_id, closed=True, worktree="already closed")
        stale = (task["note"] or "").startswith("close pending")
        _record_usage(con, rt, task)
        store.add_message(con, task_id, "close", json.dumps(dict(
            outcome=fields.get("outcome", task["outcome"]), rating=fields.get("rating", task["rating"]),
            **({"process_cleanup": cleanup} if cleanup else {}))))
        store.update_task(con, task_id, status="closed", **fields,
                          note=(f"worktree kept: {kept}" if kept else absent if absent else None if stale else task["note"]))
        affected_entries = entry.cancel_task_questions(con, task_id)
        task_continuations.finish_native_close(con,task_id)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    for entry_id in affected_entries:
        entry.deliver_outbound(con, rt, entry_id)
    return dict(task_id=task_id, closed=True,
                worktree=f"kept at {task['worktree']} ({kept})" if kept else "removed",
                **({"process_cleanup": cleanup} if cleanup else {}))


def view(con, rt, task_id):
    task = store.get_task(con, task_id)
    if app_worker.enabled(task):
        if task["status"] == "closed" or app_worker.health(task) not in ("alive", "idle", "active"):
            raise ValueError("app-server worker unavailable; inspect health before viewing")
        database = con.execute("PRAGMA database_list").fetchone()[2]
        rt.open_app_viewer(database, task)
        return f"opened {'terminal' if os.name == 'nt' else 'Ghostty'}: remote Codex thread {task['session_id']} (new window)"
    if not task["job_id"]:
        raise ValueError(f"task {task_id} has no worker")
    if worker_kind(task["model"]) == "codex":
        if rt.pid_alive(task["job_id"]):
            raise ValueError(f"task {task_id}'s codex worker is in a turn; `orchd watch` shows its progress")
        pid = rt.open_codex_viewer(task["worktree"], task["session_id"])
        if os.name == "nt" and pid:
            con.execute("INSERT OR IGNORE INTO worker_viewers VALUES(?,?,?)",
                        (task_id, "legacy", app_worker.identity(pid)))
        return f"opened Ghostty: codex resume {shlex.quote(task['session_id'])}"
    pid = rt.open_viewer(task["job_id"], worktree=task["worktree"])
    if os.name == "nt" and pid:
        con.execute("INSERT OR IGNORE INTO worker_viewers VALUES(?,?,?)",
                    (task_id, "legacy", app_worker.identity(pid)))
    return f"opened Ghostty: claude attach {shlex.quote(task['job_id'])}"


def orch_home():
    return paths.orch_home()


def start_orch(con, rt, model_key=None):
    from . import config
    key, _ = config.orch_model(model_key)
    model = ORCH_MODELS.get(key, key)
    home = orch_home()
    if not rt.claude_trusted(home):
        raise ValueError(f"Claude has not trusted {home}. Run `claude` in that directory once and accept "
                         "the trust prompt, then run `orchd orch start` again.")
    orch_id = "o" + uuid.uuid4().hex[:7]
    sock, job, session = rt.start_orch(orch_id, model, home)
    return store.register_orch(con, orch_id, "claude", model=model, socket=sock,
                               session_id=session, job_id=job)


def stop_orch(con, rt, orch_id, *, only_if_unbound=False):
    """Optionally reserve an unbound controller before stopping its process."""
    with store.task_delivery(con, [f"orch:{orch_id}"]):  # a revive (#72) cannot swap the job mid-stop
        with (store.immediate(con) if only_if_unbound else contextlib.nullcontext()):
            orch = store.get_orch(con, orch_id)
            if orch is None:
                raise ValueError(f"unknown orch {orch_id}")
            if only_if_unbound and con.execute("SELECT 1 FROM entries WHERE orch_id=?", (orch_id,)).fetchone():
                return
            from . import task_continuations
            if any(store.get_task(con, lease['task_id'])['orch_thread'] == orch_id
                   for lease in task_continuations.list_pending(con)):
                raise ValueError('retained continuation forbids controller stop; original owner unchanged')
            if only_if_unbound:
                # entry.bind rechecks this fence under the same SQLite write lock.
                store.stop_orch(con, orch_id)
        if orch["job_id"]:
            rt.stop_worker(orch["job_id"])
        store.stop_orch(con, orch_id)


RETRY_STOP_WAIT = 20  # x 0.5s = stop_task_worker's wait: bounded so an MCP call never hangs on a stuck worker
RETRY_LOCK_WAIT = 65  # seconds a retry waits for the task's close, answer flush or other retry to finish


def _retry_failed(con, task_id, stage, error, **fields):
    store.add_message(con, task_id, "retry_failed", json.dumps(dict(stage=stage, error=error[:500], **fields),
                                                              ensure_ascii=False))


def _stop_confirmed(rt, kind, job, marks):
    """Stop exactly this task's job or pid through close's helper and confirm it is gone. A Codex pid counts as
    ours only while its args name this task's worktree or thread, so a reused pid is never killed. A stop that
    cannot be confirmed (still running, or its state unreadable) returns the reason, never a success."""
    if not job and not any(marks):
        return None
    try:
        rt.stop_task_worker(kind, job, marks, wait=RETRY_STOP_WAIT * 0.5)
    except RuntimeError as e:
        return str(e) or "not confirmed stopped"
    return None


def _stop_old_worker(rt, task, con=None):
    if app_worker.enabled(task):
        try:
            app_worker.stop(con, task)
            return None
        except Exception as exc:
            return str(exc)
    return _stop_confirmed(rt, worker_kind(task["model"]), task["job_id"], (task["worktree"], task["session_id"]))


def _record_session_usage(con, rt, task, source):
    """Usage of one worker session, tagged with its session id so a later close or retry never counts it twice."""
    session = task["session_id"]
    if not session:
        return
    for row in con.execute("SELECT body FROM messages WHERE task_id=? AND kind='usage'", (task["id"],)):
        try:
            if json.loads(row["body"]).get("session_id") == session:
                return
        except (ValueError, AttributeError):
            continue
    try:
        usage = (rt.codex_usage if worker_kind(task["model"]) == "codex" else rt.claude_usage)(session)
    except Exception:  # usage is bookkeeping; never block a retry
        return
    if usage:
        store.add_message(con, task["id"], "usage", json.dumps(
            dict(model=task["model"], session_id=session, job_id=task["job_id"], source=source, **usage)))


def retry_message(con, task, from_model, to_model, reason, pending=()):
    latest = {kind: con.execute("SELECT body, evidence FROM messages WHERE task_id=? AND kind=? "
                                "ORDER BY id DESC LIMIT 1", (task["id"], kind)).fetchone()
              for kind in ("progress", "report")}
    lines = [f"Latest {kind}: {row['body']}" + (f"\nEvidence: {row['evidence']}" if row["evidence"] else "")
             for kind, row in latest.items() if row]
    history = "\n".join(lines) or "The previous worker sent no progress or report."
    answers = ""
    if pending:  # same framing as a flush, oldest first: each is an answer the previous worker never received
        heading = ("Pending answers (an uncertain delivery may already have reached the previous worker), oldest first:"
                   if app_worker.enabled(task) else "Answers the previous worker never received, oldest first:")
        answers = (f"\n\n{heading}\n\n"
                   + "\n\n".join(f"[orchd answer {task['id']}]\n{row['body']}" for row in pending))
    return task_message(task) + f"""

[orchd retry {task['id']}]
You replace the previous worker of this task: {from_model} -> {to_model}. A retry on the same model is valid.
Reason: {reason}
{history}
The previous worker may have left uncommitted, untracked, stashed or committed work in this worktree and branch.
Keep all of it: inspect it with git status, git log and git stash list first, and never reset, clean, drop or
overwrite it. Continue from the existing worktree's results after checking the current state. Do not redo
completed work or actions already sent (PRs, comments, messages or other outward actions); inspect the task's
history and existing delivery evidence first. Any new outward action still needs an ask and explicit approval.
Continue the same task with the instructions and done_when above.{answers}

Start with: {worker_cli()} ack {task['id']}"""


class _Superseded(Exception):
    pass


def _abandon_new_worker(con, rt, task_id, kind, worktree, new, stage, error, fields):
    """The new worker started but retry cannot hand it the task: stop it, then record exactly what is left so the
    next retry or close finds it. If even that write fails, the raised error names the job so it is never lost."""
    stopped = _stop_confirmed(rt, kind, new["job_id"], (worktree, new["session_id"])) is None
    detail = f"{type(error).__name__}: {error}"
    state = "stopped" if stopped else "MAY STILL BE RUNNING"
    try:
        with store.immediate(con):
            _retry_failed(con, task_id, stage, detail, new_job_id=new["job_id"], new_session_id=new["session_id"],
                          new_stopped=stopped, **fields)
            if store.get_task(con, task_id)["status"] != "closed":  # never reopen a task a close finished
                store.update_task(con, task_id, status="failed", **new, backend="exec",
                                  generation=None, endpoint=None, control_endpoint=None,
                                  supervisor_identity=None, server_identity=None, active_turn=None,
                                  turn_state=None, last_completed_turn=None,
                                  note=f"retry failed at {stage}: new worker {new['job_id']} {state}: {detail}"[:1000])
    except Exception as write_error:
        raise RuntimeError(f"retry of {task_id} failed at {stage} ({detail}); new worker {new['job_id']} ({kind}) "
                           f"{state}, and recording it failed too: {type(write_error).__name__}: {write_error}") \
            from error


def retry(con, rt, task_id, model, reason, lock_wait=RETRY_LOCK_WAIT, backend=None, *, auto_event=None):
    """Replace a task's worker on the same worktree and branch with any model, recording from -> to and why.

    Runs under the task's cross-process lock (store.task_delivery, shared with answer flush, close and adopt), so
    the task is re-read and checked, the old worker stopped, the new one spawned and the result committed with
    no other lifecycle step in between. The SQLite write lock is only held for the final commit."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("retry needs a non-empty reason")
    if model == "escalate":  # the task's current worker failed it: next tier, other vendor first
        model = models.escalate(store.get_task(con, task_id)["model"])
    _choice("model", model, tuple(WORKER_MODELS))
    with store.task_delivery(con, [task_id], lock_wait):
        task = store.get_task(con, task_id)
        from . import task_continuations
        held = task_continuations.get(con,task_id)
        if held and held['state']!='released':
            raise ValueError('original continuation lease forbids replacement; release the original lease explicitly')
        if auto_event is not None:
            row = con.execute("SELECT body FROM messages WHERE id=? AND task_id=? AND kind='auto_retry_requested'",
                              (auto_event, task_id)).fetchone()
            if row is None:
                raise ValueError('invalid automatic retry event')
            expected = json.loads(row['body'])
            if (task['status'] in ('closed', 'starting') or not task['auto_model'] or task['auto_retry_count'] >= 1 or
                    worker_kind(task['model']) != 'codex' or any(task[k] != v for k, v in expected.items())):
                return None
            with store.immediate(con):
                store.update_task(con, task_id, auto_retry_count=1)
                store.add_message(con, task_id, 'auto_retry_claimed', str(auto_event))
        if task["status"] == "closed":
            raise ValueError(f"task {task_id} is closed")
        if task["status"] == "starting":
            raise ValueError(f"task {task_id} is still starting its first worker")
        if any(store.answer_target(con, row) is not None for row in store.pending_answers(con, task_id)):
            raise ValueError("task has session-bound followups pending; deliver or reconcile them before retry")
        target_backend = backend or (task["backend"] if worker_kind(WORKER_MODELS[model]) == "codex" else "exec")
        _choice("backend", target_backend, ("exec", "app-server"))
        if target_backend == "app-server" and worker_kind(WORKER_MODELS[model]) != "codex":
            raise ValueError("app-server requires Codex")
        worktree = task["worktree"]
        if not worktree or not rt.exists(worktree):
            raise ValueError(f"task {task_id} has no worktree to continue in ({worktree or 'none recorded'})")
        to_model, kind = WORKER_MODELS[model], worker_kind(WORKER_MODELS[model])
        if kind == "claude" and not rt.claude_trusted(task["repo_path"]):
            raise ValueError(f"Claude has not trusted {task['repo_path']}. Ask Operator to run `claude` there once and "
                             "accept the trust prompt, then retry again.")
        from_model = task["model"]
        old = dict(old_model=from_model, old_job_id=task["job_id"], old_session_id=task["session_id"])
        fields = dict(to_model=to_model, reason=reason, **old)
        not_stopped = _stop_old_worker(rt, task, con)
        if not_stopped:
            _retry_failed(con, task_id, "stop", not_stopped, **fields)
            raise ValueError(f"task {task_id}'s worker {task['job_id']} did not stop; no new worker was started: "
                             f"{not_stopped}")
        _record_session_usage(con, rt, task, "retry")
        attempt = con.execute("SELECT COUNT(*) FROM messages WHERE task_id=? AND kind IN ('retry','retry_failed')",
                              (task_id,)).fetchone()[0] + 1
        # A fresh socket and log per attempt: the old ones are stale, and a failed write can repeat the count.
        directory, tag = Path(rt.socket_path(task_id)).parent, f"r{attempt}-{uuid.uuid4().hex[:6]}"
        pending = store.pending_answers(con, task_id)  # FIFO; they become the new worker's, with a receipt below
        prompt = retry_message(con, task, from_model, to_model, reason, pending)
        if target_backend == "app-server":
            try:
                store.update_task(con, task_id, status="running", note=None)
                current = app_worker.start(con, rt, task, prompt, to_model, pending, brief=app_brief(worktree, task["repo"], paths.projects_dir()))
                store.add_message(con, task_id, "retry", json.dumps(dict(**fields,
                    from_model=from_model, new_job_id=current["job_id"], new_session_id=current["session_id"],
                    answers_delivered=len(pending), generation=current["generation"])))
                return store.get_task(con, task_id)
            except Exception as exc:
                _retry_failed(con, task_id, "app-server start", str(exc), **fields)
                store.update_task(con, task_id, status="failed", note=f"retry failed: {exc}")
                raise
        new = dict(model=to_model, job_id=None, session_id=None, socket=None)
        stage = "spawn"
        try:
            if kind == "codex":  # the first turn's prompt is delivered once its thread has started
                new["job_id"], new["session_id"] = rt.start_codex_worker(
                    worktree, str(directory / f"codex-{tag}.jsonl"),
                    worker_brief(worker_cli(), kind, worktree, task["repo"], paths.projects_dir()) + "\n\n" + prompt, to_model)
            else:
                new["socket"] = rt.worker_socket(task_id, tag)
                new["job_id"], new["session_id"] = rt.start_worker(worktree, new["socket"], worker_brief(worker_cli(), worktree=worktree, repo=task["repo"], projects=paths.projects_dir()),
                                                                   to_model)
                stage = "send"
                rt.send_uds(new["socket"], new["session_id"], prompt)
            stage = "commit"
            with store.immediate(con):
                if not rt.exists(worktree):
                    raise _Superseded(f"worktree {worktree} was removed")
                # Guards against a lifecycle step that did not take the task lock (an older orchd's close).
                changed = con.execute(
                    "UPDATE tasks SET model=?, job_id=?, session_id=?, socket=?, status='running', updated_at=?, "
                    "note=CASE WHEN note LIKE 'retry failed%' THEN NULL ELSE note END "  # a stale failure note
                    "WHERE id=? AND status<>'closed' AND job_id IS ?",
                    (*new.values(), time.time(), task_id, task["job_id"])).rowcount
                if changed != 1:
                    raise _Superseded("the task was closed or its worker changed while retrying")
                store.update_task(con, task_id, backend="exec", generation=None, endpoint=None,
                                  control_endpoint=None, supervisor_identity=None, server_identity=None,
                                  active_turn=None, turn_state=None, last_completed_turn=None)
                store.mark_read(con, [row["id"] for row in pending])  # the same receipt an answer flush writes
                for row in pending:
                    store.add_message(con, task_id, "answer", row["body"], evidence=row["evidence"],
                                      entry_reply_id=row["entry_reply_id"])
                store.add_message(con, task_id, "retry", json.dumps(
                    dict(from_model=from_model, to_model=to_model, reason=reason, new_job_id=new["job_id"],
                         new_session_id=new["session_id"], answers_delivered=len(pending), **old),
                    ensure_ascii=False))
        except Exception as error:  # keep the worktree, branch, data and queued answers; retry can run again
            if new["job_id"] is None:
                text = f"{type(error).__name__}: {error}"
                _retry_failed(con, task_id, stage, text, **fields)
                store.update_task(con, task_id, status="failed", note=f"retry failed: {text}"[:1000])
                raise
            _abandon_new_worker(con, rt, task_id, kind, worktree, new, stage, error, fields)
            raise
    return store.get_task(con, task_id)


def _notify_orch(con, rt, orch_id, codex_bin, text):
    orch = store.get_orch(con, orch_id)
    if orch is not None and orch["kind"] == "claude":
        orch_revive.send(con, rt, orch_id, text)  # revives an Orch the daemon retired for idling (#72)
    else:  # Codex Orch, or an owner that was never registered
        rt.wake_orch(codex_bin, orch_id, text)


def _adopt_summary(con, task):
    parts = [f"status={task['status']}"]
    for kind in ("question", "report"):  # read or not: a read-but-unanswered question must not vanish
        m = store.latest_message(con, task["id"], kind)
        if m is not None:
            parts.append(f"latest {kind}: {_short(m['body'])}")
    return "; ".join(parts)


def _sweep_entry_questions(con, new_orch):
    """#60: open questions stranded on a previous owner follow the entry bound to the new Orch.

    Runs inside adopt's write transaction, so the entry binding is read under the lock and any error
    rolls the task move back with it (`orchd entry reconcile` backfills older strandings)."""
    from . import entry
    for bound in con.execute("SELECT * FROM entries WHERE orch_id=?", (new_orch,)).fetchall():
        entry.sweep_questions(con, bound, "orchd", f"adopt by {new_orch}")


def adopt(con, rt, new_orch, task_ids=(), from_orch=None, force=False, tasks_only=False):
    """Operator-run (CLI) transfer of open tasks to another Orch. Never automatic.

    Received intake receipts (#62) move with the tasks, in the same transaction: those owned by each old Orch
    the move names (every owner of the listed tasks, or --from). acked and excluded receipts keep their owner.
    With --from, an old Orch that has no open task but still has received receipts is adopted too.
    With tasks_only, explicit task ids are required and received intake receipts and their notifications
    stay with their current owners. Use this when splitting one old owner's tasks across new owners.

    An old owner that is alive or unknown is refused unless force; only a confirmed-dead one moves freely.
    Unknown is not live proof. The move commits first, then both Orchs are woken best-effort: a failed wake
    never undoes or repeats the move. The result explicitly says committed, with notification failures
    recorded on the event row (or returned if recording itself failed). Each wake is serialized with
    further moves of those tasks; superseded acquisitions are omitted from the target's wake.
    """
    task_ids = list(dict.fromkeys(task_ids))
    if tasks_only and not task_ids:
        raise ValueError("tasks-only adoption requires explicit task ids")
    if not task_ids and not from_orch:
        raise ValueError("name the task ids to adopt, or --from OLD_ORCH for all of its open tasks")
    target = store.get_orch(con, new_orch)
    if target is None:
        raise ValueError(f"unknown orch {new_orch}; the new owner must be registered")
    if target["stopped_at"] is not None:
        raise ValueError(f"orch {new_orch} is stopped")
    if from_orch == new_orch:
        raise ValueError(f"orch {new_orch} cannot adopt from itself")
    try:
        jobs = rt.live_jobs()
    except Exception:
        jobs = None
    target_health = owner_health(target, jobs)
    if target_health["state"] == "dead":
        raise ValueError(f"orch {new_orch} is dead ({target_health['reason']})")
    open_by_id = {t["id"]: t for t in store.open_tasks(con)}
    if task_ids:
        for tid in task_ids:
            if tid not in open_by_id:
                store.get_task(con, tid)  # KeyError for unknown ids
                raise ValueError(f"task {tid} is closed")
            if from_orch and open_by_id[tid]["orch_thread"] != from_orch:
                raise ValueError(f"task {tid} belongs to {open_by_id[tid]['orch_thread']}, not {from_orch}")
        tasks = [open_by_id[t] for t in task_ids]
    else:
        tasks = [t for t in open_by_id.values() if t["orch_thread"] == from_orch]
        if not tasks and not intake.received_of(con, [from_orch]):
            raise ValueError(f"nothing to adopt: orch {from_orch} has no open tasks or received intake receipts")
    for t in tasks:
        if t["orch_thread"] == new_orch:
            raise ValueError(f"task {t['id']} already belongs to {new_orch}")
    olds = {}
    old_rows = {}
    if from_orch and from_orch != new_orch:  # a task-less adopt (receipts only) is gated like any other
        old_rows[from_orch] = store.get_orch(con, from_orch)
        olds[from_orch] = owner_health(old_rows[from_orch], jobs)
    for t in tasks:
        owner = t["orch_thread"]
        if owner not in olds:
            old_rows[owner] = store.get_orch(con, owner)
            olds[owner] = owner_health(old_rows[owner], jobs)
    blocked = {o: h for o, h in olds.items() if h["state"] != "dead"}
    if blocked and not force:
        detail = ", ".join(f"{o} is {h['state']} ({h['reason']})" for o, h in blocked.items())
        raise ValueError(f"refusing to adopt: {detail}. Only a confirmed-dead owner moves without --force; "
                         "unknown is not proof the owner is gone")
    moved_receipts = []

    def in_transaction(c):
        if not tasks_only:
            _sweep_entry_questions(c, new_orch)
            moved_receipts[:] = intake.adopt_receipts(c, [o for o in olds if o != new_orch], new_orch)

    moves = store.AdoptionMoves(target, old_rows, in_transaction)
    for t in tasks:
        health = olds[t["orch_thread"]]
        body = f"adopted from {t['orch_thread']} ({health['state']}): {_adopt_summary(con, t)}"
        evidence = json.dumps(dict(from_orch=t["orch_thread"], to_orch=new_orch, forced=bool(force),
                                   recipient_orch=new_orch, old_owner_health=health,
                                   **({'tasks_only': True} if tasks_only else {})), ensure_ascii=False)
        moves.append((t["id"], t["orch_thread"], body, evidence))
    message_ids = store.move_task_orch(con, moves, new_orch)
    old_notices = {}
    notification_errors = {}
    error_recording_failures = {}
    for owner, health in olds.items():
        if health["state"] == "dead":
            continue  # confirmed dead: nobody to tell
        owned = [t for t in tasks if t["orch_thread"] == owner]
        if not owned:
            continue  # receipts only: a task-bound notice has no task to hang on
        text = (f"[orchd] Operator moved {len(owned)} task(s) from you to {new_orch}: "
                + ", ".join(f"{t['repo']}/{t['id']}" for t in owned) + ". They are no longer yours.")
        mid = None
        try:
            with store.task_delivery(con, [t["id"] for t in owned]):
                # Removal notices describe this event, and make no current-ownership claim if the
                # old owner has since reacquired any of the tasks.
                if any(store.get_task(con, t["id"])["orch_thread"] == owner for t in owned):
                    text = text.replace("They are no longer yours.", "Historical transfer; check inbox for current ownership.")
                mid = store.add_message(con, owned[0]["id"], "adopt_notice", text,
                                        json.dumps(dict(old_orch=owner, to_orch=new_orch,
                                                        recipient_orch=owner, task_ids=[t["id"] for t in owned])))
                con.execute("UPDATE messages SET recipient_orch=? WHERE id=?", (owner, mid))
                _notify_orch(con, rt, owner, owned[0]["codex_bin"], text)
                old_notices[owner] = True
        except Exception as error:  # evidence stays queryable on the event row
            failure = f"{type(error).__name__}: {error}"[:500]
            notification_errors[owner] = failure
            try:
                if mid is not None:
                    con.execute("UPDATE messages SET wake_error=? WHERE id=?", (failure, mid))
                else:  # notice INSERT failed after the transfer committed: use its durable adopt events
                    con.executemany("UPDATE messages SET notice_error=?, notice_recipient=? WHERE id=?",
                                    [(failure, owner, mid) for t, mid in zip(tasks, message_ids)
                                     if t["orch_thread"] == owner])
            except Exception as recording_error:
                error_recording_failures[owner] = f"{type(recording_error).__name__}: {recording_error}"[:500]
            old_notices[owner] = False
    superseded = None
    current = tasks
    new_owner_error = None
    try:
        with store.task_delivery(con, [t["id"] for t in tasks]):
            current = [t for t in tasks if store.get_task(con, t["id"])["orch_thread"] == new_orch]
            superseded = [t["id"] for t in tasks if t not in current]
            # Never announce a stale acquisition. The committed events stay in history; only tasks
            # still owned by the target are included in its current acquisition wake.
            if current:
                text = (f"[orchd] adopted {len(current)} task(s) from "
                        + ", ".join(sorted({t["orch_thread"] for t in current})) + ": "
                        + ", ".join(f"{t['repo']}/{t['id']}" for t in current)
                        + " — 請呼叫 orchd 的 inbox 工具讀取。")
                _notify_orch(con, rt, new_orch, current[0]["codex_bin"], text)
            new_woken = bool(current)
    except Exception as error:
        new_woken = False
        new_owner_error = f"{type(error).__name__}: {error}"[:500]
        try:
            con.executemany("UPDATE messages SET wake_error=? WHERE id=?",
                            [(new_owner_error, mid) for t, mid in zip(tasks, message_ids) if t in current])
        except Exception as recording_error:
            error_recording_failures[new_orch] = f"{type(recording_error).__name__}: {recording_error}"[:500]
    return dict(committed=True, adopted=[t["id"] for t in tasks], intake_receipts=list(moved_receipts),
                to_orch=new_orch, forced=bool(force),
                **({'tasks_only': True} if tasks_only else {}),
                superseded=superseded, notification_errors=notification_errors,
                new_owner_error=new_owner_error, error_recording_failures=error_recording_failures,
                from_orch={o: h["state"] for o, h in olds.items()},
                new_owner_health=target_health, new_owner_woken=new_woken, old_owner_notified=old_notices)
