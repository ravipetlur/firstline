"""The Metrics screen: review agreement per action kind, reviewers, and why proposals were wrong."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from firstline.autonomy import ActionKind
from firstline.config import FirstlineConfig
from firstline.eval.agreement import Evidence
from firstline.ui.kinds import kind_label
from firstline.ui.queries._util import as_text
from firstline.ui.queries.autonomy import autonomy_rows

WRONG_LIMIT = 20

_REVIEWERS_SQL = (
    "SELECT reviewer,"
    " SUM(label = 'useful') AS useful, SUM(label = 'wrong') AS wrong, MAX(created_at) AS last_at"
    " FROM reviews GROUP BY reviewer ORDER BY MAX(created_at) DESC, reviewer"
)
_WRONG_SQL = (
    "SELECT r.created_at, r.reviewer, r.kind, r.reason, o.source, o.key"
    " FROM reviews r JOIN outbox o ON o.id = r.outbox_id"
    " WHERE r.label = 'wrong' AND r.reason IS NOT NULL AND TRIM(r.reason) != ''"
    " ORDER BY r.id DESC LIMIT ?"
)


@dataclass(frozen=True)
class ReviewerLine:
    reviewer: str
    useful: int
    wrong: int
    last_at: str


@dataclass(frozen=True)
class WrongReason:
    at: str
    reviewer: str
    kind: str
    source: str
    key: str
    reason: str

    @property
    def kind_label(self) -> str:
        return kind_label(self.kind)


@dataclass(frozen=True)
class Metrics:
    evidence: list[Evidence]
    reviewers: list[ReviewerLine]
    recent_wrong: list[WrongReason]
    below_bar: frozenset[ActionKind]
    """Kinds already at `auto` whose evidence no longer clears the bar (flagged, not demoted)."""

    def label(self, kind: ActionKind) -> str:
        return kind_label(kind)

    @property
    def total_reviews(self) -> int:
        return sum(ev.reviews for ev in self.evidence)


def read_metrics(conn: sqlite3.Connection, cfg: FirstlineConfig) -> Metrics:
    rows = autonomy_rows(conn, cfg)
    reviewers = [
        ReviewerLine(
            reviewer=as_text(r["reviewer"]),
            useful=int(r["useful"]),
            wrong=int(r["wrong"]),
            last_at=as_text(r["last_at"]),
        )
        for r in conn.execute(_REVIEWERS_SQL)
    ]
    wrong = [
        WrongReason(
            at=as_text(r["created_at"]),
            reviewer=as_text(r["reviewer"]),
            kind=as_text(r["kind"]),
            source=as_text(r["source"]),
            key=as_text(r["key"]),
            reason=as_text(r["reason"]).strip(),
        )
        for r in conn.execute(_WRONG_SQL, (WRONG_LIMIT,))
    ]
    return Metrics(
        evidence=[row.evidence for row in rows],
        reviewers=reviewers,
        recent_wrong=wrong,
        below_bar=frozenset(row.kind for row in rows if row.below_bar_while_auto),
    )
