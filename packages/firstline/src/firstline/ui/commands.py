"""The UI's writes. Each one is audited with the actor `ui:<reviewer>`.

Commands take a connection and plain values (no request objects) so they run inside
`db_call`. A command the safety rules refuse raises `Refused` with text shown to the person.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime

from firstline.autonomy import ActionKind, Mode
from firstline.config import FirstlineConfig
from firstline.eval.agreement import gather_evidence, promotion_blocker
from firstline.store.db import transaction
from firstline.store.reviews import ReviewStore
from firstline.store.settings import SettingsStore
from firstline.ui.net import REVIEWER_RE, sanitize_reviewer

NAME_RULE = "Use letters, digits, '.', '_' or '-', up to 32 characters."


class Refused(Exception):
    """The UI will not do this; `str(exc)` says why in plain words."""


def whoami(name: str) -> str:
    """The reviewer name to keep in the session. Invalid characters are dropped.

    Raises `Refused` when nothing usable is left.
    """
    if not REVIEWER_RE.search(name):
        raise Refused(f"That name has no usable characters. {NAME_RULE}")
    return sanitize_reviewer(name)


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
