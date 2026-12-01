"""Per-task branches and authorized checkpoints for the selected-task workflow and its queue.

Opt-in per project: nothing here runs (no git call, no ledger field) unless `harmony.json` sets

    "execution": {"branches": {"base": "main", "prefix": "task/", "remote": "origin"}}

`base` is the approved project base and is required; `prefix` and `remote` default as shown.

Ownership lives on the canonical execution record, the task's ledger, as a top-level `branch` that outlives any one
workflow: name, base ref and base revision, the workflows that used it and its checkpoints. Corrections,
continuations, retries and resumed sessions read that record, so they stay on the one branch. The record is durable
(`creating`) before the branch exists, so an interrupted transition finishes instead of creating a second one. A
branch whose work has merged into the base is retired to `previous` and later work gets the next generation.

Accepted work is carried forward (`carry_base`): a new branch starts from the base plus every task's accepted work
(a reviewed, passing checkpoint of a workflow whose release gate was completed) that the base lacks, merged only
without conflict, and the branch record names what it `carried`. When the project is Harmony itself, each worker
runs that same committed package (`worker_package`) and refuses to start a provider from an older copy
(`runtime_problem`), and while a live worker an earlier Harmony started runs, the queue holds so its older supervisor
cannot start the next task from that copy (`stale_workers`, task_queue). An existing branch lacking accepted work is
never entered silently (`_carry_problem`). Failed, unreviewed, WIP or still-awaiting work is never carried; gone or
conflicting accepted work holds new work with the next action instead of starting it without that work.

`ensure` runs in the worker before every provider start. It never forces a switch: unless the checkout is already on
the task's own branch it refuses while another writer is active, a git operation is in progress, HEAD is detached or
anything is staged, unstaged or untracked. A refusal leaves the tree untouched, stops the workflow (guarded, and
resumable by Start) and names the next action.

Execution approval never permits a commit. A checkpoint is a scoped commit of exactly the paths and content that were
authorized: either the existing `commit` approval (which holds the project's review gates; its verified result is
recorded on that request), or an explicit, separately recorded WIP authorization, whose commit is labelled `WIP:` and
carries its real review state in its trailers. Other staged, unstaged and untracked work stays where it was. One
authorization makes one commit, and a commit whose record was interrupted is recognized by its trailer and tree, not
repeated. The authorization also binds the exact tree: the project's commit hooks still run, but a commit they changed
(other paths, other content, another label) is undone and refused, never recorded.

`queue_gate` lets the queue advance only when the checkout is safe to leave: clean, or left clean by the previous
task's authorized checkpoint. It is evaluated outside the queue lock. Otherwise the queue holds with the next action.

A standing checkpoint authorization (a human's record in the queue state, task_queue.py) lets an advance make that
checkpoint itself, through the same `commit` request, decision and execution record, with the decision naming the
authorization. It covers only what the records prove: `begin_phase`/`end_phase` note which paths each writer or
correction phase changed (`changes` on the branch record) and what the independent review saw (`reviewed`: the owned
paths, the mixed ones and every uncommitted path with its content), and the content must still be exactly that. A
path of mixed ownership (one a phase of this task changed that also held other work) and a path a human's
reconciliation records as restored by this task (reconcile, "restored") are covered only when the last passing
review saw exactly their current content; the checkpoint names them (`covers`). An uncommitted path nothing
attributes to this task (no recorded phase changed it and no reconciliation restores it through this task) is never
covered automatically, however the review saw it: it holds the queue, named, until a human names it as this task's
work (`request_checkpoint`, which the standing authorization then covers where the review saw its content, under
`covers.named`) or moves it aside. A review recorded before what it saw was noted counts as having seen the checkout
as it is now only while the content fingerprint its attempt judged is still the checkout's. A failed or unreviewed
workflow, a path the review did not see as it is now, a change since the review or a missing record holds the queue
instead. A reviewed, passing checkpoint that commits a restored path also brings the human's reconciliation up to
the bytes it commits (`_refresh_restorations`), so a correction's edit to restored work never leaves the record
naming an earlier draft that the successor's handoff (`accepted_work`) would then refuse.

`wrap_plan` gives the end-of-day closeout the recorded branches, commits, changed files and prepared draft PRs, and
reads only. `wrap_push` is reached only by an explicit authorization: a fast-forward push of a task branch's exact
tip, verified on the remote. A `publish` approval covers the one tip it was requested for (`request_publish`), so later
commits need a new one, and its verified push is recorded on that request. A closeout's named authorization covers what
it pushes then and is recorded on the branch only, so it satisfies no publish gate. Nothing here force-pushes, merges,
deploys or pushes a protected branch, and nothing creates a PR. Kickoff and queue transitions never touch a remote.

Lock order: checkout -> board -> ledger. Git runs under the checkout lock only, never under a board, ledger or queue
lock, and nothing holding one of those takes the checkout lock.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import fcntl
import functools
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

from harmony import task_evidence
from harmony import task_execution as te

store = te.store

KIND = "task-branch/v1"
ALWAYS_PROTECTED = ("main", "master")
IN_PROGRESS = (("MERGE_HEAD", "a merge"), ("CHERRY_PICK_HEAD", "a cherry-pick"), ("REVERT_HEAD", "a revert"),
               ("rebase-merge", "a rebase"), ("rebase-apply", "a rebase"), ("BISECT_LOG", "a bisect"))
MAX_SHOWN_PATHS = 8
MAX_SUMMARY = 1900
MAX_LISTED_FILES = 200
GIT_TIMEOUT_S = 60
PUSH_TIMEOUT_S = 180


class BranchError(store.StoreError):
    def __init__(self, message: str, code: int = 409):
        super().__init__(message, code=code)


# --------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------


def _git(root: Path, *args: str, check: bool = True, stdin: str | bytes | None = None, timeout: int = GIT_TIMEOUT_S,
         index: str | None = None, extra_env: dict | None = None, text: bool = True) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C", **(extra_env or {}))
    if index:
        env["GIT_INDEX_FILE"] = index
    try:
        done = subprocess.run(["git", *args], cwd=str(root), env=env, input=stdin, capture_output=True, text=text,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BranchError(f"git {args[0]} could not run ({exc}); nothing was changed. Next action: check that git "
                          "works in this checkout, then retry") from None
    if check and done.returncode != 0:
        detail = done.stderr or done.stdout or ""
        detail = (detail.decode(errors="replace") if isinstance(detail, bytes) else detail).strip()[:500]
        raise BranchError(f"git {args[0]} failed: {detail}")
    return done


def _rev(root: Path, ref: str) -> str | None:
    done = _git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False)
    return done.stdout.strip() if done.returncode == 0 else None


def _is_ancestor(root: Path, older: str, newer: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def snapshot(root: Path) -> dict:
    """The checkout as git reports it now. Reads only; a project that is not a repository root is refused."""
    root = Path(root)
    top = _git(root, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0 or os.path.realpath(top.stdout.strip()) != os.path.realpath(root):
        raise BranchError(f"{root} is not the root of a git checkout, so task branches cannot be used here. Next "
                          "action: remove execution.branches from harmony.json or run from the repository root")
    head = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    status = _git(root, "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all",
                  "--no-renames")
    staged, unstaged, untracked = [], [], []
    for entry in filter(None, status.stdout.split("\0")):
        state, path = entry[:2], entry[3:]
        if state == "??":
            untracked.append(path)
            continue
        if state[0] not in " !":
            staged.append(path)
        if state[1] not in " !":
            unstaged.append(path)
    operation = None
    for marker, label in IN_PROGRESS:
        found = _git(root, "rev-parse", "--git-path", marker).stdout.strip()
        if (root / found).exists():
            operation = label
            break
    return {"head": head.stdout.strip() if head.returncode == 0 else None, "head_sha": _rev(root, "HEAD"),
            "staged": staged, "unstaged": unstaged, "untracked": untracked, "operation": operation}


def _dirty_paths(snap: dict) -> list[str]:
    return sorted({*snap["staged"], *snap["unstaged"], *snap["untracked"]})


def _describe_dirty(snap: dict) -> str:
    paths = _dirty_paths(snap)
    shown = ", ".join(paths[:MAX_SHOWN_PATHS]) + (f" and {len(paths) - MAX_SHOWN_PATHS} more"
                                                  if len(paths) > MAX_SHOWN_PATHS else "")
    return (f"{len(snap['staged'])} staged, {len(snap['unstaged'])} unstaged and {len(snap['untracked'])} untracked "
            f"({shown})")


def _on_branch_text(snap: dict) -> str:
    return f"branch {snap['head']}" if snap["head"] else "a detached HEAD"


def _operation_problem(snap: dict) -> str | None:
    if not snap["operation"]:
        return None
    return (f"{snap['operation']} is in progress on {_on_branch_text(snap)}; nothing was changed. Next action: finish "
            "or abort it, then retry")


# --------------------------------------------------------------------------
# the record
# --------------------------------------------------------------------------


@contextlib.contextmanager
def _checkout_lock(board):
    directory = Path(board.workflow) / "executions"
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / ".checkout.lock", "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _shaped(record: object, task_id: int) -> dict | None:
    if record is None:
        return None
    if not (isinstance(record, dict) and record.get("kind") == KIND and isinstance(record.get("name"), str)
            and record.get("state") in ("creating", "ready") and isinstance(record.get("base_sha"), str)):
        raise BranchError(f"Task #{task_id}: the recorded branch has an unsupported shape; it is not overwritten. "
                          "Next action: inspect the execution ledger")
    return record


def same_repository(board, task_id: int, *, assignment_reader=None) -> bool:
    from harmony import task_projects
    # Old branch-only ledgers may predate a canonical ticket.
    if not (board.tickets / f"{task_id}.json").exists():
        return board.project_root.resolve() == board.board_root.resolve()
    return task_projects.repository(board, task_id, assignment_reader=assignment_reader) == board.project_root.resolve()


def record(board, task_id: int) -> dict | None:
    return _shaped(te.Ledger(board.workflow, task_id).load().get("branch"), task_id)


def _store_record(board, task_id: int, value: dict) -> None:
    ledger_store = te.Ledger(board.workflow, task_id)
    with ledger_store.locked():
        ledger = ledger_store.load()
        ledger["branch"] = value
        ledger_store.write(ledger)


def _owner(board, name: str | None) -> int | None:
    """The task whose ledger records `name` as its branch. An unreadable ledger simply owns nothing here: the
    queue's slot check already holds the checkout for it."""
    if name is None:
        return None
    for path in sorted(Path(board.workflow, "executions").glob("*.json")):
        if path.stem.isdigit() and same_repository(board, int(path.stem)):
            with contextlib.suppress(store.StoreError):
                found = record(board, int(path.stem))
                if found and found["name"] == name:
                    return int(path.stem)
    return None


def _protected(policy: dict, name: str) -> bool:
    return name == policy["base"] or name in ALWAYS_PROTECTED


def _slug(title: object) -> str:
    words = re.findall(r"[a-z0-9]+", title.lower()) if isinstance(title, str) else []
    return "-".join(words)[:40].rstrip("-") or "work"


def _branch_name(policy: dict, task_id: int, title: object, generation: int) -> str:
    suffix = f"-g{generation}" if generation > 1 else ""
    return f"{policy['prefix']}{task_id}-{_slug(title)}{suffix}"


def _writers(board, live, exclude: int | None) -> str | None:
    from harmony import task_queue  # the queue imports this module; only its slot check is needed here
    return task_queue.slot_problem(board, live, probe_workers=True, exclude=exclude)


def _switch_problem(board, snap: dict, task_id: int, live) -> str | None:
    """Why the checkout may not leave its current branch for this task now. Reads only."""
    writers = _writers(board, live, task_id)
    if writers:
        return (f"Task #{task_id} needs this checkout, but {writers}. Next action: wait for it to finish or stop, "
                "then retry")
    problem = _operation_problem(snap)
    if problem:
        return problem
    if snap["head"] is None:
        return (f"the checkout is on a detached HEAD, so switching to Task #{task_id}'s branch could strand its "
                "commits. Next action: switch to a branch yourself, then retry")
    if _dirty_paths(snap):
        return (f"the checkout on {_on_branch_text(snap)} has uncommitted work: {_describe_dirty(snap)}. It was not "
                f"carried to Task #{task_id}, discarded or stashed, and no switch was forced. Next action: commit it "
                "on its own branch, move it aside yourself or use `nlh task branch checkpoint` for its task, then "
                "retry")
    return None


def _merged(root: Path, policy: dict, rec: dict) -> bool:
    """The work is in the base: the tip (or, if the branch is gone, its last checkpoint) moved past the recorded
    base revision and is reachable from the base. A squash merge is not detectable here."""
    base = _rev(root, f"refs/heads/{policy['base']}")
    checkpoints = rec.get("checkpoints") or []
    tip = _rev(root, f"refs/heads/{rec['name']}") or (checkpoints[-1]["sha"] if checkpoints else None)
    return bool(base and tip and tip != rec["base_sha"] and _is_ancestor(root, tip, base))


# --------------------------------------------------------------------------
# carrying accepted work forward
# --------------------------------------------------------------------------

CARRY_NAME, CARRY_EMAIL = "Harmony carry-forward (local)", "carry-forward@harmony.invalid"


def _stamp(value: object) -> float | None:
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _workflow_rows(ledger: dict) -> list[dict]:
    """The task's workflows in the order they were claimed: its history, then the active one."""
    rows = [h for h in ledger.get("history") or [] if isinstance(h, dict)]
    return rows + ([ledger["active"]] if isinstance(ledger.get("active"), dict) else [])


def _governing(rows: list[dict], checkpoint: dict) -> dict | None:
    """The workflow whose result a checkpoint records: the one it names, else the last claimed at or before it was
    made. A checkpoint is made after its workflow's final review, so it may well follow that workflow's end."""
    if checkpoint.get("workflow_id"):
        return next((r for r in rows if r.get("workflow_id") == checkpoint["workflow_id"]), None)
    at = _stamp(checkpoint.get("at"))
    began = [r for r in rows if at is not None and (_stamp(r.get("claimed_at")) or float("inf")) <= at]
    return began[-1] if began else None


def _all_checkpoints(rec: dict) -> list[dict]:
    """Every checkpoint of the task's branch, oldest generation first: a retired generation (`previous`) keeps its
    own, and they are as much the task's work as the current generation's."""
    generations = [g for g in rec.get("previous") or [] if isinstance(g, dict)] + [rec]
    return [c for g in generations for c in g.get("checkpoints") or [] if isinstance(c, dict)]


def accepted_checkpoint(ledger: dict) -> dict | None:
    """A task's latest accepted work: its last reviewed checkpoint, in any branch generation, whose review passed,
    recording a workflow that completed (a human completed its release gate), during that workflow or after it ended
    (_governing). A WIP, failed or unreviewed checkpoint, and one of a workflow that failed, stopped or still awaits
    its final review, is never accepted."""
    rec = ledger.get("branch") if isinstance(ledger.get("branch"), dict) else {}
    rows = _workflow_rows(ledger)
    for checkpoint in reversed(_all_checkpoints(rec)):
        if checkpoint.get("label") == "reviewed" and checkpoint.get("review") == "passed" \
                and isinstance(checkpoint.get("sha"), str) \
                and (_governing(rows, checkpoint) or {}).get("outcome") == "completed":
            return checkpoint
    return None


def _owned_matches(root: Path, commit: str, owned: dict) -> bool:
    """Whether `commit` holds each owned path exactly as its review saw it (_path_entry), and changes nothing else."""
    changed = set(filter(None, _git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames",
                                    commit).stdout.split("\0")))
    if changed != set(owned):
        return False
    listing = {}
    for item in filter(None, _git(root, "ls-tree", "-z", "--full-tree", commit, "--", *owned).stdout.split("\0")):
        meta, path = item.split("\t", 1)
        mode, _, blob = meta.split()
        listing[path] = (mode, blob)
    present = [p for p in sorted(owned) if owned[p] != "deleted"]
    if any(p in listing for p in owned if owned[p] == "deleted") or any(p not in listing for p in present):
        return False
    for path, data in zip(present, _blobs(root, [listing[p][1] for p in present])):
        mode, entry = listing[path][0], owned[path]
        if entry.startswith("link:"):
            if mode != "120000" or data.decode(errors="surrogateescape") != entry[len("link:"):]:
                return False
        elif entry != f"file:{mode == '100755'}:{hashlib.sha256(data).hexdigest()}":
            return False
    return True


def _reviewed_paths(change: dict | None) -> dict:
    """The paths a review record covers with their reviewed content: the owned ones and the mixed ones it saw. A path
    both owned and mixed (it changed outside any recorded phase, so its owned entry went stale: begin_phase) holds
    the content the review actually saw, which is its mixed entry."""
    change = change if isinstance(change, dict) else {}
    return {**store._dict(change.get("owned")), **store._dict(change.get("mixed"))}


def _reviewed_commit(root: Path, reviewed: dict) -> str | None:
    """A local commit holding exactly the reviewed, uncheckpointed change: one parent, the head its review saw, and
    every path that review saw changed (owned and mixed alike, with the content it saw) and nothing else. A human may
    commit reviewed work by hand; that is the same work, while a commit of only part of it (say, the owned paths
    without the mixed ones) is not: accepting it would let the rest disappear from successor branches."""
    head, full = reviewed.get("head_sha"), _reviewed_paths(reviewed)
    if not (isinstance(head, str) and _rev(root, head) and full):
        return None
    listed = _git(root, "rev-list", "--branches", "--parents", "--not", head, check=False).stdout.splitlines()
    for line in listed:
        commit, *parents = line.split()
        if parents == [head] and _owned_matches(root, commit, full):
            return commit
    return None


MAX_REVIEWED_KEPT = 10


def _reviewed_changes(rec: dict) -> list[dict]:
    """Every reviewed change the branch records, in every generation: each generation's latest (`reviewed`) and the
    earlier workflows' it kept (`reviewed_earlier`), so none a completed workflow left is lost to a later review."""
    found = []
    for generation in [*(rec.get("previous") or []), rec]:
        changes = generation.get("changes") if isinstance(generation, dict) else None
        if isinstance(changes, dict):
            found += [c for c in [*(changes.get("reviewed_earlier") or []), changes.get("reviewed")]
                      if isinstance(c, dict)]
    return found


