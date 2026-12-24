"""Records written once, in the existing append-only ledger (design section 16).

Every step has a fixed key, so running it again finds the first record instead of writing a
second. The records live in ``lab.managed_events`` under ``LOOP_*`` kinds: no schema change, and
the ledger's own audit chain and backups cover them. ``MemoryStore`` behaves the same way without
a database, for tests and rehearsals.

No AI call or price read may run inside ``transaction()``: it holds the ledger's lock.
"""

import json
import threading
from contextlib import contextmanager
from datetime import UTC, datetime

from catalyst_lab.loop.rules import VERSION
from catalyst_lab.repository import json_safe

PREFIX = "LOOP_"
ALONE_LOCK = 812240701  # Not 719172026 (the ledger's writes) or 719172027 (the old engine).


def _packed(kind, key, body, at):
    if not kind.startswith(PREFIX) or not key.startswith("loop:"):
        raise ValueError("Loop records need a LOOP_ kind and a loop: key")
    if at.tzinfo is None:
        raise ValueError("A record needs a time with its time zone")
    packed = {"at": at.astimezone(UTC).isoformat(), "rules": VERSION, "data": json_safe(body)}
    json.dumps(packed, allow_nan=False)  # A NaN is a bug upstream; never store one.
    return packed


def _opened(key, packed, recorded_at):
    return {**packed["data"], "_key": key, "_at": datetime.fromisoformat(packed["at"]),
            "_recorded_at": recorded_at, "_rules": packed["rules"]}


class _Records:
    """What both stores share."""

    def get(self, key):
        with self.transaction() as tx:
            return tx.get(key)

    def put(self, kind, key, body, at) -> bool:
        """Record ``body`` under ``key`` unless something is there already. The first one wins."""
        with self.transaction() as tx:
            return tx.put(kind, key, body, at)

    def all(self, kind) -> list[dict]:
        with self.transaction() as tx:
            return tx.all(kind)

    def last(self, kind):
        with self.transaction() as tx:
            return tx.last(kind)

    def once(self, kind, key, make, at) -> tuple[dict, bool]:
        """The record under ``key``, made by ``make()`` only if it is missing. ``make`` runs
        outside any transaction, and nothing is recorded when it fails."""
        existing = self.get(key)
        if existing is not None:
            return existing, False
        body = make()
        created = self.put(kind, key, body, at)
        return self.get(key), created


class _LedgerTransaction:
    def __init__(self, store, conn):
        self._store, self._conn = store, conn

    def _row(self, row):
        return _opened(row["idempotency_key"], row["body"], row["recorded_at"])

    def get(self, key):
        row = self._conn.execute(
            """SELECT idempotency_key,body,recorded_at FROM lab.managed_events
            WHERE idempotency_key=%s""", (key,)).fetchone()
        return self._row(row) if row else None

    def put(self, kind, key, body, at):
        packed = _packed(kind, key, body, at)
        if self.get(key) is not None:
            return False
        self._store.event(self._conn, kind, packed, key=key)
        return True

    def all(self, kind):
        rows = self._conn.execute(
            """SELECT idempotency_key,body,recorded_at FROM lab.managed_events
            WHERE kind=%s ORDER BY event_seq""", (kind,)).fetchall()
        return [self._row(row) for row in rows]

    def last(self, kind):
        row = self._conn.execute(
            """SELECT idempotency_key,body,recorded_at FROM lab.managed_events
            WHERE kind=%s ORDER BY event_seq DESC LIMIT 1""", (kind,)).fetchone()
        return self._row(row) if row else None


class LoopStore(_Records):
    def __init__(self, managed_store):
        self._managed = managed_store

    @contextmanager
    def transaction(self):
        with self._managed.transaction() as conn:
            yield _LedgerTransaction(self._managed, conn)

    @contextmanager
    def alone(self):
        """True while this is the only process running the loop on this ledger."""
        conn = self._managed.repo.connect()
        try:
            conn.autocommit = True
            row = conn.execute("SELECT pg_try_advisory_lock(%s) AS held", (ALONE_LOCK,)).fetchone()
            yield row["held"]
        finally:
            conn.close()  # Ends the session, which releases the lock.


class MemoryStore(_Records):
    """The same promises, kept in memory."""

    def __init__(self):
        self._rows = {}  # key -> (kind, packed JSON text, recorded_at), in write order
        self._lock = threading.RLock()
        self._alone = threading.Lock()

    @contextmanager
    def transaction(self):
        with self._lock:
            before = dict(self._rows)
            try:
                yield self._Transaction(self._rows)
            except BaseException:
                self._rows.clear()
                self._rows.update(before)
                raise

    @contextmanager
    def alone(self):
        held = self._alone.acquire(blocking=False)
        try:
            yield held
        finally:
            if held:
                self._alone.release()

    class _Transaction:
        def __init__(self, rows):
            self._rows = rows

        def get(self, key):
            row = self._rows.get(key)
            return _opened(key, json.loads(row[1]), row[2]) if row else None

        def put(self, kind, key, body, at):
            packed = _packed(kind, key, body, at)
            if key in self._rows:
                return False
            self._rows[key] = (kind, json.dumps(packed), at.astimezone(UTC))
            return True

        def all(self, kind):
            return [_opened(key, json.loads(text), recorded)
                    for key, (row_kind, text, recorded) in self._rows.items() if row_kind == kind]

        def last(self, kind):
            rows = self.all(kind)
            return rows[-1] if rows else None
