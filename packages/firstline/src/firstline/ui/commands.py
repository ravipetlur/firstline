"""The UI's writes. Each one is audited with the actor `ui:<reviewer>`.

Commands take a connection and plain values (no request objects) so they run inside
`db_call`. A command the safety rules refuse raises `Refused` with text shown to the person.

Fix approvals (approve or reject a spec, "Open draft PR" on a built change, withdraw a spec
that cannot go on) write only the store: the spec's status and the queued job, in one
transaction (`FixStore`). They are approver-only and audited as `ui:<approver>`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection
from datetime import datetime

from firstline.autonomy import ActionKind, Mode
from firstline.config import FirstlineConfig
from firstline.eval.agreement import gather_evidence, promotion_blocker
from firstline.store.db import transaction
from firstline.store.fixes import FixStateError, FixStatus, FixStore
from firstline.store.queue import JobQueue
from firstline.store.reviews import MAX_REASON, ReviewStore
from firstline.store.settings import SettingsStore
from firstline.ui.net import REVIEWER_RE, name_taken, sanitize_reviewer
from firstline.ui.queries.fixes import draft_pr_mode
from firstline.ui.queries.status import read_kill

NAME_RULE = "Use letters, digits, '.', '_' or '-', up to 32 characters."


class Refused(Exception):
    """The UI will not do this; `str(exc)` says why in plain words."""


NAME_TAKEN = (
    "That name belongs to a named login. Sign in with your own token, or pick another name."
)


def whoami(name: str, *, taken: Collection[str] = ()) -> str:
    """The reviewer name to keep in the session. Invalid characters are dropped.

    `taken` holds the `ui.users` names, which an unverified session may not use (audits would
    show `ui:<name>` for someone who never proved it). Raises `Refused` when nothing usable is
    left or the name is taken.
    """
    if not REVIEWER_RE.search(name):
        raise Refused(f"That name has no usable characters. {NAME_RULE}")
    cleaned = sanitize_reviewer(name)
    if name_taken(cleaned, taken):
        raise Refused(NAME_TAKEN)
    return cleaned


def require_approver(user: str | None, cfg: FirstlineConfig) -> str:
    """The verified `user` when they are a fix approver (`lanes.fix.approvers`).

    Raises `Refused` for a shared-token or local session (no user) and for a named user who
    is not an approver.
    """
    if user is None or user not in cfg.lanes.fix.approvers:
        raise Refused("Only a named fix approver can do this.")
    return user


def record_label(
    conn: sqlite3.Connection,
    *,
    outbox_id: int,
    label: str,
    reason: str | None,
    reviewer: str,
    clock: Callable[[], datetime],
    cfg: FirstlineConfig,
    user: str | None = None,
) -> None:
    """Label a proposal `useful` or `wrong` (audited as `review.label` by `ui:<reviewer>`).

    A `draft_pr` proposal can only be labelled by a verified fix approver (`user`).
    Raises `Refused` when the proposal is gone, is not reviewable, the input is invalid, or
    the caller may not label a `draft_pr` proposal.
    """
    row = conn.execute("SELECT kind FROM outbox WHERE id=?", (outbox_id,)).fetchone()
    if row is not None and row["kind"] == ActionKind.DRAFT_PR.value:
        reviewer = require_approver(user, cfg)
    try:
        ReviewStore(conn, clock=clock).add(
            outbox_id, label, reviewer=reviewer, reason=reason, actor=f"ui:{reviewer}"
        )
    except LookupError as exc:
        raise Refused("That proposal no longer exists.") from exc
    except ValueError as exc:
        raise Refused(str(exc)) from exc


def change_mode(
    conn: sqlite3.Connection,
    cfg: FirstlineConfig,
    *,
    kind: ActionKind,
    target: Mode,
    reviewer: str,
    user: str | None = None,
) -> None:
    """Set one kind's mode (audited as `autonomy.set` by `ui:<reviewer>`, with the evidence).

    Changing `draft_pr` is approver-only: `user` must be a verified fix approver.
    Raises `Refused` above the kind's cap, or for `auto` without evidence that clears the bar.
    Evidence is read on this connection just before the write.
    """
    if kind == ActionKind.DRAFT_PR:
        reviewer = require_approver(user, cfg)
    with transaction(conn):  # the gate and the write see the same evidence, and land together
        evidence = gather_evidence(conn, cfg.promotion.bars)[kind]
        blocker = promotion_blocker(kind, target, evidence)
        if blocker is not None:
            raise Refused(blocker)
        try:
            SettingsStore(conn).set_autonomy(
                kind, target, actor=f"ui:{reviewer}", evidence=evidence.to_audit()
            )
        except ValueError as exc:
            raise Refused(str(exc)) from exc


def set_kill(
    conn: sqlite3.Connection,
    cfg: FirstlineConfig,
    *,
    on: bool,
    confirm: str | None,
    reviewer: str,
) -> None:
    """Engage or release the settings kill switch (audited as `settings.set`).

    Releasing needs the word `resume` typed, and is refused while the config switch is on.
    """
    if not on:
        if cfg.safety.kill_switch:
            raise Refused(
                "The kill switch is on in firstline.yaml (safety.kill_switch). Turn it off there."
            )
        if (confirm or "").strip().lower() != "resume":
            raise Refused("Type resume to start writing again.")
    SettingsStore(conn).set_kill_switch(on, actor=f"ui:{reviewer}")


# --- the fix lane ------------------------------------------------------------------------


def _fix_refusal(exc: FixStateError) -> Refused:
    text = str(exc).strip() or "that fix changed meanwhile"
    return Refused(f"{text[0].upper()}{text[1:]}.")


def approve_spec(
    conn: sqlite3.Connection,
    cfg: FirstlineConfig,
    *,
    spec_id: int,
    user: str | None,
    clock: Callable[[], datetime],
) -> None:
    """Approve a pending spec: it becomes `approved` and its `fix_build` job is queued, in one
    transaction (audited as `fix.approved` by `ui:<approver>`). Approver-only."""
    approver = require_approver(user, cfg)
    try:
        FixStore(conn, clock=clock).approve(spec_id, approver, JobQueue(conn, clock=clock))
    except FixStateError as exc:
        raise _fix_refusal(exc) from exc


def reject_spec(
    conn: sqlite3.Connection,
    cfg: FirstlineConfig,
    *,
    spec_id: int,
    user: str | None,
    reason: str | None,
    clock: Callable[[], datetime],
) -> None:
    """Reject a pending spec with an optional reason (audited as `fix.rejected`). A rejected
    spec still blocks another fix for the ticket. Approver-only."""
    approver = require_approver(user, cfg)
    text = (reason or "").strip() or None
    if text is not None and len(text) > MAX_REASON:
        raise Refused(f"Keep the reason to {MAX_REASON} characters.")
    try:
        FixStore(conn, clock=clock).reject(spec_id, approver, text)
    except FixStateError as exc:
        raise _fix_refusal(exc) from exc


def withdraw_spec(
    conn: sqlite3.Connection,
    cfg: FirstlineConfig,
    *,
    spec_id: int,
    user: str | None,
    reason: str | None,
    clock: Callable[[], datetime],
) -> None:
    """Withdraw a spec that cannot or should not go on, with an optional reason (audited as
    `fix.withdrawn`): any blocking status but opened; not while its build or its pull request
    is in flight. The ticket can then get a new spec. Approver-only."""
    approver = require_approver(user, cfg)
    text = (reason or "").strip() or None
    if text is not None and len(text) > MAX_REASON:
        raise Refused(f"Keep the reason to {MAX_REASON} characters.")
    try:
        FixStore(conn, clock=clock).withdraw(spec_id, approver, reason=text)
    except FixStateError as exc:
        raise _fix_refusal(exc) from exc


def _suggested_pr(conn: sqlite3.Connection, outbox_id: int) -> sqlite3.Row | None:
    """A `draft_pr` row still waiting in `suggest` (source, key, revision and its PR)."""
    return conn.execute(
        "SELECT id, source, key, json_extract(payload_json, '$.revision') AS revision,"
        " json_extract(payload_json, '$.pr') AS pr FROM outbox"
        " WHERE id = ? AND kind = ? AND outcome = 'suggested'",
        (outbox_id, ActionKind.DRAFT_PR.value),
    ).fetchone()


def _pr_of(conn: sqlite3.Connection, outbox_id: int) -> object:
    row = conn.execute(
        "SELECT json_extract(payload_json, '$.pr') AS pr FROM outbox WHERE id = ? AND kind = ?",
        (outbox_id, ActionKind.DRAFT_PR.value),
    ).fetchone()
    if row is None or row["pr"] is None:
        return None
    return json.loads(row["pr"])


def approve_draft_pr(
    conn: sqlite3.Connection,
    cfg: FirstlineConfig,
    *,
    outbox_id: int,
    user: str | None,
    clock: Callable[[], datetime],
) -> None:
    """The "Open draft PR" click on a built change waiting in `suggest`: records the approval
    and queues (or re-arms) the revision's `fix_pr` job (audited as `fix.pr_approved`).

    Approver-only, and only while `draft_pr` is in `suggest` now. The clicked row must be a
    `suggested` `draft_pr` row of a built spec carrying exactly the spec's pull request. When
    it is not the spec's own row (a `fix_pr` job left it, say after the mode moved from auto to
    suggest), the spec is pointed at it first, so the job resubmits the row that was approved
    and Writeback finds that approval on it.
    """
    approver = require_approver(user, cfg)
    if read_kill(conn, cfg).on:
        raise Refused("The kill switch is on: nothing is being written, so no PR can open.")
    mode = draft_pr_mode(conn, cfg)
    if mode is not Mode.SUGGEST:
        raise Refused(f"Open draft PR works only in suggest mode; draft_pr is in {mode.value}.")
    fixes = FixStore(conn, clock=clock)
    with transaction(conn):
        row = _suggested_pr(conn, outbox_id)
        if row is None or row["revision"] is None or row["pr"] is None:
            raise Refused("That change is not waiting for an Open draft PR click.")
        spec = fixes.for_revision(str(row["source"]), str(row["key"]), str(row["revision"]))
        if spec is None or spec.status is not FixStatus.BUILT or spec.outbox_id is None:
            raise Refused("Spec is not built.")
        if spec.outbox_id != outbox_id:
            if _pr_of(conn, spec.outbox_id) != json.loads(row["pr"]):
                raise Refused("That pull request is not the one that was built.")
            fixes.set_outbox(spec.id, outbox_id)
        try:
            fixes.approve_pr(outbox_id, approver, JobQueue(conn, clock=clock))
        except FixStateError as exc:
            raise _fix_refusal(exc) from exc