def _raw_state(root: Path, ledger: dict) -> dict | None:
    """What a task's completed work is from its ledger and Git alone, or None when no workflow of it completed:
    {"state", "sha"?, "workflow_id", "completed_at", "why"}.

    "checkpoint" is accepted_checkpoint; "reviewed_commit" a reviewed change its completed workflow left uncommitted
    that a local commit holds exactly (_reviewed_commit); "missing" such a change no commit holds; "no_code" a
    completed workflow of a recorded branch that changed nothing and whose ledger records no change or checkpoint in
    any generation ("unplaced" when it records some, yet the branch holds none); "unrecorded" commits on its branch no review is
    recorded for; "unbranched" a task that completed before its branch was recorded, so where its work is cannot be
    read from its ledger (it may well be integrated: only a reconciliation says so). A reviewed change of a workflow
    that completed after the accepted checkpoint's own is that later work: an older checkpoint never stands for it.
    Nor does a checkpoint of only part of its own workflow's reviewed change stand for the rest (the paths it left
    uncommitted): that rest is "reviewed_commit" when a commit on the checkpoint holds exactly it, else "missing"."""
    rows = _workflow_rows(ledger)
    completed = [r for r in rows if r.get("outcome") == "completed"]
    if not completed:
        return None
    order = {r.get("workflow_id"): i for i, r in enumerate(rows)}
    rec = ledger.get("branch") if isinstance(ledger.get("branch"), dict) else {}
    checkpoint = accepted_checkpoint(ledger)
    governing = _governing(rows, checkpoint) if checkpoint else None
    completed_ids = {row.get("workflow_id") for row in completed}
    reviewed_changes = _reviewed_changes(rec)
    reviewed = max((change for change in reviewed_changes if isinstance(change, dict) and _reviewed_paths(change)
                    and change.get("workflow_id") in completed_ids),
                   key=lambda change: order[change["workflow_id"]], default=None)
    # A reviewed change still recorded (paths a checkpoint has not committed: _without) of the checkpoint's own
    # workflow or a later one is reviewed content the checkpoint does not hold: it never stands for that content.
    pending = reviewed is not None and order[reviewed["workflow_id"]] >= order.get(
        (governing or {}).get("workflow_id"), -1)
    partial = pending and checkpoint is not None and reviewed["workflow_id"] == governing.get("workflow_id")

    def later_unrecorded(held_sha: str, held_id: str, held: str) -> dict | None:
        """A workflow completed after the one whose work `held_sha` holds, with commits no review is recorded for:
        both the head its review saw and, while no later workflow was claimed, the branch tip itself. A commit made
        before the review leaves no owned or mixed path, and one made after it moves the tip, so neither an older
        checkpoint nor an older recovered reviewed commit is taken as that later work."""
        latest = completed[-1]
        if order[latest["workflow_id"]] <= order.get(held_id, -1):
            return None
        latest_review = next((change for change in reversed(reviewed_changes)
                              if change.get("workflow_id") == latest["workflow_id"]), {})
        tips = [latest_review.get("head_sha"),
                _rev(root, f"refs/heads/{rec['name']}") if rec.get("name") and rows[-1] is latest else None]
        moved = [tip for tip in tips if tip and tip not in (held_sha, rec.get("base_sha"))
                 and not _is_ancestor(root, tip, held_sha)]
        if not moved:
            return None
        return {"state": "missing", "workflow_id": latest["workflow_id"], "completed_at": latest.get("ended_at"),
                "why": f"workflow {latest['workflow_id']} completed with unrecorded commits at {moved[0][:12]}; its "
                       f"earlier {held} {held_sha[:12]} does not establish that work"}

    if pending:
        ended = next(r for r in completed if r.get("workflow_id") == reviewed["workflow_id"])
        # For a partial checkpoint the reviewed head is that checkpoint (_without), so the commit sought holds the
        # rest on top of it, and carrying that commit carries both.
        sha = _reviewed_commit(root, reviewed)
        paths = sorted(_reviewed_paths(reviewed))
        stated = {"workflow_id": reviewed["workflow_id"], "completed_at": ended.get("ended_at")}
        if sha:
            # A workflow that completed after this one, with commits no review records (say, committed before its
            # review, so its review saw no owned or mixed path), is not represented by this earlier commit.
            return later_unrecorded(sha, reviewed["workflow_id"], "reviewed commit") or {
                "state": "reviewed_commit", "sha": sha, **stated,
                "why": f"workflow {reviewed['workflow_id']}'s reviewed change, committed exactly as reviewed"
                       + (f" on its partial checkpoint {checkpoint['sha'][:12]}" if partial else "")}
        if partial:
            return {"state": "missing", "paths": paths, **stated,
                    "why": f"workflow {reviewed['workflow_id']} completed with a reviewed change its checkpoint "
                           f"{checkpoint['sha'][:12]} holds only part of; no checkpoint or commit holds the rest ("
                           + _listed(paths) + ")"}
        return {"state": "missing", "paths": paths, **stated,
                "why": f"workflow {reviewed['workflow_id']} completed with a reviewed change no checkpoint or "
                       "commit holds (" + _listed(paths) + ")"
                       + (f"; its earlier checkpoint {checkpoint['sha'][:12]} does not hold it" if checkpoint else "")}
    if checkpoint:
        return later_unrecorded(checkpoint["sha"], (governing or {}).get("workflow_id"), "checkpoint") or {
            "state": "checkpoint", "sha": checkpoint["sha"], "workflow_id": governing.get("workflow_id"),
            "completed_at": governing.get("ended_at"), "why": "its reviewed checkpoint"}
    stated = {"workflow_id": completed[-1].get("workflow_id"), "completed_at": completed[-1].get("ended_at")}
    if not rec.get("name"):
        return {"state": "unbranched", **stated,
                "why": f"workflow {stated['workflow_id']} completed before its branch was recorded, so where its "
                       "work is cannot be read from its ledger; record where it is (`nlh task branch reconcile`)"}
    tip = _rev(root, f"refs/heads/{rec['name']}")
    if tip is None:
        return {"state": "missing", **stated, "why": f"its recorded branch {rec['name']} is missing and no "
                "reviewed checkpoint establishes what it held"}
    recorded = set()
    for generation in [g for g in [*(rec.get("previous") or []), rec] if isinstance(g, dict)]:
        changes = store._dict(generation.get("changes"))
        # Owned and mixed alike: a path the writer changed that already held other work is still a recorded change.
        recorded |= set(store._dict(changes.get("owned"))) | set(store._dict(changes.get("mixed")))
        for change in [*(changes.get("reviewed_earlier") or []), changes.get("reviewed")]:
            recorded |= set(_reviewed_paths(change))
    recorded = sorted(recorded)
    if tip == rec.get("base_sha") and not recorded and not _all_checkpoints(rec):
        # Only a branch that holds nothing and whose ledger records no change or checkpoint in any generation.
        return {"state": "no_code", **stated, "why": f"workflow {stated['workflow_id']} completed without a change "
                                                     f"on {rec['name']}"}
    if tip == rec.get("base_sha"):
        return {"state": "unplaced", **stated,
                "why": f"its ledger records changes ({_listed(recorded) if recorded else 'checkpoints'}) "
                       f"but {rec['name']} holds nothing beyond its base and no accepted checkpoint says where they "
                       "are; record where it is (`nlh task branch reconcile`)"}
    return {"state": "unrecorded", "sha": tip, **stated,
            "why": f"{rec['name']} has commits beyond its base that no review is recorded for; they are not carried"}


RECONCILED = ("integrated", "restored", "deferred")


def _completed_state(root: Path, ledger: dict) -> dict | None:
    """_raw_state, unless a human's reconciliation of the task's latest completed workflow (reconcile) says how its
    work is held: "integrated" (in a named commit, which is carried like a checkpoint), "restored" (by another
    task's change, which carries it once accepted) or "deferred" (preserved, deliberately not carried, with why).
    A reconciliation of an earlier workflow does not cover later work. `found` keeps what the ledger alone shows."""
    raw = _raw_state(root, ledger)
    entry = ledger.get("reconciliation")
    if raw is None or not (isinstance(entry, dict) and entry.get("state") in RECONCILED
                           and entry.get("workflow_id") == _latest_completed(ledger)):
        return raw
    state = {"state": entry["state"], "workflow_id": raw.get("workflow_id"), "completed_at": raw.get("completed_at"),
             "found": raw["state"], "reconciled_at": entry.get("at"), "by": entry.get("by"),
             "why": f"{entry['state']} ({entry.get('why')}), recorded by {entry.get('by')}"}
    if entry["state"] == "integrated":
        state["sha"] = entry["commit"]
    elif entry["state"] == "restored":
        state.update(into_task=entry["into_task"], source=entry.get("source"),
                     restoration_entries=entry.get("restoration_entries"))
    elif entry.get("source"):
        state["source"] = entry["source"]
    return state


def _latest_completed(ledger: dict) -> str | None:
    completed = [r for r in _workflow_rows(ledger) if r.get("outcome") == "completed"]
    return completed[-1].get("workflow_id") if completed else None


def _completion_problem(board, task_id: int, ledger: dict) -> str | None:
    """A locally closed task must not disappear from carry-forward before its ledger settles."""
    active = store._dict(ledger.get("active"))
    if (active.get("state") == "awaiting_gate" and (board.tickets / f"{task_id}.json").is_file()
            and board.read_ticket(task_id).get("status") == "DONE"):
        return (f"Task #{task_id}'s locally completed workflow {active.get('workflow_id')} is not yet durably "
                "settled. Successor work stays queued. Use Retry checkpoint in Companion Inspect to finish "
                "finalization; any required human acceptance gate remains required.")
    return None


def completed_work(board, *, exclude: int | None = None) -> list[dict]:
    """[{"task_id", "state", "sha"?, "why", ...}] for every task with a completed workflow (_completed_state), by
    task, so work that is carried, reconciled, not carried or holding no code are told apart. Reads only; an
    unreadable ledger raises."""
    root, found = Path(board.project_root), []
    from harmony import task_projects
    # Legacy short-name origins share one catalogue for this scan. Re-reading
    # every ticket and recorder for each ledger can exhaust a connector's
    # response deadline. Nothing is cached across scans or authorization checks.
    project_snapshot = functools.cache(lambda: task_projects.assignments(board))
    for path in Path(board.workflow, "executions").glob("*.json"):
        if not path.stem.isdigit() or int(path.stem) == exclude or not same_repository(
                board, int(path.stem), assignment_reader=project_snapshot):
            continue
        try:
            ledger = te.Ledger(board.workflow, int(path.stem)).load()
        except store.StoreError as exc:
            raise BranchError(f"Task #{path.stem}'s execution ledger cannot be read ({exc.message}), so whether it "
                              "holds accepted work is unknown; nothing was started. Next action: repair it, then "
                              "retry") from None
        problem = _completion_problem(board, int(path.stem), ledger)
        state = ({"state": "pending_completion", "workflow_id": ledger["active"].get("workflow_id"), "why": problem}
                 if problem else _completed_state(root, ledger))
        if state:
            found.append({"task_id": int(path.stem), **state})
    return sorted(found, key=lambda work: work["task_id"])


CARRIED = ("checkpoint", "reviewed_commit", "integrated")


def accepted_work(board, *, exclude: int | None = None, audit: list[dict] | None = None,
                  restoring: int | None = None) -> list[dict]:
    """[{"task_id", "sha"}] of each task's accepted work, by task: its accepted checkpoint, the local commit that
    holds exactly the reviewed change its completed workflow left uncheckpointed, or the commit a reconciliation names
    as integrating it (completed_work, or the given `audit` of it). Reads only. An unreadable ledger is named, never
    skipped, and so is a completed, reviewed change nothing holds and work restored by a task not accepted since:
    each may hold accepted work. Work `exclude` restores is that task's own change."""
    works = completed_work(board, exclude=exclude) if audit is None else audit
    holders = {w["task_id"]: w for w in works}
    found = []
    for work in works:
        if work["state"] == "pending_completion":
            raise BranchError(work["why"])
        if work["state"] == "missing":
            raise BranchError(f"Task #{work['task_id']}'s {work['why']}, so it cannot be carried into new work, and no "
                              "work starts without it. Open that task's Inspect in Companion to prepare or approve "
                              "its reviewed checkpoint, or resolve its recovery action. Already-approved queued "
                              "work continues automatically when eligible.")
        if work["state"] == "restored" and work["into_task"] not in (exclude, restoring):
            holder = holders.get(work["into_task"]) or {}
            since = _stamp(holder.get("completed_at")) or 0
            entries = work.get("restoration_entries")
            # The holder's accepted commit must hold every restored path exactly as recorded, wherever in its history
            # the restoration was committed: any later result of the holder that lacks it does not carry it.
            committed = (_tree_entries(Path(board.project_root), holder["sha"], list(entries))
                         if holder.get("state") in CARRIED and holder.get("sha") and entries else {})
            if (not entries or since < (_stamp(work.get("reconciled_at")) or float("inf"))
                    or any(committed.get(path) != value for path, value in entries.items())):
                raise BranchError(f"Task #{work['task_id']}'s completed work is being restored by Task "
                                  f"#{work['into_task']}"
                                  + (f" from {work['source'][:12]}" if work.get("source") else "")
                                  + f", whose accepted commit does not establish the recorded restoration, "
                                  "so it cannot be carried into new work, and "
                                  f"no work starts without it. Next action: complete Task #{work['into_task']}, then "
                                  "retry")
        if work["state"] in CARRIED:
            found.append({"task_id": work["task_id"], "sha": work["sha"]})
    return found


def _accepted_history(board, *, exclude: int | None = None, for_supersession: bool = False) -> list[dict]:
    """Current accepted results to retain, or prior accepted results explaining reviewed supersession."""
    found = {}
    for work in completed_work(board, exclude=exclude):
        if work["state"] in CARRIED:
            sha = work["sha"]
        elif for_supersession and work["state"] == "restored" and work.get("source"):
            # Recovering its checkpoint does not erase the earlier review's
            # authority to explain changes to another task's accepted content.
            sha = work["source"]
        else:
            continue
        found.setdefault(sha, {"task_id": work["task_id"], "sha": sha})
        ledger = te.Ledger(board.workflow, work["task_id"]).load()
        rows = _workflow_rows(ledger)
        for checkpoint in _all_checkpoints(ledger.get("branch") or {}):
            older = checkpoint.get("sha")
            if (older and checkpoint.get("label") == "reviewed" and checkpoint.get("review") == "passed"
                    and (_governing(rows, checkpoint) or {}).get("outcome") == "completed"
                    and (for_supersession or
                         (_governing(rows, checkpoint) or {}).get("workflow_id") == work.get("workflow_id"))
                    and _is_ancestor(Path(board.project_root), older, sha)):
                found.setdefault(older, {"task_id": work["task_id"], "sha": older})
    return list(found.values())


@functools.lru_cache(maxsize=512)
def _commit_entries(root: Path, commit: str) -> dict[str, str]:
    """{path: its _path_entry form ("file:<executable>:<sha256>", "link:<target>" or "deleted")} for every path
    `commit` changes against its first parent."""
    changed = sorted(filter(None, _git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames",
                                       "-m", "--first-parent", commit).stdout.split("\0")))
    listing = {}
    for item in filter(None, _git(root, "ls-tree", "-z", "--full-tree", commit, "--", *changed).stdout.split("\0")
                       if changed else []):
        meta, path = item.split("\t", 1)
        mode, _, blob = meta.split()
        listing[path] = (mode, blob)
    present = [p for p in changed if p in listing]
    entries = {p: "deleted" for p in changed if p not in listing}
    for path, data in zip(present, _blobs(root, [listing[p][1] for p in present])):
        mode = listing[path][0]
        entries[path] = ("link:" + data.decode(errors="surrogateescape") if mode == "120000"
                         else f"file:{mode == '100755'}:{hashlib.sha256(data).hexdigest()}")
    return entries


def _tree_entries(root: Path, commit: str, paths: list[str]) -> dict[str, str]:
    """{path: its _path_entry form} for each of `paths` as `commit`'s tree holds it ("deleted" when absent)."""
    if not paths or _rev(root, commit) is None:
        return {}
    listing = {}
    for item in filter(None, _git(root, "ls-tree", "-z", "--full-tree", commit, "--", *paths).stdout.split("\0")):
        meta, path = item.split("\t", 1)
        mode, _, blob = meta.split()
        listing[path] = (mode, blob)
    present = [p for p in paths if p in listing]
    entries = {p: "deleted" for p in paths if p not in listing}
    for path, data in zip(present, _blobs(root, [listing[p][1] for p in present])):
        mode = listing[path][0]
        entries[path] = ("link:" + data.decode(errors="surrogateescape") if mode == "120000"
                         else f"file:{mode == '100755'}:{hashlib.sha256(data).hexdigest()}")
    return entries


