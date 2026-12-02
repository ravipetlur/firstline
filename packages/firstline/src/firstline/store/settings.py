"""Key/value settings, including the kill switch (fail closed)."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any

from firstline.autonomy import MODE_CAPS, ActionKind, Mode
from firstline.clock import utcnow
from firstline.store.audit import audit
from firstline.store.db import iso, transaction

log = logging.getLogger(__name__)

KILL_SWITCH_KEY = "kill_switch"
AUTONOMY_PREFIX = "autonomy."


def autonomy_key(kind: ActionKind) -> str:
    return f"{AUTONOMY_PREFIX}{kind.value}"


class SettingsStore:
    def __init__(self, conn: sqlite3.Connection, *, clock: Callable[[], datetime] = utcnow) -> None:
        self._conn = conn
        self._clock = clock

    def get(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return default if row is None else str(row["value"])

    def set(self, key: str, value: str, *, actor: str) -> None:
        if key == KILL_SWITCH_KEY:
            value = value.strip().lower()
            if value not in ("on", "off"):
                raise ValueError(f"kill_switch must be 'on' or 'off', got {value!r}")
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                " updated_at=excluded.updated_at",
                (key, value, iso(self._clock())),
            )
            audit(
                self._conn,
                actor=actor,
                event="settings.set",
                detail={"key": key, "value": value if key == KILL_SWITCH_KEY else "changed"},
                clock=self._clock,
            )

    def kill_switch(self) -> bool:
        """True when the switch is on. Any storage error reads as on (fail closed)."""
        try:
            # Only an absent key or exactly "off" reads as off; anything else is on.
            return self.get(KILL_SWITCH_KEY) not in (None, "off")
        except sqlite3.Error:
            log.warning("kill switch unreadable; treating as on", exc_info=True)
            return True

    def set_kill_switch(self, on: bool, *, actor: str) -> None:
        self.set(KILL_SWITCH_KEY, "on" if on else "off", actor=actor)

    def autonomy_override(self, kind: ActionKind) -> Mode | None:
        """The settings override for this kind; None when unset. ValueError if unparseable."""
        raw = self.get(autonomy_key(kind))
        return None if raw is None else Mode(raw)

    def autonomy_mode(self, kind: ActionKind, default: Mode) -> Mode:
        """Override, else default. Never raises: any problem reads as at most shadow."""
        try:
            override = self.autonomy_override(kind)
        except (ValueError, sqlite3.Error):
            log.warning("autonomy setting for %s unreadable; capping at shadow", kind.value)
            return min(default, Mode.SHADOW)
        return default if override is None else override

    def set_autonomy(
        self,
        kind: ActionKind,
        mode: Mode,
        *,
        actor: str,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        cap = MODE_CAPS.get(kind)
        if cap is not None and mode > cap:
            raise ValueError(f"{kind.value} cannot exceed {cap.value}, got {mode.value}")
        with transaction(self._conn):
            try:
                previous = self.autonomy_override(kind)
            except ValueError:
                previous = None
            self.set(autonomy_key(kind), mode.value, actor=actor)
            audit(
                self._conn,
                actor=actor,
                event="autonomy.set",
                detail={
                    "kind": kind.value,
                    "from": previous.value if previous is not None else None,
                    "to": mode.value,
                    "evidence": evidence,
                },
                clock=self._clock,
            )