@functools.lru_cache(maxsize=512)
def _reverted_paths(root: Path, accepted: str, descendant: str, approved: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Paths whose accepted content is missing or ambiguous in `descendant` and no later accepted edit supersedes.

    Content is checked, not ancestry or whole files: the accepted change is replayed onto `descendant` (a three-way
    merge from the accepted commit's parent), so a path whose accepted edit was undone while another edit of the same
    file was kept, or whose replay conflicts, counts as reverted. A later accepted commit (`approved`) supersedes a
    path only when it changed that path on a tree that still established the accepted content: its review then saw
    the accepted edit and changed it deliberately. One made on a tree that had already lost it supersedes nothing."""
    if accepted == descendant or not (parent := _rev(root, accepted + "^1")):
        return ()
    args = ("diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames")
    changed = set(filter(None, _git(root, *args, parent, accepted).stdout.split("\0")))
    if not changed:
        return ()
    kept = set(filter(None, _git(root, *args, parent, descendant).stdout.split("\0")))
    reverted = changed - kept
    # Replay in a temporary object database. This can inspect a read-only checkout and never changes its
    # refs, index, files or object store. Conflicting paths need separate reconciliation, while a cleanly
    # restored change is positive evidence that ancestry alone lost accepted content.
    objects = _git(root, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.strip()
    with tempfile.TemporaryDirectory(prefix="harmony-retention-") as temporary:
        storage = Path(temporary) / "objects"
        storage.mkdir()
        environment = {"GIT_OBJECT_DIRECTORY": str(storage), "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
        replay = _git(root, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
                      "--merge-base=" + parent, accepted, descendant, extra_env=environment, check=False, text=False)
        if replay.returncode not in (0, 1):
            raise BranchError("accepted content could not be verified: " + replay.stderr.decode(errors="replace")[:300])
        fields = replay.stdout.split(b"\0")
        tree = fields[0].decode().strip()
        conflicts = {os.fsdecode(path) for path in fields[1:] if path}
        reverted.update(conflicts)
        restored = _git(root, "diff", "--name-only", "--no-renames", "-z", descendant, tree,
                        extra_env=environment, text=False)
        reverted.update(os.fsdecode(path) for path in restored.stdout.split(b"\0")
                        if path and os.fsdecode(path) not in conflicts)
    for newer in approved:
        if (reverted and newer != accepted and _is_ancestor(root, accepted, newer)
                and _is_ancestor(root, newer, descendant) and (before := _rev(root, newer + "^1"))):
            established = set(reverted) - set(_reverted_paths(root, accepted, before))
            reverted.difference_update(set(_commit_entries(root, newer)) & established)
    if reverted:
        renames = _git(root, "diff-tree", "--no-commit-id", "--name-status", "-r", "-z", "-M",
                       "--diff-filter=R", accepted, descendant).stdout.split("\0")
        for source, destination in zip(renames[1::3], renames[2::3]):
            if source not in reverted:
                continue
            original = _tree_entries(root, accepted, [source]).get(source)
            moved = _tree_entries(root, descendant, [destination]).get(destination)
            # Similarity establishes a rename, not preservation of its accepted
            # behaviour. Exempt only an exact move; changed content needs the
            # reviewed supersession evidence above.
            if original and original != "deleted" and original == moved:
                reverted.discard(source)
    return tuple(sorted(reverted))


def _worktree_entry(root: Path, rel: str) -> str:
    path = root / rel
    if path.is_symlink():
        return "link:" + os.readlink(path)
    if not path.is_file():
        return "deleted"
    return f"file:{bool(os.stat(path).st_mode & 0o111)}:{hashlib.sha256(path.read_bytes()).hexdigest()}"


def reconcile(board, config: dict, task_id: object, *, state: str, why: str, actor: str, now: str,
              commit: str | None = None, into_task: object = None) -> dict:
    """A human's record of how a completed task's work is held when its ledger alone cannot carry it forward, for
    its latest completed workflow (_completed_state reads it; a later completed workflow is not covered):

    - "integrated": `commit` holds it and is already in the approved base (it is then carried like a checkpoint);
    - "restored": Task `into_task` restores it from `commit` in its own change, which carries it once accepted;
    - "deferred": it is preserved (at `commit`, if named) and deliberately not carried now, for the reason given.

    The record keeps exact provenance: what the ledger alone showed, the commit's changed paths with their content
    hashes against what the task's review saw, and, for a restoration whose task's branch is checked out, whether
    each path is in that checkout as committed. Earlier records are kept. Writes only that task's ledger; never a
    commit, a ref or the working tree."""
    policy = config.get("branches")
    if not policy:
        raise BranchError("task branches are not configured (execution.branches), so there is no work to reconcile")
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects
    board, config = task_projects.context(board, config, task_id)
    if state not in RECONCILED:
        raise BranchError(f"a reconciliation is one of {', '.join(RECONCILED)}, not {state!r}")
    if not (isinstance(why, str) and why.strip() and isinstance(actor, str) and actor.strip()):
        raise BranchError("a reconciliation needs the reason (--why) and the human recording it (--by)")
    root = Path(board.project_root)
    with _checkout_lock(board):
        ledger_store = te.Ledger(board.workflow, task_id)
        ledger = ledger_store.load()
        raw = _raw_state(root, ledger)
        if raw is None:
            raise BranchError(f"Task #{task_id} has no completed workflow, so there is no accepted work to reconcile")
        entry = {"state": state, "why": why.strip(), "by": actor.strip(), "at": now,
                 "workflow_id": _latest_completed(ledger), "found": {k: raw.get(k) for k in ("state", "sha", "why")}}
        sha = _rev(root, commit) if commit else None
        if commit and sha is None:
            raise BranchError(f"{commit} is not a commit in this repository; nothing was recorded")
        if state in ("integrated", "restored") and sha is None:
            raise BranchError(f"an {state} reconciliation names the commit that holds the work (--commit)")
        rec = ledger.get("branch") if isinstance(ledger.get("branch"), dict) else {}
        reviewed = next((_reviewed_paths(change) for change in reversed(_reviewed_changes(rec))
                         if change.get("workflow_id") == entry["workflow_id"]
                         and isinstance(change.get("owned"), dict)), None)
        if sha:
            entries = _commit_entries(root, sha)
            entry["provenance"] = {"commit": sha, "subject": _git(root, "show", "-s", "--format=%s", sha).stdout.strip(),
                                   "paths": {p: {"committed": e, **({"as_reviewed": reviewed.get(p) == e}
                                                                    if isinstance(reviewed, dict) else {})}
                                             for p, e in entries.items()},
                                   "reviewed_not_committed": sorted(set(reviewed or {}) - set(entries))}
        if state == "integrated":
            base = _rev(root, f"refs/heads/{policy['base']}")
            if base is None or not _is_ancestor(root, sha, base):
                raise BranchError(f"{sha[:12]} is not in the approved base {policy['base']}, so it does not integrate "
                                  f"Task #{task_id}'s work; record it as restored or deferred instead")
            held = _tree_entries(root, sha, sorted(reviewed)) if reviewed else {}
            if reviewed and any(held.get(path) != value for path, value in reviewed.items()):
                raise BranchError(f"{sha[:12]} does not contain the recorded reviewed change for Task #{task_id}; "
                                  "use the matching commit or record a reviewed restoration")
            if not reviewed and not entries:
                raise BranchError(f"{sha[:12]} changes nothing, so it cannot be what integrates Task #{task_id}'s "
                                  "work; name the commit that does")
            entry["commit"] = sha
            # What the record rests on: the reviewed content, or (no review recorded one) the human's statement.
            entry["verified"] = "reviewed_content" if reviewed else "stated"
        elif state == "restored":
            into = store.parse_task_id(into_task)
            if into == task_id:
                raise BranchError("a task's work is restored by another task (--into-task)")
            holder = record(board, into)
            if holder is None:
                raise BranchError(f"Task #{into} has no recorded branch, so it cannot restore Task #{task_id}'s work")
            entry.update(source=sha, into_task=into, into_branch=holder["name"])
            if snapshot(root)["head"] == holder["name"]:
                entry["restoration_entries"] = {p: _worktree_entry(root, p)
                                                for p in entry["provenance"]["paths"]}
                entry["provenance"]["in_checkout"] = {
                    p: "as_committed" if entry["restoration_entries"][p] == e["committed"] else "differs"
                    for p, e in entry["provenance"]["paths"].items()}
        elif sha:
            entry["source"] = sha
        with ledger_store.locked():
            ledger = ledger_store.load()
            if isinstance(ledger.get("reconciliation"), dict):
                ledger["reconciliations"] = (ledger.get("reconciliations") or []) + [ledger["reconciliation"]]
            ledger["reconciliation"] = entry
            ledger_store.write(ledger)
    return {"task_id": task_id, "reconciliation": entry,
            "message": f"Task #{task_id}'s work from workflow {entry['workflow_id']} is recorded as {state}"
                       + (f" in {entry['commit'][:12]}" if state == "integrated" else
                          f" by Task #{entry['into_task']} from {sha[:12]}" if state == "restored" else "")
                       + f": {entry['why']}"}


def carry_base(board, policy: dict, *, exclude: int | None = None, restoring: int | None = None) -> dict:
    """What new work starts from: the approved base with each accepted task's work (accepted_work) it lacks, so that
    work survives into the next task's branch and the runtime its worker runs (worker_package).
    {"sha", "base_sha", "carried": [{"task_id", "sha"}]}.

    Work already in the base is not carried; work that contains everything before it is used as it is. Otherwise it
    is combined only as git merges it without any conflict, in a merge commit labelled for the carried task: no hook
    runs and nothing is resolved, so it holds only reviewed, accepted content, and the same accepted work always gives
    the same commit. Accepted work that is gone or conflicts raises with the next action; nothing is chosen, dropped
    or combined silently, and no older version is used instead. Writes git objects only, never a ref, the index or
    the working tree."""
    root = Path(board.project_root)
    base = _rev(root, f"refs/heads/{policy['base']}")
    if base is None:
        raise BranchError(f"the approved base branch {policy['base']!r} does not exist here. Next action: create "
                          "or fetch it locally, or correct execution.branches.base in harmony.json")
    head, carried = base, []
    for work in accepted_work(board, exclude=exclude, restoring=restoring):
        sha = _rev(root, work["sha"])
        if sha is None:
            raise BranchError(f"Task #{work['task_id']}'s accepted checkpoint {work['sha'][:12]} is not in this "
                              "repository, so it cannot be carried into new work, and no work starts without it. "
                              "Next action: restore that commit here, then retry")
        if _is_ancestor(root, sha, head):
            continue
        carried.append({"task_id": work["task_id"], "sha": sha})
        if _is_ancestor(root, head, sha):
            head = sha
            continue
        merged = _git(root, "merge-tree", "--write-tree", "--name-only", "--no-messages", head, sha, check=False)
        if merged.returncode != 0:
            earlier = ", ".join(f"#{w['task_id']}" for w in carried[:-1])
            paths = sorted(set(filter(None, merged.stdout.split("\n")[1:]))) if merged.returncode == 1 else []
            detail = ("in " + ", ".join(paths[:MAX_SHOWN_PATHS])) if paths else (
                merged.stderr.strip()[:300] or "git merge-tree failed; it needs git 2.38 or later")
            raise BranchError(f"Task #{work['task_id']}'s accepted work conflicts with {policy['base']}"
                              + (f" and accepted Tasks {earlier}" if earlier else "") + f" ({detail}); nothing was "
                              "combined or created, and no work starts without it. Next action: combine them on "
                              f"{policy['base']} yourself, then retry")
        stamp = max(int(_git(root, "show", "-s", "--format=%ct", ref).stdout.strip()) for ref in (head, sha))
        identity = {"GIT_AUTHOR_NAME": CARRY_NAME, "GIT_AUTHOR_EMAIL": CARRY_EMAIL, "GIT_AUTHOR_DATE": f"{stamp} +0000",
                    "GIT_COMMITTER_NAME": CARRY_NAME, "GIT_COMMITTER_EMAIL": CARRY_EMAIL,
                    "GIT_COMMITTER_DATE": f"{stamp} +0000"}
        message = (f"Harmony carry-forward: accepted Task #{work['task_id']}\n\nIts accepted, reviewed work, merged "
                   "without a conflict so that later task branches and workers keep it; nothing was resolved.\n\n"
                   f"Harmony-Carry: {work['task_id']} {sha}\n")
        head = _git(root, "commit-tree", "--no-gpg-sign", merged.stdout.split("\n", 1)[0].strip(), "-p", head,
                    "-p", sha, stdin=message, extra_env=identity).stdout.strip()
    history = _accepted_history(board)
    approved = tuple(sorted({work["sha"] for work in _accepted_history(board, for_supersession=True)}))
    for work in history:
        task_id, sha = work["task_id"], work["sha"]
        if task_id == (restoring if restoring is not None else exclude):
            continue  # a reopened task may replace its own earlier accepted result
        if not _is_ancestor(root, sha, head):
            continue  # its current accepted result is carried above or restored by this task
        reverted = _reverted_paths(root, sha, head, approved)
        if reverted:
            raise BranchError(f"Task #{task_id}'s accepted work {sha[:12]} is not established in {_listed(reverted)}. "
                              "Next action: restore it or record the reviewed change that supersedes it, then retry")
    return {"sha": head, "base_sha": base, "carried": carried}


def _package_files(root: Path, commit: str) -> dict[str, tuple[str, int]]:
    """{path inside harmony/: (blob, mode)} of the package as committed at `commit`, tests aside."""
    listing = _git(root, "ls-tree", "-r", "-z", "--full-tree", commit, "--", "harmony", "docs/troubleshooting.md", text=False)
    files = {}
    guide = None
    for item in filter(None, listing.stdout.split(b"\0")):
        meta, path = item.split(b"\t", 1)
        mode, kind, blob = meta.decode().split()
        if os.fsdecode(path) == 'docs/troubleshooting.md':
            if kind == 'blob' and mode in ('100644', '100755'):
                guide = (blob, 0o644)
            continue
        parts = Path(os.fsdecode(path)).parts[1:]
        if kind == "blob" and mode in ("100644", "100755") and "tests" not in parts and "__pycache__" not in parts:
            files[str(Path(*parts))] = (blob, 0o755 if mode == "100755" else 0o644)
    if guide is not None:
        files['docs/troubleshooting.md'] = guide
    return files


def _blobs(root: Path, blobs: list[str]) -> list[bytes]:
    done = _git(root, "cat-file", "--batch", stdin=b"".join(b + b"\n" for b in map(str.encode, blobs)), text=False)
    out, at, data = done.stdout, 0, []
    for _ in blobs:
        header_end = out.index(b"\n", at)
        size = int(out[at:header_end].split()[2])
        data.append(out[header_end + 1:header_end + 1 + size])
        at = header_end + 2 + size
    return data


def worker_package(board, policy: dict, *, task_id: int | None = None) -> Path | None:
    """The package a dispatched worker runs when this project is Harmony itself: `harmony/` (tests aside) exactly as
    committed at carry_base, frozen like every other runtime copy (te.freeze_files). So accepted work is what the next
    worker runs, whichever older version the Companion was last activated with, and nothing unaccepted is. None for
    any other project, whose workers keep the Companion's package (te.runtime_package)."""
    root = Path(board.project_root)
    files = _package_files(root, carry_base(board, policy, restoring=task_id)["sha"])
    if "task_execution_runner.py" not in files:
        return None
    paths = sorted(files)
    data = _blobs(root, [files[p][0] for p in paths])
    return te.freeze_files(Path(board.workflow).resolve() / "runtime",
                           [(Path(p), d, files[p][1]) for p, d in zip(paths, data)])


def runtime_problem(board, policy: dict, package: Path, *, task_id: int | None = None) -> str | None:
    """Why the package this worker runs is not the accepted one, or None: every package file as committed at
    carry_base (the approved base with all accepted work) must be in `package` with those bytes, and a file accepted
    work deleted must be absent. So neither a copy lacking carried work nor one older than the base itself passes,
    whether or not anything is carried. A worker started from such a copy, by whatever dispatcher, then stops with
    the next action instead of running it. Reads only; other projects carry no package files, so nothing is
    compared."""
    root = Path(board.project_root)
    try:
        carry = carry_base(board, policy, restoring=task_id)
        accepted = _package_files(root, carry["sha"])
        if "task_execution_runner.py" not in accepted:
            return None
        paths = sorted(accepted)
        data = dict(zip(paths, _blobs(root, [accepted[p][0] for p in paths])))
        lacking = [p for p in paths
                   if not (Path(package) / p).is_file() or (Path(package) / p).read_bytes() != data[p]]
        lacking += [p for p in sorted(set(_package_files(root, carry["base_sha"])) - set(accepted))
                    if (Path(package) / p).exists()]  # accepted work deleted it
    except (store.StoreError, OSError) as exc:
        return getattr(exc, "message", None) or str(exc)
    if not lacking:
        return None
    tasks = ", ".join(f"#{w['task_id']}" for w in carry["carried"])
    whose = f"accepted work of Tasks {tasks}" if tasks else f"the approved base {policy['base']}"
    return (f"this worker runs {package}, which lacks {whose} (harmony/"
            + ", harmony/".join(lacking[:MAX_SHOWN_PATHS]) + "), so it would run an older Harmony; nothing was "
            "started. Next action: Start it again from the Companion, which runs the accepted version")


TASK_REF_RE = re.compile(r"(?<![\w&])#(\d{1,6})\b")
UNACCOUNTED = ("unbranched", "unrecorded", "unplaced")


def _predecessor_text(ticket: dict | None) -> list[str]:
    ticket = ticket if isinstance(ticket, dict) else {}
    scope = store._dict(ticket.get("scope"))
    texts = [ticket.get("details"), scope.get("summary"), *(scope.get("in_scope") or []),
             *(ticket.get("in_scope") or []), *(ticket.get("acceptance_criteria") or [])]
    return [task_evidence._own_text(text) for text in texts if isinstance(text, str)]


def named_predecessors(ticket: dict | None, task_id: int) -> list[int]:
    """Tasks named in the definition, excluding references handed off to another task and out-of-scope text."""
    found = {int(n) for text in _predecessor_text(ticket) for n in TASK_REF_RE.findall(text)}
    return sorted((found | set(te.declared_dependencies(ticket or {}))) - {task_id})


def prelaunch(board, config: dict, task_id: int, package: Path, plan: dict | None, workflow_id: str, *,
              validated: bool = True, ticket: dict | None = None) -> dict:
    """What a worker is about to run its first model phase on, attested once per workflow and durable in the ledger:
    the branch and its recorded execution base, each task's completed work and how it is accounted for
    (completed_work), the package it runs (runtime_problem), the validation plan and the context experiment.

    `problems` lists each reason the phase must not start:
    - accepted work of any task missing from the recorded base, from HEAD or from the package the worker runs;
    - an explicit depends_on relation without a completed workflow or without any execution ledger here, or a predecessor
      whose completed work is not accepted and carried in the base, HEAD and package;
    - a project validation profile with no plan (whether or not Harmony itself collects this workflow's evidence),
      a plan with no check or with gaps, an unattended workflow of Harmony itself with no validation profile, or a
      workflow of Harmony itself whose coordinator does not collect validation at all (a derived plan nobody runs);
    - the context experiment enabled by default (an explicit opt-in is still supported).
    Each referenced predecessor is listed in `required` with a boolean required flag and its state: a task with no execution ledger
    here is "unknown", never mistaken for one that completed and changed nothing.
    `unaccounted` names completed tasks whose work the ledger cannot place and no reconciliation records: shown,
    never silently counted as carried. Reads only, and never raises for what it inspects: each failure is a problem,
    so the attestation is always recorded."""
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    from harmony import context_budget  # noqa: PLC0415 - context_budget imports task_execution lazily
    root, problems = Path(board.project_root), []
    try:
        rec = record(board, task_id) or {}
    except store.StoreError as exc:
        rec = {}
        problems.append(exc.message)
    head = _rev(root, "HEAD")
    base = rec.get("base_sha")
    try:
        audit = completed_work(board, exclude=task_id)
    except store.StoreError as exc:
        audit = []
        problems.append(exc.message)
    try:
        works = accepted_work(board, exclude=task_id, audit=audit, restoring=task_id)
    except store.StoreError as exc:
        works = []
        problems.append(exc.message)
    approved = tuple(sorted({work["sha"] for work in _accepted_history(board, for_supersession=True)}))

    def holds(commit: str | None, sha: str) -> bool:
        return bool(commit and _is_ancestor(root, sha, commit) and not _reverted_paths(root, sha, commit, approved))

    accepted = [{**work, "in_head": holds(head, work["sha"]),
                 "in_base": holds(base, work["sha"])} for work in works]
    problems += [f"Task #{w['task_id']}'s accepted work {w['sha'][:12]} is not in the recorded execution base "
                 f"{str(base)[:12]}" for w in accepted if not w["in_base"]]
    problems += [f"Task #{w['task_id']}'s accepted work {w['sha'][:12]} is not in this checkout's HEAD"
                 for w in accepted if not w["in_head"]]
    try:
        runtime = runtime_problem(board, config["branches"], Path(package), task_id=task_id)
    except (store.StoreError, OSError) as exc:
        runtime = f"the package this worker runs could not be compared with the accepted one ({exc})"
    if runtime:
        problems.append(runtime)
    states = {w["task_id"]: w for w in audit}
    carried = {w["task_id"]: w for w in accepted}
    dependencies = set(te.declared_dependencies(ticket or {})) - {task_id}
    required = []
    for number in named_predecessors(ticket, task_id):
        work, held = states.get(number), carried.get(number)
        recorded = te.Ledger(board.workflow, number).path.is_file()
        entry = {"task_id": number, "state": (work or {}).get("state") or ("not_completed" if recorded else "unknown"),
                 "sha": (held or {}).get("sha"), "in_base": bool(held and held["in_base"]),
                 "in_head": bool(held and held["in_head"]), "in_runtime": bool(held) and runtime is None}
        entry["required"] = number in dependencies
        if number not in dependencies:
            entry["why"] = "historical reference only; no explicit depends_on relation"
            required.append(entry)
            continue
        restored = bool(work) and work["state"] == "restored"
        if restored and work["into_task"] == task_id:
            # This task restores it in its own change, which its review and acceptance then carry.
            entry.update(why="restored by this task's own change", in_base=True, in_head=True, in_runtime=True)
        elif restored:
            # accepted_work (above) refuses a restoration its holder's accepted commit does not hold.
            holder = carried.get(work["into_task"]) or {}
            entry.update(why=f"restored by Task #{work['into_task']}", sha=holder.get("sha"),
                         in_base=bool(holder.get("in_base")), in_head=bool(holder.get("in_head")),
                         in_runtime=bool(holder) and runtime is None)
        if work is None:
            entry["why"] = ("no workflow of it has completed, so it has no accepted work to carry yet" if recorded
                            else "no execution ledger of it exists here, so nothing establishes its work")
            if number in dependencies:
                problems.append(f"Task #{number} is a declared dependency but has no accepted workflow to carry"
                                + ("" if recorded else " (no execution ledger of it exists here)"))
        elif work["state"] == "no_code":
            entry.update(why=work["why"], in_base=True, in_head=True, in_runtime=True)
        elif not held and not restored:
            problems.append(f"Task #{number}, which this task builds on, has completed work that is not carried "
                            f"({work['state']}: {work['why']})")
        if (held or restored) and not (entry["in_base"] and entry["in_head"] and entry["in_runtime"]):
            problems.append(f"Task #{number}'s accepted work, which this task builds on, is not in "
                            + ", ".join(where for where, ok in (("the recorded execution base", entry["in_base"]),
                                                                ("HEAD", entry["in_head"]),
                                                                ("the worker's runtime", entry["in_runtime"]))
                                        if not ok))
        required.append(entry)
    validation = te.active_validation(config) or {}
    suites = validation.get("test_suites") or []
    harmony_itself = (root / "harmony" / "task_execution_runner.py").is_file()
    known = isinstance(plan, dict)
    plan = plan if known else {}
    if suites and not known:
        problems.append("the project's validation profile is configured, but no validation plan was derived for this "
                        "workflow, so its changes would be checked by nothing")
    elif suites and not plan.get("checks"):
        problems.append("the validation plan selects no check, so this workflow's changes would be checked by nothing")
    elif not suites and harmony_itself and validated:
        problems.append("Harmony's own validation profile (execution.validation.test_suites) is not configured, so "
                        "this unattended workflow's changes would be checked by nothing")
    if harmony_itself and not validated:
        # A derived plan nobody runs is no validation: Harmony's own workflows collect their evidence themselves.
        problems.append("this workflow of Harmony itself does not collect validation (its approval carries no "
                        "unattended limits), so its change" + (" and the work it declares it builds on" if dependencies
                                                               else "") + " would be verified by nothing before review")
    if plan.get("gaps"):
        problems.append("the validation plan has gaps: " + "; ".join(plan["gaps"]))
    configured = (config.get("context") or {}).get("budgeted", False)
    enabled = context_budget.enabled(config)
    default = context_budget.enabled({})
    if default:
        problems.append("the context experiment is enabled by default; it requires an explicit opt-in")
    return {"workflow_id": workflow_id, "branch": rec.get("name"), "head_sha": head, "base_sha": base,
            "carried": rec.get("carried") or [], "accepted": accepted, "completed_work": audit,
            "required": required,
            "unaccounted": [{"task_id": w["task_id"], "state": w["state"], "why": w["why"]} for w in audit
                            if w["state"] in UNACCOUNTED],
            "package": str(package), "runtime_problem": runtime,
            "validation": {"checks": [c["id"] for c in plan.get("checks") or []],
                           "live_checks": [c.get("id") for c in plan.get("live_checks") or [] if isinstance(c, dict)],
                           "scope": plan.get("scope"), "narrowed": bool(plan.get("narrowed")),
                           "gaps": list(plan.get("gaps") or []), "plan": known, "collected_by_harmony": validated},
            "context_budget": {"enabled": enabled, "configured": configured, "default_off": not default},
            "problems": problems}


def stale_workers(board, policy: dict) -> list[dict]:
    """[{"task_id", "workflow_id", "problem"}] for each live worker (its task's worker lock is held) that does not run
    the accepted package: one an earlier Harmony started (no te.worker_runtime_path record) or one whose recorded
    package fails runtime_problem. Such a worker's supervisor would dispatch the next task from its own older copy,
    bypassing worker_package, so the execution queue holds until it ends (task_queue). Reads only; [] for other
    projects."""
    root = Path(board.project_root)
    unverifiable = None
    try:
        if "task_execution_runner.py" not in _package_files(root, carry_base(board, policy)["sha"]):
            return []
    except store.StoreError as exc:
        if not (root / "harmony" / "task_execution_runner.py").is_file():
            return []
        unverifiable = exc.message  # no live worker can then be shown to run accepted work
    found = []
    for path in sorted(Path(board.workflow, "executions").glob("*.json"), key=lambda p: (len(p.stem), p.stem)):
        if not path.stem.isdigit() or not same_repository(board, int(path.stem)) or te._worker_gone(board.workflow, int(path.stem)):
            continue
        task_id = int(path.stem)
        try:
            ledger = te.Ledger(board.workflow, task_id).load()
        except store.StoreError as exc:
            found.append({"task_id": task_id, "workflow_id": None, "problem": exc.message})
            continue
        active = ledger.get("active") if isinstance(ledger.get("active"), dict) else None
        rows = [h for h in ledger.get("history") or [] if isinstance(h, dict)]
        workflow_id = (active or (rows[-1] if rows else {})).get("workflow_id")
        marker = te.worker_runtime_path(board.workflow, task_id, workflow_id) if workflow_id else None
        if unverifiable:
            problem = unverifiable
        elif marker is None or not marker.is_file():
            problem = "an earlier Harmony started it, so it runs that older copy"
        else:
            problem = runtime_problem(board, policy, Path(marker.read_text(encoding="utf-8").strip()), task_id=task_id)
        if problem:
            found.append({"task_id": task_id, "workflow_id": workflow_id, "problem": problem})
    return found


def _refreshable(board, policy: dict, task_id: int, rec: dict, snap: dict, tip: str | None) -> dict | None:
    """carry_base for an existing branch that holds no work of its own yet, or None: still at its recorded base, with
    no checkpoint and no change of its phases. Such a branch made before later work was accepted is simply moved to
    the base with that work, since nothing on it can be lost; one that is checked out moves only when the checkout is
    clean and the move is a fast-forward. Any other branch is held (_carry_problem). Reads only."""
    changes = rec.get("changes") if isinstance(rec.get("changes"), dict) else {}
    if tip is None or tip != rec.get("base_sha") or rec.get("checkpoints") or changes.get("owned") \
            or changes.get("mixed"):
        return None
    carry = carry_base(board, policy, exclude=task_id)
    if carry["sha"] == tip:
        return None
    if snap["head"] == rec["name"] and (_dirty_paths(snap) or not _is_ancestor(Path(board.project_root), tip,
                                                                                  carry["sha"])):
        return None
    return carry


def _carry_problem(board, task_id: int, rec: dict) -> str | None:
    """Why the task's existing branch lacks other tasks' accepted work (accepted_work), or None. A branch made before
    that work was accepted is never entered silently without it, and nothing is merged into it for the human.
    Reads only."""
    root = Path(board.project_root)
    commit = _rev(root, f"refs/heads/{rec['name']}") or rec["base_sha"]
    lacking = []
    for work in accepted_work(board, exclude=task_id):
        sha = _rev(root, work["sha"])
        if sha is None:
            raise BranchError(f"Task #{work['task_id']}'s accepted checkpoint {work['sha'][:12]} is not in this "
                              f"repository, so whether Task #{task_id}'s branch holds it is unknown; nothing was "
                              "started. Next action: restore that commit here, then retry")
        if not _is_ancestor(root, sha, commit):
            lacking.append((work["task_id"], sha))
    if not lacking:
        return None
    tasks = ", ".join(f"#{t}" for t, _ in lacking)
    return (f"Task #{task_id}'s branch {rec['name']} was made before accepted work of Tasks {tasks}, which it lacks, "
            "so its next phase would run and validate without that work; nothing was switched or started. Next "
            f"action: while no worker runs, `git switch {rec['name']}` and `git merge "
            + " ".join(sha[:12] for _, sha in lacking) + "` yourself (resolving any conflict), then retry")


# --------------------------------------------------------------------------
# kickoff and every provider start
# --------------------------------------------------------------------------


def ensure(board, config: dict, task_id: int, *, live, actor: str, now: str, workflow_id: str | None = None) -> str | None:
    """Put the checkout on this task's branch, creating it once. Returns why it could not, or None."""
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    policy = config.get("branches")
    if not policy:
        return None
    try:
        with _checkout_lock(board):
            _ensure_locked(board, policy, task_id, live, actor, now, workflow_id)
    except store.StoreError as exc:
        return exc.message
    except OSError as exc:
        return f"the checkout could not be prepared ({exc}). Next action: fix the reported file problem, then retry"
    return None


def _ensure_locked(board, policy: dict, task_id: int, live, actor: str, now: str, workflow_id: str | None) -> None:
    root = Path(board.project_root)
    snap = snapshot(root)
    problem = _operation_problem(snap)
    if problem:
        raise BranchError(problem)
    rec = record(board, task_id)
    previous, generation = [], 1
    if rec and rec["state"] == "ready" and _merged(root, policy, rec):
        previous = (rec.get("previous") or []) + [{key: rec.get(key) for key in (
            "name", "base_ref", "base_sha", "workflows", "checkpoints", "pushed", "recorded_at", "changes")}]
        generation = int(rec.get("generation") or 1) + 1
        rec = None
    if rec is None:
        problem = _switch_problem(board, snap, task_id, live)
        if problem:
            raise BranchError(problem)
        carry = carry_base(board, policy, exclude=task_id)  # the base with accepted work, or why not
        base_sha = carry["sha"]
        name = _branch_name(policy, task_id, board.read_ticket(task_id).get("title"), generation)
        retired = {old["name"] for old in previous}
        pattern = f"refs/heads/{policy['prefix']}{task_id}"
        others = [ref for ref in _git(root, "for-each-ref", "--format=%(refname:short)", pattern, pattern + "-*")
                  .stdout.split() if ref not in retired]
        if others:
            raise BranchError(f"Task #{task_id} records no branch, but {', '.join(others)} already exists; it is not "
                              "adopted or overwritten. Next action: rename or delete it yourself, then retry")
        rec = {"kind": KIND, "task_id": task_id, "name": name, "base_ref": policy["base"], "base_sha": base_sha,
               "state": "creating", "generation": generation, "recorded_at": now, "recorded_by": actor,
               "workflows": [], "checkpoints": [], "intent": None, "previous": previous,
               "carried": carry["carried"]}
        _store_record(board, task_id, rec)  # durable first: a retry finishes this branch, never a second one
    name = rec["name"]
    if _protected(policy, name):
        raise BranchError(f"Task #{task_id}'s recorded branch {name} is protected; no task works on it. Next action: "
                          "inspect the execution ledger")
    tip = _rev(root, f"refs/heads/{name}")
    if rec["state"] == "creating":
        if tip is not None and tip != rec["base_sha"]:
            raise BranchError(f"{name} exists at {tip[:12]}, not at the recorded base {rec['base_sha'][:12]}; it is "
                              "not adopted. Next action: rename or delete it yourself, then retry")
    elif tip is None:
        last = (rec.get("checkpoints") or [{}])[-1].get("sha") or rec["base_sha"]
        raise BranchError(f"Task #{task_id}'s recorded branch {name} is gone and is not recreated silently. Next "
                          f"action: restore it with `git branch {name} {last[:12]}`, then retry")
    lacking = _carry_problem(board, task_id, rec)  # an existing branch keeps accepted work too
    if not lacking and tip is not None and tip != rec["base_sha"]:
        # An operator may have already advanced the ref to the exact accepted base.
        # Recognize that move without including any task edits in the baseline.
        carry = carry_base(board, policy, exclude=task_id)
        if tip == carry["sha"] and _is_ancestor(root, rec["base_sha"], tip):
            rec = {**rec, "base_sha": tip, "carried": carry["carried"],
                   "rebased": (rec.get("rebased") or []) + [
                       {"from": rec["base_sha"], "to": tip, "at": now, "by": actor}]}
            _store_record(board, task_id, rec)
    if lacking:
        refresh = _refreshable(board, policy, task_id, rec, snap, tip)
        if refresh is None:
            raise BranchError(lacking)
        new = refresh["sha"]
        if snap["head"] == name:
            _git(root, "merge", "--quiet", "--ff-only", new)
        else:
            _git(root, "update-ref", f"refs/heads/{name}", new, tip)
        rec = {**rec, "base_sha": new, "carried": refresh["carried"],
               "rebased": (rec.get("rebased") or []) + [{"from": tip, "to": new, "at": now, "by": actor}]}
        _store_record(board, task_id, rec)
        tip = new
    if snap["head"] != name:
        problem = _switch_problem(board, snap, task_id, live)
        if problem:
            raise BranchError(problem)
        if tip is None:
            _git(root, "branch", "--no-track", name, rec["base_sha"])
        _git(root, "switch", "--quiet", name)
    elif tip is None:
        raise BranchError(f"the checkout is on {name}, which has no commits yet; it is not adopted. Next action: "
                          "switch to another branch, then retry")
    workflows = rec.get("workflows") or []
    if rec["state"] != "ready" or (workflow_id and workflow_id not in workflows):
        rec = {**rec, "state": "ready", "workflows": workflows + ([workflow_id] if workflow_id
                                                                  and workflow_id not in workflows else [])}
        _store_record(board, task_id, rec)


def start_problem(board, config: dict, task_id: object, live) -> str | None:
    """Before a human Start claims anything: why its branch could not be entered now, or None. Reads only."""
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    policy = config.get("branches")
    if not policy:
        return None
    try:
        task_id = store.parse_task_id(task_id)
        root = Path(board.project_root)
        snap = snapshot(root)
        rec = record(board, task_id)
        if rec and _merged(root, policy, rec):
            rec = None  # retired at entry: the next generation starts from carry_base
        if rec:
            lacking = _carry_problem(board, task_id, rec)  # an existing branch lacking accepted work holds the Start
            if lacking and _refreshable(board, policy, task_id, rec, snap,
                                        _rev(root, f"refs/heads/{rec['name']}")) is None:
                return lacking  # one with no work of its own yet is moved to it when entered (_ensure_locked)
        if rec and snap["head"] == rec["name"]:
            return _operation_problem(snap)
        if rec is None:
            carry_base(board, policy, exclude=task_id)  # accepted work that is gone or conflicts holds the Start
        return _switch_problem(board, snap, task_id, live)
    except store.StoreError as exc:
        return exc.message


# --------------------------------------------------------------------------
# checkpoints
# --------------------------------------------------------------------------


def _clean_paths(paths: object) -> list[str]:
    if not (isinstance(paths, list) and paths and all(isinstance(p, str) and p.strip() for p in paths)):
        raise BranchError("a checkpoint names the repository paths it covers (--path)", code=400)
    for path in paths:
        if os.path.isabs(path) or ".." in Path(path).parts:
            raise BranchError(f"checkpoint path {path!r} must be relative to the repository root", code=400)
    return sorted(set(paths))


def _path_entry(root: Path, path: str) -> str:
    """One path's working-tree content and mode."""
    full = root / path
    try:
        info = os.lstat(full)
    except FileNotFoundError:
        return "deleted"
    if stat.S_ISLNK(info.st_mode):
        return "link:" + os.readlink(full)
    if stat.S_ISREG(info.st_mode):
        return f"file:{bool(info.st_mode & 0o100)}:{hashlib.sha256(full.read_bytes()).hexdigest()}"
    raise BranchError(f"checkpoint path {path!r} is not a file; name files only", code=400)


def _content_sha(root: Path, branch: str, head_sha: str | None, paths: list[str]) -> str:
    """Exactly what is authorized: branch, parent commit and each path's working-tree content and mode."""
    digest = hashlib.sha256(json.dumps([branch, head_sha]).encode())
    for path in paths:
        digest.update(json.dumps([path, _path_entry(root, path)]).encode())
    return digest.hexdigest()


def _expected_tree(root: Path, head_sha: str, paths: list[str]) -> str:
    """The tree of exactly this checkpoint: the parent's, plus each path as it is now, in a scratch index."""
    with tempfile.TemporaryDirectory(prefix="harmony-checkpoint-") as scratch:
        index = str(Path(scratch) / "index")
        _git(root, "read-tree", head_sha, index=index)
        _git(root, "update-index", "--add", "--remove", "-z", "--stdin", stdin="\0".join(paths) + "\0", index=index)
        return _git(root, "write-tree", index=index).stdout.strip()


def _review_state(board, task_id: int) -> str:
    graph, _ = te._load_graph(board, task_id)
    reviews = [n for n in (graph or {}).get("nodes", []) if n.get("type") == "review" and n.get("state") == "completed"]
    if not reviews:
        return "pending"
    return "passed" if reviews[-1].get("outcome") == "pass" else "failed"


def _own_branch(board, policy: dict, task_id: int, snap: dict) -> dict:
    rec = record(board, task_id)
    if not rec or rec["state"] != "ready":
        raise BranchError(f"Task #{task_id} has no task branch yet; nothing was committed. Next action: press Start "
                          "so its branch is created before work begins")
    if snap["head"] != rec["name"]:
        raise BranchError(f"the checkout is on {_on_branch_text(snap)}, not Task #{task_id}'s branch {rec['name']}; "
                          f"nothing was committed. Next action: switch to {rec['name']}, then retry")
    if _protected(policy, rec["name"]):
        raise BranchError(f"{rec['name']} is protected; nothing was committed")
    problem = _operation_problem(snap)
    if problem:
        raise BranchError(problem)
    return rec


def adopt_direct_branch(board, config: dict, task_id: object, *, actor: str, now: str, live=()) -> dict:
    """Explicitly associate an existing feature branch with direct work; grants no commit permission."""
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects
    board, config = task_projects.context(board, config, task_id)
    policy = config.get("branches")
    if not policy:
        raise BranchError("task branches are not enabled for this project")
    with _checkout_lock(board):
        board.read_ticket(task_id)
        snap = snapshot(Path(board.project_root))
        problem = _operation_problem(snap) or _writers(board, live, None)
        if problem:
            raise BranchError(problem)
        if not snap["head"] or _protected(policy, snap["head"]):
            raise BranchError("direct work requires an existing unprotected feature branch")
        rec = record(board, task_id)
        owner = _owner(board, snap["head"])
        if owner is not None and owner != task_id:
            raise BranchError(f"this branch already belongs to Task #{owner}")
        if rec:
            if rec.get("name") != snap["head"] or rec.get("mode") != "direct":
                raise BranchError("the task already has a different branch or managed ownership record")
            return rec
        rec = {"kind": KIND, "task_id": task_id, "name": snap["head"],
               "base_ref": policy["base"], "base_sha": snap["head_sha"], "state": "ready",
               "mode": "direct", "generation": 1, "recorded_at": now, "recorded_by": actor,
               "workflows": [], "checkpoints": [], "intent": None, "previous": [], "carried": []}
        _store_record(board, task_id, rec)
        return rec


def request_checkpoint(board, config: dict, task_id: object, *, paths: object, message: object, actor: str, now: str,
                       live=(), wip: bool = False) -> dict:
    """Bind one checkpoint to its exact paths and content, and ask for (or, for WIP, record) its authorization.

    A reviewed checkpoint files the existing `commit` approval request, whose prerequisites are the project's review
    gates; a human decides it. `wip` is itself the explicit authorization of an unfinished, truthfully labelled
    commit, so the caller must pass it on a human's instruction. Nothing is committed here.
    """
    policy = config.get("branches")
    if not policy:
        raise BranchError("task branches are not enabled for this project (execution.branches in harmony.json)")
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    paths = _clean_paths(paths)
    if not (isinstance(message, str) and message.strip() and "\n" not in message and len(message) <= 200):
        raise BranchError("a checkpoint needs a one-line message of at most 200 characters", code=400)
    with _checkout_lock(board):
        rec, intent, result = _bind_checkpoint(board, policy, task_id, paths, message.strip(), actor, now, live, wip)
    return {"task_id": task_id, "branch": rec["name"], "intent": intent,
            "offer": result["offer"] if result else None,
            "message": (f"WIP checkpoint of {len(paths)} path(s) authorized by {actor}; apply commits it, labelled WIP"
                        if wip else f"Commit approval requested for {len(paths)} path(s); nothing was committed. "
                                    "Approve it in Inspect, then Run next or `nlh task branch apply` commits exactly "
                                    "this content")}


def _bind_checkpoint(board, policy: dict, task_id: int, paths: list[str], message: str, actor: str, now: str, live,
                     wip: bool, standing: dict | None = None, covers: dict | None = None) -> tuple[dict, dict, dict | None]:
    """Under the checkout lock: the record, the bound intent and its approval request (the same one if asked again).
    `standing` names the authorization this intent is made under; its request still needs a recorded decision.
    `covers` records which of `paths` are mixed, restored or human-named ones the last review saw (_standing_plan)."""
    root = Path(board.project_root)
    snap = snapshot(root)
    rec = _own_branch(board, policy, task_id, snap)
    writers = _writers(board, live, None)
    if writers:
        raise BranchError(f"{writers}; a checkpoint cannot be bound while a writer may still change it. Next "
                          "action: wait for it to finish or stop, then retry")
    outside = [p for p in paths if p not in _dirty_paths(snap)]
    if outside:
        raise BranchError("these paths have no uncommitted changes: " + ", ".join(outside), code=400)
    content = _content_sha(root, rec["name"], snap["head_sha"], paths)
    intent = {"kind": "wip" if wip else "reviewed", "paths": paths, "message": message,
              "content_sha": content, "tree_sha": _expected_tree(root, snap["head_sha"], paths),
              "head_sha": snap["head_sha"], "at": now, "by": standing["by"] if standing else actor, "request_id": None}
    if standing:
        intent["standing"] = standing
    if covers and any(covers.values()):
        intent["covers"] = {kind: table for kind, table in covers.items() if table}
    result = None
    if not wip:
        summary = f"Checkpoint on {rec['name']}: {message}. Paths: {', '.join(paths)}"
        if len(summary) > MAX_SUMMARY:
            summary = summary[:MAX_SUMMARY] + "... (the full list is in the execution ledger)"
        result = board.request_approval(task_id, action="commit", summary=summary,
                                        content_ref=f"checkpoint {content}", actor=actor, now=now,
                                        via="task-branch")
        intent["request_id"] = result["request"]["id"]
    rec = {**rec, "intent": intent, "finalization_error": None}
    _store_record(board, task_id, rec)
    return rec, intent, result


def _authorization_problem(board, task_id: int, ticket: dict, intent: dict) -> str | None:
    """Why this intent does not hold explicit commit authorization now. Execution approval never counts."""
    if intent["kind"] == "wip":
        return None
    action = f"Next action: approve {intent.get('request_id')} in Inspect (`nlh approval show {task_id}`), then retry"
    approval = store._dict(ticket.get("approvals")).get("commit")
    request = store._approved_request(ticket, intent.get("request_id"))
    if request is None or not isinstance(approval, dict) or approval.get("request_id") != intent.get("request_id"):
        return f"commit request {intent.get('request_id')} is not approved, so nothing was committed. {action}"
    bound = store.approval_bound_problem(ticket, "commit", approval, request,
                                         store.work_cycle(board.graph_raw(task_id)))
    if bound:
        return f"{bound}. Next action: run `nlh task branch checkpoint` again for a new request"
    if store._dict(request.get("execution")).get("outcome") == "succeeded":
        return (f"commit request {request['id']} already made its one commit. Next action: run `nlh task branch "
                "checkpoint` again for a new request")
    graph, why = board.graph(task_id)
    gates = store.approval_problems("commit", "commit", ticket, graph, why)
    if gates:
        return "the commit gates no longer hold: " + "; ".join(gates)
    return None


def _ready_problem(board, task_id: int, rec: dict, snap: dict) -> str | None:
    """Why the recorded intent cannot be committed as it stands, or None."""
    intent = rec.get("intent")
    problem = _authorization_problem(board, task_id, board.read_ticket(task_id), intent)
    if problem:
        return problem
    root = Path(board.project_root)
    if (snap["head_sha"] != intent["head_sha"]
            or _content_sha(root, rec["name"], snap["head_sha"], intent["paths"]) != intent["content_sha"]
            or _expected_tree(root, snap["head_sha"], intent["paths"]) != intent.get("tree_sha")):
        return ("the checkpoint's paths or parent commit changed after it was authorized, so nothing was committed. "
                "Next action: run `nlh task branch checkpoint` again for the current content")
    return None


def _trailers(task_id: int, intent: dict, review: str) -> str:
    lines = [f"Harmony-Task: {task_id}", f"Harmony-Review: {review}", f"Harmony-Checkpoint: {intent['content_sha']}"]
    if intent.get("request_id"):
        lines.append(f"Harmony-Commit-Request: {intent['request_id']}")
    if intent.get("standing"):
        lines.append(f"Harmony-Authorization: {intent['standing']['id']}")
    return "\n".join(lines)


def _subject(intent: dict) -> str:
    return ("WIP: " if intent["kind"] == "wip" else "") + intent["message"]


def _commit_problem(root: Path, intent: dict, sha: str) -> str | None:
    """How this commit differs from the one authorized (a hook can change all of it), or None."""
    parents, tree, body = _git(root, "log", "-1", "--format=%P%x00%T%x00%B", sha).stdout.split("\0", 2)
    if parents.strip() != intent["head_sha"]:
        return "it is not the one commit on the authorized parent"
    if not intent.get("tree_sha"):
        return "it was authorized before checkpoints were bound to an exact tree"
    if tree != intent["tree_sha"]:
        changed = _git(root, "diff", "--name-only", "--no-renames", intent["tree_sha"], tree).stdout.split("\n")[:-1]
        return "its content differs from what was authorized in: " + ", ".join(changed[:MAX_SHOWN_PATHS])
    if body.split("\n", 1)[0] != _subject(intent) or f"Harmony-Checkpoint: {intent['content_sha']}" not in body:
        return "its subject or checkpoint trailer differs from what was authorized"
    return None


def _scoped_commit(root: Path, task_id: int, intent: dict, review: str, snap: dict) -> str:
    """Commit exactly the intent's paths; every other staged, unstaged or untracked change stays as it was.

    The project's hooks run, but cannot change what the authorization covers: a refused commit restores the index,
    and a commit that is not the authorized one is also taken off the branch before anything records it.
    """
    index = root / _git(root, "rev-parse", "--git-path", "index").stdout.strip()
    saved = index.read_bytes() if index.exists() else None

    def restore_index() -> None:
        if saved is None:
            index.unlink(missing_ok=True)
            return
        scratch = index.with_name(index.name + ".harmony")
        scratch.write_bytes(saved)
        os.replace(scratch, index)

    fresh = [p for p in intent["paths"] if p in snap["untracked"]]
    if fresh:
        _git(root, "--literal-pathspecs", "add", "--intent-to-add", "--", *fresh)
    done = _git(root, "--literal-pathspecs", "commit", "--quiet", "--only", "-F", "-", "--", *intent["paths"],
                check=False, stdin=f"{_subject(intent)}\n\n{_trailers(task_id, intent, review)}\n")
    if done.returncode != 0:
        restore_index()  # a hook or identity refusal: new files are untracked again, the rest as it was
        raise BranchError("the checkpoint commit was refused; nothing was committed: "
                          + (done.stderr or done.stdout).strip()[:500])
    branch, sha = snap["head"], _rev(root, "HEAD")
    problem = _commit_problem(root, intent, sha)
    if problem is None:
        return sha
    if _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip() != branch:
        raise BranchError(f"a commit hook left the checkout off {branch} and made commit {sha[:12]}: {problem}. It was "
                          f"not recorded as a checkpoint. Next action: restore {branch} to {intent['head_sha'][:12]} "
                          "yourself and fix the hook, then run `nlh task branch checkpoint` again")
    _git(root, "update-ref", "-m", "harmony: undo unauthorized checkpoint commit", f"refs/heads/{branch}",
         intent["head_sha"], sha)
    restore_index()
    raise BranchError(f"a commit hook changed the checkpoint: {problem}. Commit {sha[:12]} was undone, so nothing was "
                      "committed, and the working tree keeps any edits the hook made. Next action: review those edits "
                      "and the hook, then run `nlh task branch checkpoint` again for the content you intend")


def _already_committed(root: Path, intent: dict, head_sha: str | None) -> bool:
    """The commit an interrupted checkpoint made before its record: its trailer and tree, on the authorized parent."""
    if head_sha is None or head_sha == intent["head_sha"]:
        return False
    return _commit_problem(root, intent, head_sha) is None


def perform_checkpoint(board, config: dict, task_id: object, *, actor: str, now: str, live=()) -> dict:
    """Make the one authorized commit, verify it and record it. Refuses, committing nothing, if anything changed."""
    policy = config.get("branches")
    if not policy:
        raise BranchError("task branches are not enabled for this project (execution.branches in harmony.json)")
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    with _checkout_lock(board):
        rec, checkpoint = _perform_locked(board, policy, task_id, actor, now, live)
    return {"task_id": task_id, "branch": rec["name"], "checkpoint": checkpoint,
            "message": (f"Committed {checkpoint['sha'][:12]} on {rec['name']} ({checkpoint['label']}; review "
                        f"{checkpoint['review']})")}


def _perform_locked(board, policy: dict, task_id: int, actor: str, now: str, live) -> tuple[dict, dict]:
    """perform_checkpoint under the checkout lock: the record it read and the checkpoint it made."""
    root = Path(board.project_root)
    snap = snapshot(root)
    rec = _own_branch(board, policy, task_id, snap)
    intent = rec.get("intent")
    if not intent:
        raise BranchError(f"Task #{task_id} has no authorized checkpoint; nothing was committed. Next action: "
                          "run `nlh task branch checkpoint` for its intended paths")
    writers = _writers(board, live, None)
    if writers:
        raise BranchError(f"{writers}; nothing was committed. Next action: wait for it to finish or stop, then "
                          "retry")
    review = _review_state(board, task_id)
    if _already_committed(root, intent, snap["head_sha"]):
        sha = snap["head_sha"]
    else:
        if intent["kind"] == "reviewed":
            problems = checkpoint_problems(board, task_id)
            if problems:
                raise BranchError("Reviewed checkpoint awaits verification: " + "; ".join(problems))
        problem = _ready_problem(board, task_id, rec, snap)
        if problem:
            raise BranchError(problem)
        sha = _scoped_commit(root, task_id, intent, review, snap)
    if intent["kind"] == "reviewed":
        ticket = board.read_ticket(task_id)
        request = store._approved_request(ticket, intent["request_id"])
        if request is not None and store._dict(request.get("execution")).get("outcome") != "succeeded":
            evidence = os.path.relpath(te.Ledger(board.workflow, task_id).path, root)
            board.record_execution(task_id, request_id=intent["request_id"], action="commit",
                                   binding=request["binding_token"], outcome="succeeded", result_ref=sha,
                                   evidence=[evidence], note=f"scoped checkpoint on {rec['name']}", actor=actor,
                                   now=now, via="task-branch")
    checkpoint = {"sha": sha, "label": "reviewed" if intent["kind"] == "reviewed" else "wip", "review": review,
                  "paths": intent["paths"], "message": intent["message"], "request_id": intent.get("request_id"),
                  "authorized_by": intent["by"], "at": now, "by": actor}
    if intent.get("standing"):
        checkpoint["authorization"] = intent["standing"]["id"]
    if intent.get("covers"):
        checkpoint["covers"] = intent["covers"]  # the mixed, restored and named paths the review saw, and why each counts
    # The workflow whose result it records, so it is accepted once that workflow completes, whenever it is made.
    reviewed = (rec.get("changes") or {}).get("reviewed") if isinstance(rec.get("changes"), dict) else None
    governing = (reviewed or {}).get("workflow_id") or ((rec.get("workflows") or [None])[-1])
    if governing:
        checkpoint["workflow_id"] = governing
    # Restored work this checkpoint commits: the human's reconciliation now names the bytes actually reviewed and
    # committed. Done before the checkpoint is recorded, so an interrupted record finishes both on its retry.
    refreshed = _refresh_restorations(board, task_id, checkpoint, actor, now)
    if refreshed:
        checkpoint["refreshed_restorations"] = refreshed
    changes = {"changes": _without(rec["changes"], intent["paths"], sha)} if rec.get("changes") else {}
    _store_record(board, task_id, {**rec, "intent": None, "finalization_error": None, **changes,
                                   "checkpoints": (rec.get("checkpoints") or []) + [checkpoint]})
    return rec, checkpoint


# --------------------------------------------------------------------------
# which paths a task's phases changed, and what its review saw
# --------------------------------------------------------------------------


def _observed(root: Path, snap: dict) -> dict:
    """Each uncommitted path and its content; anything that is not a file gets a marker no checkpoint can bind."""
    found = {}
    for path in _dirty_paths(snap):
        try:
            found[path] = _path_entry(root, path)
        except BranchError:
            found[path] = "not-a-file"
    return found


def _without(changes: dict, paths: list[str], sha: str) -> dict:
    """The record once `paths` are committed as `sha`: they no longer have to match anything."""
    def rest(table: object) -> dict:
        return {p: v for p, v in (table if isinstance(table, dict) else {}).items() if p not in paths}
    reviewed = changes.get("reviewed")
    return {**changes, "owned": rest(changes.get("owned")), "mixed": rest(changes.get("mixed")),
            "reviewed": {**reviewed, "head_sha": sha, "owned": rest(reviewed.get("owned")),
                         **{key: rest(reviewed[key]) for key in ("mixed", "seen") if isinstance(reviewed.get(key), dict)}}
            if isinstance(reviewed, dict) else None}


def _close_phase(changes: dict, observed: dict) -> None:
    """Attribute what the open phase changed. A writer's change to a path that already held other work is mixed."""
    phase, changes["open"] = changes.get("open"), None
    if not isinstance(phase, dict) or phase.get("role") not in ("writer", "correction"):
        return
    before = phase.get("before") or {}
    for path in sorted({*before, *observed}):
        if before.get(path) == observed.get(path):
            continue
        if path not in observed:
            changes["owned"].pop(path, None)
            changes["mixed"].pop(path, None)
        elif path in before and path not in changes["owned"]:
            changes["mixed"][path] = "it held other uncommitted work before this task's writer changed it"
        else:
            changes["owned"][path] = observed[path]


def begin_phase(board, task_id: int, *, role: str, node: str, workflow_id: str) -> None:
    """Right before a provider starts. A phase left open by a lost worker is attributed first, so a resume keeps it."""
    root = Path(board.project_root)
    with _checkout_lock(board):
        rec = record(board, task_id)
        if not rec:
            return
        snap = snapshot(root)
        observed = _observed(root, snap)
        changes = copy.deepcopy(rec.get("changes")) or {"owned": {}, "mixed": {}, "open": None, "reviewed": None}
        _close_phase(changes, observed)
        for path, entry in list(changes["owned"].items()):
            if path not in observed:
                del changes["owned"][path]
            elif observed[path] != entry:
                changes["mixed"][path] = "it changed outside any recorded phase of this task"
        changes["mixed"] = {p: why for p, why in changes["mixed"].items() if p in observed}
        changes["open"] = {"role": role, "node": node, "workflow_id": workflow_id, "before": observed}
        if role == "reviewer":
            prior = changes.get("reviewed")
            if isinstance(prior, dict) and _reviewed_paths(prior) and prior.get("workflow_id") not in (None, workflow_id):
                # Another workflow's reviewed change is kept, never overwritten: if that workflow completed, it is
                # that task's work until a checkpoint or a later completed workflow holds it (_raw_state).
                changes["reviewed_earlier"] = [*(changes.get("reviewed_earlier") or []), prior][-MAX_REVIEWED_KEPT:]
            # What this review sees: the owned paths, the mixed ones with the content they hold now, and every
            # uncommitted path (`seen`), so a standing checkpoint can later cover exactly what it reviewed.
            changes["reviewed"] = {"node": node, "workflow_id": workflow_id, "head_sha": snap["head_sha"],
                                   "owned": dict(changes["owned"]),
                                   "mixed": {p: observed[p] for p in changes["mixed"] if p in observed},
                                   "seen": dict(observed)}
        _store_record(board, task_id, {**rec, "changes": changes})


def end_phase(board, task_id: int) -> None:
    """Right after a provider returns."""
    root = Path(board.project_root)
    with _checkout_lock(board):
        rec = record(board, task_id)
        if not rec or not rec.get("changes"):
            return
        changes = copy.deepcopy(rec["changes"])
        _close_phase(changes, _observed(root, snapshot(root)))
        _store_record(board, task_id, {**rec, "changes": changes})


# --------------------------------------------------------------------------
# queue transitions
# --------------------------------------------------------------------------


def _listed(paths: list[str]) -> str:
    return ", ".join(paths[:MAX_SHOWN_PATHS]) + (f" and {len(paths) - MAX_SHOWN_PATHS} more"
                                                 if len(paths) > MAX_SHOWN_PATHS else "")


def _passed_workflow(board, task_id: int) -> tuple[str | None, str | None]:
    """The task's resting workflow whose independent review passed, or why there is none. Reads only."""
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get("active")
    rows = [row for row in ledger.get("history") or [] if isinstance(row, dict)]
    if isinstance(active, dict):
        if active.get("state") != "awaiting_gate":
            label = te.LABELS.get(active.get("state"), active.get("state"))
            return None, f"its workflow {active.get('workflow_id')} is {label}"
        workflow_id = active.get("workflow_id")
    elif rows and rows[-1].get("outcome") == "completed":
        workflow_id = rows[-1].get("workflow_id")
    else:
        return None, (f"its last workflow {rows[-1].get('workflow_id')} ended {rows[-1].get('outcome')}, and unreviewed "
                      "or failed work is never checkpointed" if rows else "it has no finished workflow")
    review = _review_state(board, task_id)
    if review != "passed":
        return None, f"its last independent review is {review}, and unreviewed or failed work is never checkpointed"
    return workflow_id, None


def _last_review_node(board, task_id: int) -> str | None:
    graph, _ = te._load_graph(board, task_id)
    reviews = [n for n in (graph or {}).get("nodes", []) if n.get("type") == "review" and n.get("state") == "completed"]
    return reviews[-1]["id"] if reviews else None


def _unrecorded_paths(board, task_id: int, rec: dict, grant: dict) -> list[str]:
    """A workflow with no record of its phases (it ran before they were recorded): only paths someone named, under an
    authorization naming this task, with every required check passing on the checkout exactly as it is now."""
    intent = rec.get("intent")
    next_action = (f"Next action: name the reviewed paths with `nlh task branch checkpoint --task-id {task_id}` and "
                   f"record `nlh task branch authorize-checkpoints --task-id {task_id} --by NAME`, or approve the "
                   "commit in Inspect")
    if not intent or grant.get("scope") != "task":
        raise BranchError(f"nothing records which files this task's phases changed. {next_action}")
    ledger = te.Ledger(board.workflow, task_id).load()
    active = ledger.get("active")
    rows = [row for row in ledger.get("history") or [] if isinstance(row, dict)]
    plan = (active if isinstance(active, dict) else rows[-1] if rows else {}).get("evidence_plan")
    checks = task_evidence.planned_checks(plan)  # a check its change cannot affect needs no evidence
    current = task_evidence.current_records(plan, ledger.get("validation_evidence"),
                                            task_evidence.FINGERPRINT(Path(board.project_root)), project_root=board.project_root,
                                            settings=(active if isinstance(active, dict) else rows[-1] if rows else {}).get("settings"))
    if not checks or len(current) != len(checks):
        raise BranchError("the checkout is no longer exactly the one its required checks passed on, so the named "
                          f"paths cannot be shown to be the reviewed ones. {next_action}")
    return intent["paths"]


def _review_fingerprint(board, task_id: int, reviewed: dict) -> str | None:
    """The checkout fingerprint the recorded review's own attempt judged (task_execution records it at launch), from
    whichever workflow row holds that attempt; None when unrecorded."""
    ledger = te.Ledger(board.workflow, task_id).load()
    rows = [row for row in [*(ledger.get("history") or []), ledger.get("active")] if isinstance(row, dict)]
    for row in reversed(rows):
        if row.get("workflow_id") != reviewed.get("workflow_id"):
            continue
        for attempt in reversed(row.get("attempts") or []):
            if (isinstance(attempt, dict) and attempt.get("role") == "reviewer"
                    and attempt.get("node") == reviewed.get("node")):
                context = attempt.get("context") if isinstance(attempt.get("context"), dict) else {}
                return attempt.get("fingerprint") or context.get("fingerprint")
    return None


def _review_saw(board, task_id: int, reviewed: dict, observed: dict) -> dict:
    """{path: content} of every uncommitted path as the last passing review saw it. begin_phase records it (`seen`);
    a review recorded before that saw the checkout as it is now exactly when the content fingerprint its attempt
    judged is the checkout's fingerprint now, and otherwise nothing is known about what it saw."""
    seen = reviewed.get("seen")
    if isinstance(seen, dict):
        return seen
    judged = _review_fingerprint(board, task_id, reviewed)
    if judged and judged == task_evidence.FINGERPRINT(Path(board.project_root)):
        return dict(observed)
    return {}


UNATTRIBUTED = ("no recorded phase of this task changed it and no reconciliation records it as restored by this task, "
                "so nothing establishes it as this task's work")


def checkpoint_problems(board, task_id: int) -> list[str]:
    ledger = te.Ledger(board.workflow, task_id).load()
    row = ledger.get("active") or next(iter(reversed(ledger.get("history") or [])), {})
    # Old manually supervised workflows had no coordinator evidence plan. Keep
    # their explicit commit gates; never pretend that absent historical proof
    # is fresh modern coordinator evidence.
    if (row.get("evidence_plan") or store._dict(row.get("settings")).get("unattended")
            or task_evidence.served_needed(row, board.read_ticket(task_id))):
        from harmony import project_settings, orchestration_stop
        paused = project_settings.managed_problem(board, task_id)
        if paused or orchestration_stop.requested(Path(board.workflow) / "execution-queue/queue.json"):
            return [paused or "Orchestration stopped; checkpoint held"]
        graph, why = board.graph(task_id)
        if not isinstance(graph, dict) or why:
            return ["The task graph cannot verify this checkpoint: " + str(why or "missing graph")]
        return board._local_execution_problems(task_id, board.read_ticket(task_id), graph)
    return []


def _standing_plan(board, task_id: int, rec: dict, snap: dict, live, authority, *, probing: bool,
                   request_only: bool = False, check_proof: bool = True) -> dict:
    """What a standing authorization may checkpoint now, {"paths", "grant", "covers", "unattributed"}, or BranchError
    saying why not. Reads only. `covers` names, among `paths`, the mixed paths, the paths restored for another task (by
    a human's reconciliation, whether or not that record's bytes are still current: the checkpoint refreshes them) and
    the paths a human named (`request_checkpoint`) that nothing else attributes: each is covered only as the last
    passing review saw it, so the checkpoint registers nothing the review did not see. `unattributed` lists the
    uncommitted paths the plan leaves where they are because nothing attributes them to this task (UNATTRIBUTED),
    whether or not the review saw them: unrelated work in the tree is never swept into a task's checkpoint.

    `probing` also checks that no worker or other writer is alive; a poll leaves that to the advance.
    """
    workflow_id, why = _passed_workflow(board, task_id)
    if why:
        raise BranchError(why)
    problems = checkpoint_problems(board, task_id) if check_proof else []
    if problems:
        raise BranchError("Reviewed checkpoint awaits verification: " + "; ".join(problems))
    if probing:
        writers = _writers(board, live, None)
        if writers:
            raise BranchError(writers)
    grant, why = authority(task_id, workflow_id)
    if not grant and not request_only:
        raise BranchError(why)
    changes = rec.get("changes") if isinstance(rec.get("changes"), dict) else {}
    reviewed = changes.get("reviewed")
    if not isinstance(reviewed, dict):
        if not grant:
            raise BranchError("Reviewed path attribution is unavailable; name the exact paths in Companion before requesting approval")
        paths = _unrecorded_paths(board, task_id, rec, grant)
        return {"paths": paths, "grant": grant,
                "unattributed": sorted(set(_observed(Path(board.project_root), snap)) - set(paths))}
    next_action = (f"Next action: review the change yourself and use `nlh task branch checkpoint --task-id {task_id}`, "
                   "or restore the reviewed content")
    if reviewed.get("node") != _last_review_node(board, task_id):
        raise BranchError(f"the record of what was reviewed is not of its last review. {next_action}")
    owned = reviewed.get("owned") or {}
    if owned and reviewed.get("head_sha") != snap["head_sha"]:
        raise BranchError(f"its branch moved after the review. {next_action}")
    observed = _observed(Path(board.project_root), snap)
    seen = _review_saw(board, task_id, reviewed, observed)
    # A mixed path (a phase of this task changed it, and it also held other work) is covered only as the last passing
    # review saw it: the same content now. Anything else about it is ambiguous and holds for a human.
    mixed = {p: why for p, why in (changes.get("mixed") or {}).items() if p in observed}
    covered_mixed = {p: why for p, why in mixed.items() if seen.get(p) == observed[p]}
    ambiguous = sorted(set(mixed) - set(covered_mixed))
    if ambiguous:
        path = ambiguous[0]
        raise BranchError(f"ownership of {_listed(ambiguous)} is ambiguous ({path}: {mixed[path]}), and the last "
                          f"independent review did not see its current content. {next_action}")
    # An owned path that is also mixed (it changed outside any recorded phase, so its owned content went stale) is
    # judged by the mixed rule above: what the review saw, not the stale entry.
    changed = sorted(p for p, entry in owned.items() if p not in mixed and observed.get(p) != entry)
    if changed:
        raise BranchError(f"{_listed(changed)} changed after the independent review. {next_action}")
    # Work a human recorded as restored by this task is covered where the record names the path and the review saw
    # its current content. The record's bytes may be those of an earlier draft (a correction edited the restored work
    # since; a human refreshed nothing): the human's record and the passing review establish the path, and the
    # checkpoint then refreshes the record to what it commits (_refresh_restorations).
    restored = {p: source for p, (entry, source) in _restorations_held(board, task_id).items()
                if p not in owned and p in observed and observed[p] != "not-a-file" and observed[p] == seen.get(p)}
    # An uncommitted path nothing attributes to this task is left where it is, whether or not the review saw it: the
    # review judged the candidate, not whose work each file is, and unrelated work in the tree is not this task's.
    unattributed = sorted(p for p in observed if p not in owned and p not in mixed and p not in restored)
    paths = sorted({*owned, *covered_mixed, *restored})
    covers = {"mixed": covered_mixed, "restored": restored}
    intent = rec.get("intent")
    if intent and not intent.get("standing"):
        # Paths someone named stay as named: within what the records attribute, or a path nothing attributes that
        # the human's naming claims for this task, exactly where the review saw its current content.
        named = {p: f"named by {intent['by']}; {UNATTRIBUTED}" for p in intent["paths"]
                 if p in unattributed and observed[p] != "not-a-file" and seen.get(p) == observed[p]}
        outside = sorted(set(intent["paths"]) - set(paths) - set(named))
        if outside:
            raise BranchError(f"the requested checkpoint names {_listed(outside)}, outside the reviewed changes. "
                              f"{next_action}")
        paths, covers = intent["paths"], {**covers, "named": named}
        unattributed = [p for p in unattributed if p not in named]
    partial = sorted(set(paths) & set(snap["staged"]) & set(snap["unstaged"]))
    if partial:
        raise BranchError(f"{_listed(partial)} is partly staged, and committing it would disturb that. {next_action}")
    return {"paths": paths, "grant": grant, "unattributed": unattributed,
            "covers": {kind: {p: v for p, v in table.items() if p in paths} for kind, table in covers.items()}}


def checkpoint_status(board, task_id: int) -> dict | None:
    """Read-only projection of the canonical branch intent/checkpoint; no writes or new Done flag."""
    try:
        ledger = te.Ledger(board.workflow, task_id).load()
    except te.ExecutionError:
        # The execution projection reports uncertain activity. No checkpoint action can be established.
        return None
    rec = ledger.get("branch") or {}
    if not rec:
        return None
    row = ledger.get("active") or next(iter(reversed(ledger.get("history") or [])), {})
    workflow_id = row.get("workflow_id")
    checkpoints = [c for c in rec.get("checkpoints") or []
                   if c.get("workflow_id") == workflow_id and c.get("label") == "reviewed"]
    reviewed = store._dict(rec.get("changes")).get("reviewed") or {}
    remaining = set(reviewed.get("owned") or {}) | set(reviewed.get("mixed") or {})
    pending = _completion_problem(board, task_id, ledger)
    if pending:
        held = bool(checkpoints) and not remaining and not rec.get("intent")
        return {"state": "awaiting_finalization",
                "label": "Checkpointed / Finalization pending" if held else "Workflow finalization pending",
                "ready": False, "sha": checkpoints[-1]["sha"] if held else None,
                "paths": checkpoints[-1]["paths"] if held else sorted(remaining),
                "problem": pending, "action": "finalize", "workflow_id": workflow_id}
    if checkpoints and not remaining and not rec.get("intent"):
        return {"state": "checkpointed", "label": "Verified / Checkpointed", "ready": True,
                "sha": checkpoints[-1]["sha"], "paths": checkpoints[-1]["paths"]}
    intent = rec.get("intent")
    reviewed = store._dict(rec.get("changes")).get("reviewed") or {}
    paths = sorted(set(reviewed.get("owned") or {}) | set(reviewed.get("mixed") or {}))
    legacy = not rec.get("changes") and row.get("outcome") == "completed" and not checkpoints
    if legacy:
        try:
            legacy = store._dict(_raw_state(Path(board.project_root), ledger)).get("state") not in ("no_code", "checkpoint", "reviewed_commit")
        except (store.StoreError, OSError):
            pass  # unplaceable historical work remains explicitly unresolved
    if not intent and not paths and not legacy:
        return None
    request = next((r for r in board.read_ticket(task_id).get("approval_requests") or []
                    if intent and r.get("id") == intent.get("request_id")), {})
    verified = _review_state(board, task_id) == "passed" and not checkpoint_problems(board, task_id)
    label = "Reviewed / Confirm checkpoint paths" if legacy else "Verified / Awaiting local commit" if verified else "Awaiting verification / local checkpoint"
    return {"state": "awaiting_commit", "label": label, "ready": False,
            "paths": intent["paths"] if intent else paths, "request_id": request.get("id"),
            "decision": request.get("state"), "problem": rec.get("finalization_error"),
            "action": "finalize", "workflow_id": workflow_id}


def recheck_checkpoint(board, config: dict, task_id: int, *, live, now: str) -> None:
    """Explicit Companion recovery: recollect only the already-approved checks, never a model or new consent."""
    from harmony import task_queue, project_settings
    with te.delivery_lock(board.workflow) as held:
        if not held:
            raise BranchError("Another local delivery holds the checkout; retry when it finishes")
        with _checkout_lock(board):
            snap = snapshot(Path(board.project_root))
            rec = _own_branch(board, config["branches"], task_id, snap)
            with store._Lock(board.lock_path):
                busy = task_queue.slot_problem(board, live, probe_workers=True, delivering=True)
                if busy:
                    raise BranchError(busy)
            _standing_plan(board, task_id, rec, snap, live,
                           lambda n, w: task_queue.checkpoint_authority(board, n, w),
                           probing=False, request_only=True, check_proof=False)
            problems = checkpoint_problems(board, task_id)
            if any(not p.startswith("validation ") for p in problems):
                raise BranchError("Resolve verification prerequisites before rechecking tests: " + "; ".join(problems))
            ls = te.Ledger(board.workflow, task_id)
            ledger = ls.load()
            row = ledger.get("active") or next(iter(reversed(ledger.get("history") or [])), {})
            plan, settings = row.get("evidence_plan"), row.get("settings") or {}
            if not plan or task_evidence.plan_outdated(plan, settings):
                raise BranchError("The evidence plan needs workflow recovery; checkpoint retry cannot change its approved terms")
            collected = task_evidence.collect(board, task_id, row["workflow_id"], plan, settings,
                ledger.get("validation_evidence") or {}, lock_fd=None, now=now,
                stop_queue=str(Path(board.workflow) / "execution-queue/queue.json"),
                stop_check=lambda: project_settings.managed_problem(board, task_id) is not None)
            outcome = "failed" if collected.get("failed") else "missing" if collected.get("missing") or collected.get("beyond_scope") else "passed"
            with ls.locked():
                fresh = ls.load()
                current = fresh.get("active") or next(iter(reversed(fresh.get("history") or [])), {})
                if current.get("workflow_id") != row["workflow_id"]:
                    raise BranchError("The workflow changed during validation; no checkpoint was made")
                fresh["validation_evidence"] = {**(fresh.get("validation_evidence") or {}), **collected["results"]}
                fresh["validation_runs"] = [*(fresh.get("validation_runs") or []), {
                    **collected["metrics"], "workflow_id": row["workflow_id"], "node": "checkpoint-recheck",
                    "outcome": outcome, "at": now}][-task_evidence.MAX_VALIDATION_RUNS:]
                ls.write(fresh)
            if outcome != "passed":
                raise BranchError("Approved validation still does not pass; inspect the retained results before checkpointing")
            paused = project_settings.managed_problem(board, task_id)
            if paused:
                raise BranchError(paused)


def finalize_reviewed(board, config: dict, task_id: int, *, live=(), actor: str, now: str,
                      refresh: bool = False, paths=None, revalidate: bool = False) -> dict | None:
    """Durable, idempotent completion handoff. Call on exit/advance or explicit POST, never GET/poll.

    Reuses the branch intent, approval and verified commit journal. A request is
    not consent. Declines/stale content are held until an explicit refresh; a
    recorded approval/commit survives interruption without another decision.
    """
    from harmony import project_settings, task_projects, task_queue
    board, config = task_projects.context(board, config, task_id)
    if not config.get("branches") or project_settings.managed_problem(board, task_id):
        return checkpoint_status(board, task_id)
    # Settle the existing local gate before binding a commit request to the
    # graph. Otherwise automatic closure immediately makes that offer stale.
    board.sync_completion(task_id, now=now)
    authority = lambda number, workflow: task_queue.checkpoint_authority(board, number, workflow)
    try:
        # Local closure finishes the graph/ticket first. Settle that same
        # quiescent workflow before carry_base reads accepted checkpoints;
        # a real supervisor may immediately dispatch without any intervening GET.
        if te._worker_gone(board.workflow, task_id):
            te.reconcile(board, task_id, board.runs_dir, live, now=now)
        if revalidate:
            recheck_checkpoint(board, config, task_id, live=live, now=now)
        automatic = False
        with _checkout_lock(board):
            snap = snapshot(Path(board.project_root))
            rec = record(board, task_id)
            if not rec or snap["head"] != rec["name"]:
                return checkpoint_status(board, task_id)
            why = _operation_problem(snap) or _writers(board, live, None)
            if why:
                raise BranchError(why)
            workflow_id, why = _passed_workflow(board, task_id)
            if why:
                return checkpoint_status(board, task_id)
            intent = rec.get("intent")
            # A crash after Git but before the ledger must finish the existing
            # exact commit record before rechecking content against its old parent.
            if intent and _already_committed(Path(board.project_root), intent, snap["head_sha"]):
                _perform_locked(board, config["branches"], task_id, actor, now, live)
                return checkpoint_status(board, task_id)
            if intent and not refresh:
                request = next((r for r in board.read_ticket(task_id).get("approval_requests") or []
                                if r.get("id") == intent.get("request_id")), {})
                if request.get("state") == "approved":
                    _perform_locked(board, config["branches"], task_id, actor, now, live)
                return checkpoint_status(board, task_id)
            if paths is not None and not store._dict(rec.get("changes")).get("reviewed"):
                problems = checkpoint_problems(board, task_id)
                if problems:
                    raise BranchError("Reviewed checkpoint awaits verification: " + "; ".join(problems))
                # Explicit human-named legacy recovery requests consent for
                # exact current bytes; it never fabricates phase ownership.
                _bind_checkpoint(board, config["branches"], task_id, _clean_paths(paths),
                                 f"Task #{task_id}: reviewed local recovery", actor, now, live, False)
                return checkpoint_status(board, task_id)
            plan = _standing_plan(board, task_id, rec, snap, live, authority,
                                  probing=True, request_only=True)
            if not plan["paths"]:
                return checkpoint_status(board, task_id)
            if paths is not None:
                named = _clean_paths(paths)
                if set(named) - set(plan["paths"]):
                    raise BranchError("The requested paths include changes not attributed to the passing review")
                plan["paths"] = named
            automatic = bool(plan["grant"]) and not refresh
            if not automatic:
                title = " ".join(str(board.read_ticket(task_id).get("title") or "reviewed work").split())
                _bind_checkpoint(board, config["branches"], task_id, plan["paths"],
                                 f"Task #{task_id}: {title}"[:200], actor, now, live, False,
                                 covers=plan.get("covers"))
        if automatic:
            _standing_checkpoint(board, config["branches"], task_id, live, authority, actor, now)
        return checkpoint_status(board, task_id)
    except store.StoreError as exc:
        with _checkout_lock(board):
            rec = record(board, task_id)
            if rec and rec.get("finalization_error") != exc.message:
                _store_record(board, task_id, {**rec, "finalization_error": exc.message})
        status = checkpoint_status(board, task_id)
        return {**(status or {}), "state": "held", "ready": False, "problem": exc.message, "action": "finalize"}


def finalize_head(board, config: dict, *, live=(), actor: str, now: str) -> dict | None:
    """Finalize the current branch owner even when it started outside an empty queue."""
    if not config.get("branches"):
        return
    try:
        owner = _owner(board, snapshot(Path(board.project_root))["head"])
        if owner is not None:
            finalize_reviewed(board, config, owner, live=live, actor=actor, now=now)
            rec = record(board, owner) or {}
            if rec.get("checkpoints"):
                return {"owner": owner, "checkpoint": rec["checkpoints"][-1]}
    except (store.StoreError, OSError):
        pass  # admission still reads the canonical guard and refuses uncertainty


def finalize_projects(board, config: dict, *, live=(), actor: str, now: str) -> dict:
    """Finalize current heads in each assigned Managed repository, keeping one canonical task store."""
    from harmony import project_settings, task_projects
    roots = {str(Path(board.project_root).resolve()): None}
    for number, root in task_projects.assignments(board).items():
        if root:
            roots.setdefault(str(Path(root).resolve()), number)
    finalized = {}
    for root, number in roots.items():
        try:
            scoped, settings = (board, config) if number is None else task_projects.context(board, config, number)
            preference = project_settings.preference(scoped, Path(root))
            if preference["mode"] != "managed" or preference["paused"]:
                continue
            result = finalize_head(scoped, settings, live=live, actor=actor, now=now)
            if result:
                finalized[root] = result
        except (store.StoreError, OSError, ValueError):
            continue  # one unresolved origin never lends authority to another
    return finalized


def _restoring_records(board, task_id: int) -> list[tuple[int, dict]]:
    """[(restored task, its current reconciliation)] for every human reconciliation that records work restored by this
    task (reconcile, "restored", of the restored task's latest completed workflow). Reads only; an unreadable ledger
    records nothing here."""
    found = []
    for path in sorted(Path(board.workflow, "executions").glob("*.json")):
        if not path.stem.isdigit() or int(path.stem) == task_id or not same_repository(board, int(path.stem)):
            continue
        with contextlib.suppress(store.StoreError):
            ledger = te.Ledger(board.workflow, int(path.stem)).load()
            entry = ledger.get("reconciliation")
            if (isinstance(entry, dict) and entry.get("state") == "restored" and entry.get("into_task") == task_id
                    and entry.get("workflow_id") == _latest_completed(ledger)):
                found.append((int(path.stem), entry))
    return found


def _restorations_held(board, task_id: int) -> dict[str, tuple[str, int]]:
    """{path: (content entry, restored task)} for every path a human's reconciliation records as restored by this
    task, with the bytes the record names. Reads only."""
    found = {}
    for number, entry in _restoring_records(board, task_id):
        for rel, value in store._dict(entry.get("restoration_entries")).items():
            if isinstance(value, str):
                found[rel] = (value, number)
    return found


def _refresh_restorations(board, task_id: int, checkpoint: dict, actor: str, now: str) -> list[dict]:
    """After a reviewed, passing checkpoint of this task: bring each human reconciliation that records work restored
    by this task up to the bytes the checkpoint commits for its restored paths, where they differ. The human's record
    stands (state, source, holder, reason, who and when): only the exact content its paths hold is rederived from
    the commit the passing review saw, so accepted_work later compares the holder's accepted commit with what was
    reviewed and committed, never with an earlier draft a correction has since edited. The earlier record is kept in
    `reconciliations`; the refreshed one says what was refreshed, from which checkpoint, under `refreshed`. Writes only
    those tasks' ledgers; asked again for the same checkpoint it changes nothing. [{"task_id", "paths"}] refreshed."""
    if checkpoint.get("label") != "reviewed" or checkpoint.get("review") != "passed":
        return []
    root, committed, refreshed = Path(board.project_root), set(checkpoint.get("paths") or []), []
    for number, entry in _restoring_records(board, task_id):
        recorded = {p: v for p, v in store._dict(entry.get("restoration_entries")).items() if isinstance(v, str)}
        paths = sorted(p for p in recorded if p in committed)
        held = _tree_entries(root, checkpoint["sha"], paths) if paths else {}
        changed = {p: held[p] for p in paths if p in held and held[p] != recorded[p]}
        if not changed:
            continue
        ledger_store = te.Ledger(board.workflow, number)
        with ledger_store.locked():
            ledger = ledger_store.load()
            current = ledger.get("reconciliation")
            if not (isinstance(current, dict) and current.get("state") == "restored"
                    and current.get("into_task") == task_id and current.get("workflow_id") == entry.get("workflow_id")):
                continue  # the record changed meanwhile; it is not overwritten
            entries = {**store._dict(current.get("restoration_entries")), **changed}
            provenance = copy.deepcopy(store._dict(current.get("provenance")))
            sources = store._dict(provenance.get("paths"))
            if sources:
                provenance["in_checkout"] = {p: "as_committed" if entries.get(p) == store._dict(e).get("committed")
                                             else "differs" for p, e in sources.items()}
            revised = {**current, "restoration_entries": entries, **({"provenance": provenance} if provenance else {}),
                       "refreshed": {"at": now, "by": actor, "task_id": task_id, "checkpoint": checkpoint["sha"],
                                     "workflow_id": checkpoint.get("workflow_id"), "paths": sorted(changed),
                                     "why": f"Task #{task_id}'s reviewed checkpoint {checkpoint['sha'][:12]} commits "
                                            "these restored paths as its passing independent review saw them"}}
            ledger["reconciliations"] = (ledger.get("reconciliations") or []) + [current]
            ledger["reconciliation"] = revised
            ledger_store.write(ledger)
        refreshed.append({"task_id": number, "paths": sorted(changed)})
    return refreshed


def _standing_checkpoint(board, policy: dict, task_id: int, live, authority, actor: str, now: str
                         ) -> tuple[dict | None, list[str]]:
    """Make the checkpoint a standing authorization covers: the request, a decision naming it, then the one commit.
    Asking again returns the same request and an interrupted commit is recognized, so a retry never repeats a step.
    (checkpoint or None when the task's attributed work left nothing uncommitted, the paths left as unattributed)."""
    with _checkout_lock(board):
        snap = snapshot(Path(board.project_root))
        rec = _own_branch(board, policy, task_id, snap)
        plan = _standing_plan(board, task_id, rec, snap, live, authority, probing=True)
        if not plan["paths"]:
            return None, plan["unattributed"]
        grant, intent = plan["grant"], rec.get("intent")
        covers = {kind: table for kind, table in (plan.get("covers") or {}).items() if table}
        if not intent or intent.get("standing"):
            title = " ".join(str(board.read_ticket(task_id).get("title") or "reviewed work").split())
            _, intent, _ = _bind_checkpoint(board, policy, task_id, plan["paths"], f"Task #{task_id}: {title}"[:200],
                                            "execution-queue", now, live, False, standing=grant, covers=covers)
        elif covers != (intent.get("covers") or {}):  # a human's named paths: record why each counts, as above
            intent = {**intent, "covers": covers} if covers else {k: v for k, v in intent.items() if k != "covers"}
            _store_record(board, task_id, {**rec, "intent": intent})
        request = next(r for r in board.read_ticket(task_id)["approval_requests"] if r.get("id") == intent["request_id"])
        board.decide(task_id, request_id=request["id"], action="commit", gate=request["gate_id"],
                     binding=request["binding_token"], decision="approve", actor="execution-queue", now=now,
                     via="standing-authorization",
                     note=(f"Standing checkpoint authorization {grant['id']} by {grant['by']} at {grant['at']}: this "
                           f"one reviewed checkpoint of {len(intent['paths'])} path(s). No push, merge or deployment."))
        return _perform_locked(board, policy, task_id, actor, now, live)[1], plan["unattributed"]


def queue_gate(board, config: dict, live, *, settle: bool = False, actor: str = "execution-queue",
               now: str | None = None, authority=None) -> dict | None:
    """Whether the checkout may be handed to the next queued task. Call with no queue, board or ledger lock held.

    None when branches are off. `settle` (an advance only; polls never commit) makes the previous task's authorized
    checkpoint first. `authority(task_id, workflow_id)` returns the standing authorization covering that workflow, or
    None and why not. `gate["checkpoint"]` is the checkpoint this call finished, if any.
    """
    from harmony import project_settings
    policy_state = project_settings.preference(board, Path(board.project_root))
    if policy_state['mode'] != 'managed' or policy_state['paused']:
        return None
    policy = config.get("branches")
    if not policy:
        return None
    try:
        root = Path(board.project_root)
        snap = snapshot(root)
        owner = _owner(board, snap["head"])
        gate = {"head": snap["head"], "owner": owner, "problem": _operation_problem(snap)}
        if gate["problem"]:
            return gate
        if snap["head"] is None:
            gate["problem"] = ("the checkout is on a detached HEAD, so the next task's branch could strand its "
                               "commits. Next action: switch to a branch yourself, then Run next")
            return gate
        rec = record(board, owner) if owner is not None else None
        if rec:
            pending = _completion_problem(board, owner, te.Ledger(board.workflow, owner).load())
            if pending:
                gate["problem"] = pending
                return gate
        if settle and rec and rec.get("intent") and _already_committed(root, rec["intent"], snap["head_sha"]):
            gate["checkpoint"] = perform_checkpoint(board, config, owner, actor=actor, now=now or te._now(),
                                                    live=live)["checkpoint"]  # finish its record
            snap, rec = snapshot(root), record(board, owner)
        if not _dirty_paths(snap):
            return gate
        standing_held, unattributed = "", []
        intent = rec.get("intent") if rec else None
        if rec and authority and not (intent and (intent["kind"] == "wip" or not _authorization_problem(
                board, owner, board.read_ticket(owner), intent))):
            try:
                if settle:
                    made, unattributed = _standing_checkpoint(board, policy, owner, live, authority, actor,
                                                              now or te._now())
                    gate["checkpoint"] = made or gate.get("checkpoint")
                    snap, rec = snapshot(root), record(board, owner)
                else:  # the advance commits these; a poll only reports that it can
                    plan = _standing_plan(board, owner, rec, snap, live, authority, probing=False)
                    paths, unattributed = plan["paths"], plan["unattributed"]
                    snap = {**snap, **{key: [p for p in snap[key] if p not in paths]
                                       for key in ("staged", "unstaged", "untracked")}}
                    rec = {**rec, "intent": None}
                if not _dirty_paths(snap):
                    return gate
                if unattributed:
                    # Named, with why the standing authorization leaves them: a human says whose work they are.
                    standing_held = (f". {_listed(unattributed)}: {UNATTRIBUTED}; name "
                                     + ("it" if len(unattributed) == 1 else "them")
                                     + f" with `nlh task branch checkpoint --task-id {owner}` if "
                                     + ("it is" if len(unattributed) == 1 else "they are")
                                     + " this task's work (the standing authorization then commits exactly what the "
                                       "review saw), or move "
                                     + ("it" if len(unattributed) == 1 else "them") + " aside")
            except store.StoreError as exc:
                standing_held = f". No automatic checkpoint was made: {exc.message}"
        if rec and rec.get("intent"):
            ready = _ready_problem(board, owner, rec, snap)
            if ready:
                gate["problem"] = f"Task #{owner}'s work on {rec['name']} is not checkpointed: {ready}" + standing_held
                return gate
            if not settle:
                return gate  # the explicit advance commits it; a poll only reports that it can
            gate["checkpoint"] = perform_checkpoint(board, config, owner, actor=actor, now=now or te._now(),
                                                    live=live)["checkpoint"]
            snap = snapshot(root)
            if not _dirty_paths(snap):
                return gate
        whose = f"Task #{owner}'s branch {rec['name']}" if rec else _on_branch_text(snap)
        gate["dirty"] = _describe_dirty(snap)
        failed = bool(rec) and _review_state(board, owner) == "failed"
        gate["failed_owner"] = failed
        # A failed review's work is never offered a checkpoint: its recovery is a decision about the work itself.
        action = (f"decide Task #{owner}'s recovery in Companion's Execution queue"
                  if failed else
                  f"open Task #{owner}'s Inspect in Companion to finish review, verification and its local "
                  "checkpoint, or resolve its recovery action; leave unrelated changes out of the checkpoint"
                  if rec else "commit it on its own branch or move it aside yourself")
        gate["problem"] = (f"{whose} has uncommitted work outside any authorized checkpoint: {gate['dirty']}. "
                           "It stays where it is and the next task is not started. Next action: "
                           + action + (". Already-approved queued work continues automatically when eligible"
                                       if rec else ", then use Run next in Companion") + standing_held)
        return gate
    except store.StoreError as exc:
        return {"head": None, "owner": None, "problem": exc.message}
    except OSError as exc:
        return {"head": None, "owner": None, "problem": (f"the checkout could not be checked ({exc}). Next action: fix "
                                                         "the reported file problem, then Run next")}


def holds(gate: dict | None, task_id: int) -> str | None:
    """Why `gate` stops this candidate. A task continuing on its own branch is not leaving anything behind."""
    if not gate or not gate["problem"] or gate["owner"] == task_id:
        return None
    return gate["problem"]


# --------------------------------------------------------------------------
# status and end-of-day closeout
# --------------------------------------------------------------------------


def _recorded_tasks(board) -> list[tuple[int, dict]]:
    found = []
    for path in sorted(Path(board.workflow, "executions").glob("*.json"), key=lambda p: (len(p.stem), p.stem)):
        if path.stem.isdigit() and same_repository(board, int(path.stem)):
            rec = record(board, int(path.stem))
            if rec:
                found.append((int(path.stem), rec))
    return found


def _remote_sha(root: Path, remote: str, name: str) -> str | None:
    return _rev(root, f"refs/remotes/{remote}/{name}")


def _pr_label(commits: list[str], rec: dict) -> str:
    reviewed = {c["sha"] for c in rec.get("checkpoints") or [] if c.get("label") == "reviewed"}
    return "reviewed" if commits and all(sha in reviewed for sha in commits) else "unfinished"


def _draft_pr(task_id: int, title: object, rec: dict, commits: list[str], label: str) -> dict:
    lines = [f"Task #{task_id}: {title}", "", f"Base: {rec['base_ref']} at {rec['base_sha'][:12]}", "", "Checkpoints:"]
    lines += [f"- {c['sha'][:12]} [{c['label']}; review {c.get('review')}] {c['message']}"
              for c in rec.get("checkpoints") or []] or ["- none recorded"]
    if len(commits) > len(rec.get("checkpoints") or []):
        lines += ["", "Some commits on this branch were not made through a recorded checkpoint."]
    if label != "reviewed":
        lines += ["", "UNFINISHED: this branch holds work that has not passed review through a commit approval."]
    lines += ["", "Draft for human review. Merge and release keep their own approvals."]
    display = f"{'[WIP] ' if label != 'reviewed' else ''}Task #{task_id}: {title}"
    return {"title": display, "base": rec["base_ref"], "head": rec["name"], "draft": True, "body": "\n".join(lines),
            "command": ["gh", "pr", "create", "--draft", "--base", rec["base_ref"], "--head", rec["name"], "--title",
                        display, "--body-file", "-"]}


def _publish_ref(name: str, tip: str) -> str:
    return f"{name} at {tip}"


def _publish_grant(board, task_id: int, ticket: dict, name: str, tip: str) -> tuple[dict | None, str | None]:
    """The unspent, current publish request covering exactly this tip; otherwise None and why not."""
    action = (f"Next action: request approval of this exact tip with `nlh task branch publish --task-id {task_id}`, or "
              "authorize this closeout's push explicitly")
    approval = store._dict(ticket.get("approvals")).get("publish")
    request = store._approved_request(ticket, approval.get("request_id")) if isinstance(approval, dict) else None
    if request is None:
        return None, f"no push authorization. {action}"
    bound = store.approval_bound_problem(ticket, "publish", approval, request,
                                         store.work_cycle(board.graph_raw(task_id)))
    if bound:
        return None, f"{bound}. {action}"
    if request.get("content_ref") != _publish_ref(name, tip):
        return None, (f"publish approval {request['id']} covers {request.get('content_ref') or 'no exact branch tip'}, "
                      f"not {_publish_ref(name, tip)}. {action}")
    if store._dict(request.get("execution")).get("outcome") == "succeeded":
        return None, f"publish approval {request['id']} already made its one push. {action}"
    return request, None


def request_publish(board, config: dict, task_id: object, *, actor: str, now: str) -> dict:
    """Ask a human to approve pushing this branch's exact current tip. Nothing is pushed here."""
    policy = config.get("branches")
    if not policy:
        raise BranchError("task branches are not enabled for this project (execution.branches in harmony.json)")
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    root = Path(board.project_root)
    with _checkout_lock(board):
        rec = record(board, task_id)
        if not rec or rec["state"] != "ready":
            raise BranchError(f"Task #{task_id} has no task branch yet; there is nothing to publish")
        name = rec["name"]
        tip = _rev(root, f"refs/heads/{name}")
        if _protected(policy, name):
            raise BranchError(f"{name} is protected; it is never pushed from here")
        if tip is None or tip == rec["base_sha"] or _merged(root, policy, rec):
            raise BranchError(f"{name} has no unmerged commits; there is nothing to publish")
        commits = _git(root, "rev-list", "--reverse", f"{rec['base_sha']}..{tip}").stdout.split()
        label = _pr_label(commits, rec)
        summary = f"Push {name} at {tip[:12]} to {policy['remote']}: {len(commits)} commit(s), {label}."
        if label != "reviewed":
            summary += " It holds WIP or unrecorded commits."
        result = board.request_approval(task_id, action="publish", summary=summary,
                                        content_ref=_publish_ref(name, tip), actor=actor, now=now, via="task-branch")
    return {"task_id": task_id, "branch": name, "tip": tip, "label": label, "request": result["request"],
            "offer": result["offer"], "message": f"Publish approval requested for {name} at {tip[:12]}; nothing was pushed"}


def wrap_plan(board, config: dict) -> dict:
    """What end-of-day closeout needs from the recorded branches and commits. Reads only."""
    policy = config.get("branches")
    if not policy:
        return {"enabled": False, "branches": [], "message": "task branches are not enabled for this project"}
    root = Path(board.project_root)
    snap = snapshot(root)
    remote = policy["remote"]
    url = _git(root, "remote", "get-url", remote, check=False)
    rows = []
    for task_id, rec in _recorded_tasks(board):
        name = rec["name"]
        tip = _rev(root, f"refs/heads/{name}")
        ticket = board.read_ticket(task_id)
        row = {"task_id": task_id, "title": ticket.get("title"), "status": ticket.get("status"), "branch": name,
               "base_ref": rec.get("base_ref"), "base_sha": rec["base_sha"], "tip": tip, "exists": tip is not None,
               "merged": _merged(root, policy, rec), "ahead": 0, "commits": [], "changed_files": [],
               "checkpoints": copy.deepcopy(rec.get("checkpoints") or []), "pending_intent": rec.get("intent"),
               "remote_sha": None, "needs_push": False, "publish_approved": False, "publish_problem": None,
               "draft_pr": None,
               "protected": _protected(policy, name)}
        if tip is not None:
            row["remote_sha"] = _remote_sha(root, remote, name)
            row["needs_push"] = tip != row["remote_sha"] and not row["merged"] and tip != rec["base_sha"]
            granted, row["publish_problem"] = _publish_grant(board, task_id, ticket, name, tip)
            row["publish_approved"] = granted is not None
            row["commits"] = _git(root, "rev-list", "--reverse", f"{rec['base_sha']}..{tip}").stdout.split()
            row["ahead"] = len(row["commits"])
            row["changed_files"] = _git(root, "diff", "--name-only", rec["base_sha"], tip).stdout.split("\n")[:-1][
                :MAX_LISTED_FILES]
            if row["commits"] and not row["merged"]:
                row["label"] = _pr_label(row["commits"], rec)
                row["draft_pr"] = _draft_pr(task_id, ticket.get("title"), rec, row["commits"], row["label"])
        rows.append(row)
    return {"enabled": True, "base": policy["base"], "remote": remote,
            "remote_url": url.stdout.strip() if url.returncode == 0 else None, "checkout": snap["head"],
            "uncommitted": _dirty_paths(snap), "branches": rows,
            "note": ("Reads only. Update documentation from each branch's changed files; draft PRs are prepared, not "
                     "created. Human review, merge and release keep their own gates.")}


def _record_publish(board, task_id: int, request: dict, *, outcome: str, sha: str | None, note: str, actor: str,
                    now: str) -> str | None:
    """Record this push on the approved request it spent (or failed under). Returns why it could not be."""
    evidence = os.path.relpath(te.Ledger(board.workflow, task_id).path, board.project_root)
    try:
        board.record_execution(task_id, request_id=request["id"], action="publish", binding=request["binding_token"],
                               outcome=outcome, result_ref=sha, evidence=[evidence], note=note, actor=actor, now=now,
                               via="task-branch")
    except store.StoreError as exc:
        return exc.message
    return None


def _remote_tip(root: Path, remote: str, name: str) -> str | None:
    listed = _git(root, "ls-remote", "--heads", remote, f"refs/heads/{name}", check=False,
                  timeout=PUSH_TIMEOUT_S).stdout.split()
    return listed[0] if listed else None


def wrap_push(board, config: dict, *, authorized_by: str | None, actor: str, now: str) -> dict:
    """Push each permitted task branch that has outstanding commits: fast-forward only, then verify on the remote.

    `authorized_by` names the human's closeout authorization; without it only tips a current `publish` approval covers
    are pushed. A push that approval covers is recorded on its request, including one whose record was interrupted. A
    protected branch is never pushed. Other branches are reported, not retried or forced.
    """
    policy = config.get("branches")
    if not policy:
        raise BranchError("task branches are not enabled for this project (execution.branches in harmony.json)")
    root = Path(board.project_root)
    remote = policy["remote"]
    results = []
    with _checkout_lock(board):
        for row in wrap_plan(board, config)["branches"]:
            if not (row["needs_push"] or row["publish_approved"]):
                continue
            task_id, name, tip = row["task_id"], row["branch"], row["tip"]
            entry = {"task_id": task_id, "branch": name, "tip": tip}
            if row["protected"]:
                results.append({**entry, "outcome": "refused", "reason": f"{name} is protected"})
                continue
            request = _publish_grant(board, task_id, board.read_ticket(task_id), name, tip)[0]
            if not row["needs_push"]:  # the push happened and its record did not: finish the record, push nothing
                if not row["merged"] and tip != row["base_sha"] and _remote_tip(root, remote, name) == tip:
                    problem = _record_publish(board, task_id, request, outcome="succeeded", sha=tip, actor=actor,
                                              now=now, note=f"verified on {remote}; record finished after interruption")
                    results.append({**entry, "outcome": "recorded", "remote_sha": tip, "request_id": request["id"],
                                    **({"record_problem": problem} if problem else {})})
                continue
            if not (authorized_by or request):
                results.append({**entry, "outcome": "not_permitted", "reason": row["publish_problem"]})
                continue
            ref = f"refs/heads/{name}"
            done = _git(root, "push", "--quiet", remote, f"{tip}:{ref}", check=False, timeout=PUSH_TIMEOUT_S)
            reason = None
            if done.returncode != 0:
                reason = ((done.stderr or done.stdout).strip()[:500]
                          + ". Next action: reconcile the branch yourself; it is never force-pushed")
            else:
                listed = _remote_tip(root, remote, name)
                if listed != tip:
                    reason = (f"the remote shows {listed[:12] if listed else 'no such branch'}, not {tip[:12]}. Next "
                              "action: inspect the remote before retrying")
            if reason:
                if request:
                    _record_publish(board, task_id, request, outcome="failed", sha=None, note=reason[:1000], actor=actor,
                                    now=now)
                results.append({**entry, "outcome": "failed", "reason": reason})
                continue
            rec = record(board, task_id)
            _store_record(board, task_id, {**rec, "pushed": {
                "remote": remote, "sha": tip, "at": now, "by": actor, "request_id": request["id"] if request else None,
                "authorized_by": f"publish approval {request['id']}" if request else authorized_by}})
            outcome = {**entry, "outcome": "pushed", "remote_sha": tip, "request_id": request["id"] if request else None}
            if request:
                problem = _record_publish(board, task_id, request, outcome="succeeded", sha=tip, actor=actor, now=now,
                                          note=f"verified on {remote}")
                if problem:
                    outcome["record_problem"] = problem + ". Next action: run the same push again to finish the record"
            results.append(outcome)
    return {"remote": remote, "results": results}


def status(board, config: dict, task_id: object, live=()) -> dict:
    """One task's recorded branch and whether the checkout could move for it. Reads only."""
    task_id = store.parse_task_id(task_id)
    from harmony import task_projects

    board, config = task_projects.context(board, config, task_id)
    policy = config.get("branches")
    if not policy:
        return {"task_id": task_id, "enabled": False, "branch": None}
    snap = snapshot(Path(board.project_root))
    return {"task_id": task_id, "enabled": True, "branch": record(board, task_id), "checkout": snap["head"],
            "uncommitted": _dirty_paths(snap), "start_problem": start_problem(board, config, task_id, live)}


LOCAL_COMMIT_REVIEW = "local-commit-review:"


def local_commit_review(board, task_id: int, request: dict) -> dict:
    """Read an immutable review artifact and compare only its scoped files. No grants or Git writes.

    The existing approval owns identity/decision/consent. content_ref is a content hash,
    never a caller-supplied filesystem path. Other commit approvals are unchanged.
    """
    board = board.for_task(task_id)
    ref = request.get("content_ref") or ""
    if ref.startswith("checkpoint "):
        import difflib
        rec = record(board, task_id) or {}
        intent = rec.get("intent") or {}
        if intent.get("request_id") != request["id"] or ref != "checkpoint " + str(intent.get("content_sha")):
            raise BranchError("This checkpoint request no longer holds the current exact-content intent", code=409)
        root = Path(board.project_root)
        snap = snapshot(root)
        current = (snap["head"] == rec["name"] and snap["head_sha"] == intent["head_sha"]
                   and _content_sha(root, rec["name"], snap["head_sha"], intent["paths"]) == intent["content_sha"])
        diff = []
        for path in intent["paths"]:
            before = _git(root, "show", intent["head_sha"] + ":" + path, check=False).stdout
            file = root / path
            after = (os.readlink(file) if file.is_symlink() else file.read_text(errors="replace")
                     if file.is_file() and file.resolve().is_relative_to(root.resolve())
                     and file.stat().st_size <= 1_000_000 else "")
            diff.extend(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                            fromfile="a/" + path, tofile="b/" + path))
        return {"current": current, "problems": [] if current else ["the branch or scoped content changed"],
                "review": {"summary": request["summary"], "branch": rec["name"], "base_commit": intent["head_sha"],
                           "message": intent["message"], "files": [{"path": p} for p in intent["paths"]],
                           "diff": "".join(diff)[:1_000_000],
                           "verification": ["Independent review passed; current validation and required served proof are rechecked before committing."],
                           "limitations": ["Local checkpoint only. Successor work remains held until the commit is verified and recorded."]},
                "handoff": "Approve local commit to checkpoint these exact reviewed paths and continue already-approved queued work when eligible."}
    match = re.fullmatch(r"local-commit-review:([a-f0-9]{64})", ref)
    if not match:
        raise BranchError("This request has no local commit review artifact")
    digest = match.group(1)
    folder = Path(board.workflow) / "evidence" / f"task-{int(task_id)}" / "commit-review"
    path = folder / (digest + ".json")
    if any(p.is_symlink() for p in (folder.parent.parent, folder.parent, folder, path)):
        raise BranchError("The review artifact must not use symlinks")
    try:
        if path.stat().st_size > 2_000_000:
            raise ValueError("review artifact is too large")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("review artifact hash changed")
        review = json.loads(raw)
        if review.get("kind") != "local-commit-review/v1" or review.get("task_id") != int(task_id):
            raise ValueError("review artifact identity does not match")
        files = review.get("files")
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_LISTED_FILES:
            raise ValueError("review file list is missing or invalid")
        root = Path(board.project_root).resolve()
        problems, seen = [], set()
        for row in files:
            relative = Path(row["path"])
            if (relative.is_absolute() or ".." in relative.parts or not relative.parts
                    or any(part.startswith(".") for part in relative.parts) or str(relative) in seen):
                raise ValueError("unsafe or duplicate reviewed path")
            seen.add(str(relative))
            file = root / relative
            if any(parent.is_symlink() for parent in (file, *file.parents) if parent != root and root in parent.parents):
                raise ValueError("reviewed paths must not use symlinks")
            if file.exists():
                if not file.is_file():
                    raise ValueError("reviewed path is not a file")
                value = hashlib.sha256(file.read_bytes()).hexdigest()
                mode = file.stat().st_mode & 0o777
            else:
                value, mode = None, None
            if value != row.get("sha256") or mode != row.get("mode"):
                problems.append(str(relative) + " changed since review preparation")
        head = _git(root, "rev-parse", "HEAD").stdout.strip()
        branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if head != review.get("base_commit") or branch != review.get("branch"):
            problems.append("checkout branch or base commit changed")
        if not isinstance(review.get("diff"), str) or not isinstance(review.get("message"), str):
            raise ValueError("review diff or commit message is missing")
        return {"review": review, "content_ref": ref, "current": not problems, "problems": problems,
                "handoff": "Approval records permission only. The connected Codex session can read the decision "
                           "through start_task/list_tasks, verify this exact content and perform one local commit. "
                           "It does not wake an idle Codex session; return to that session to continue. "
                           "No integration, merge, push, publication or orchestration is authorized."}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BranchError(f"Local commit review is unavailable: {exc}") from exc
