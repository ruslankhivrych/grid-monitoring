"""SQLite-стан бота: підписники, останній стан мережі, історія подій."""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class Outage:
    id: int
    started_at: int
    ended_at: int | None
    start_soc: int | None
    end_soc: int | None
    start_known: bool
    has_gaps: bool


EXTRA_FIELDS = ("voltage", "frequency", "batt_power", "batt_voltage", "batt_current",
                "grid_import_w", "inverter_min", "inverter_max", "temp_max", "soh", "cycles",
                "bms", "pv_w", "generator_w", "warning_count", "wifi", "ac_current", "input_w", "output_w")


class Storage:
    @classmethod
    def reader(cls, path):
        from pathlib import Path
        db = cls.__new__(cls)
        db._db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        return db

    def __init__(self, path: str):
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._transaction_depth = 0
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS subscribers (chat_id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT, ts TEXT, soc INTEGER
            );
            CREATE TABLE IF NOT EXISTS pending_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_pending_notifications_id
                ON pending_notifications(id);
            CREATE TABLE IF NOT EXISTS telemetry (
                ts INTEGER PRIMARY KEY,
                soc INTEGER,
                load_power REAL,
                grid_present INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at INTEGER NOT NULL,
                ended_at INTEGER,
                start_soc INTEGER,
                end_soc INTEGER,
                start_known INTEGER NOT NULL DEFAULT 1,
                has_gaps INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_outage
                ON outages((1)) WHERE ended_at IS NULL;
            CREATE INDEX IF NOT EXISTS idx_outages_started ON outages(started_at);
            """
        )
        with self._db:
            self._db.execute("BEGIN")
            for table, fields in {
                "telemetry": {"source": "TEXT", **dict.fromkeys(
                    EXTRA_FIELDS, "REAL"
                )},
                "pending_notifications": {
                    "next_retry_at": "INTEGER NOT NULL DEFAULT 0",
                    "last_error": "TEXT", "failed_at": "INTEGER", "dtek_expires": "INTEGER",
                    "revision_end": "INTEGER",
                },
            }.items():
                existing = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
                for name, kind in fields.items():
                    if name not in existing:
                        self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_queue_chat ON pending_notifications(chat_id,id)"
            )

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self):
        """Allow one poll to commit history, state and messages together."""
        if self._transaction_depth:
            yield
            return
        self._transaction_depth += 1
        try:
            with self._db:
                yield
        finally:
            self._transaction_depth -= 1

    def _commit(self) -> None:
        if not self._transaction_depth:
            self._db.commit()

    def get_value(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_value(self, key: str, value) -> None:
        self._db.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)),
        )
        self._commit()

    def enabled(self, chat, category):
        return self.get_value(f"notify_{chat}_{category}") != "0"

    def queue_messages(self, messages: list[str], category="connection") -> None:
        with self.transaction():
            self._db.executemany(
                "INSERT INTO pending_notifications(chat_id,text) VALUES(?,?)",
                ((chat_id, message) for message in messages for chat_id in self.subscribers()
                 if self.enabled(chat_id, category)),
            )

    def add_telemetry(self, ts, soc, load_power, present, snapshot=None) -> None:
        extra = (*EXTRA_FIELDS, "source")
        values = (ts, soc, load_power, int(present), *(getattr(snapshot, k, None) for k in extra))
        self._db.execute(
            f"INSERT OR IGNORE INTO telemetry(ts,soc,load_power,grid_present,{','.join(extra)}) "
            f"VALUES({','.join('?' for _ in values)})", values)
        self._commit()

    def empirical_wh(self, ts, gap):
        """Lower quartile of observed AC Wh per full SOC range, not nameplate capacity."""
        values = []
        episodes = self._db.execute(
            "SELECT started_at,ended_at,start_soc-end_soc FROM outages "
            "WHERE start_known=1 AND has_gaps=0 AND start_soc-end_soc>=10 "
            "AND ended_at<=? AND started_at>=? ORDER BY ended_at DESC LIMIT 30",
            (ts, ts-90*86400))
        for start,end,drop in episodes:
            rows = self._db.execute(
                "SELECT ts,load_power,soc,pv_w,generator_w,grid_present FROM telemetry "
                "WHERE ts BETWEEN ? AND ? ORDER BY ts",(start,end)).fetchall()
            if len(rows)<4 or rows[0][0]!=start or rows[-1][0]!=end:
                continue
            energy = 0
            for a,b in zip(rows,rows[1:]):
                dt = b[0]-a[0]
                if (dt>gap or a[5] or a[1] is None or a[1]<0 or a[2] is None
                        or b[2] is None or b[2]>a[2] or a[3] or a[4]):
                    break
                energy += a[1]*dt/3600
            else:
                if energy>0:
                    values.append(energy*100/drop)
        if len(values)<5:
            return None
        values.sort()
        return int(values[len(values)//4])

    def recent_samples(self, ts: int) -> list[tuple]:
        return self._db.execute(
            "SELECT ts,soc,batt_power,load_power,grid_present FROM telemetry "
            "WHERE ts BETWEEN ? AND ? ORDER BY ts", (ts - 1800, ts)
        ).fetchall()

    def prune_telemetry(self, before: int) -> None:
        self._db.execute("DELETE FROM telemetry WHERE ts < ?", (before,))
        self._commit()

    def telemetry_between(self, start: int, end: int) -> list[tuple]:
        return self._db.execute(
            "SELECT ts,soc,load_power,grid_present FROM telemetry "
            "WHERE ts >= ? AND ts <= ? ORDER BY ts", (start, end),
        ).fetchall()

    def meter_rows(self, start, end):
        return self._db.execute(
            "SELECT ts,grid_import_w FROM telemetry WHERE ts BETWEEN ? AND ? ORDER BY ts",
            (start, end),
        ).fetchall()

    def latest(self):
        return self._db.execute(
            "SELECT ts,grid_present,soc,load_power,voltage,batt_power,grid_import_w,source "
            "FROM telemetry ORDER BY ts DESC LIMIT 1"
        ).fetchone()

    def chart_rows(self, start, end):
        return self._db.execute(
            "SELECT ts,soc,load_power,grid_present,voltage,batt_power FROM telemetry "
            "WHERE ts BETWEEN ? AND ? ORDER BY ts", (start, end),
        ).fetchall()

    def cancel_dtek(self, chat):
        cursor = self._db.execute(
            "DELETE FROM pending_notifications WHERE chat_id=? AND dtek_expires IS NOT NULL", (chat,))
        self._commit()
        return cursor.rowcount

    def queue_revision(self, chat, message, end):
        with self.transaction():
            self._db.execute("DELETE FROM pending_notifications WHERE chat_id=? AND revision_end=?",
                             (chat, end))
            self._db.execute("INSERT INTO pending_notifications(chat_id,text,revision_end) VALUES(?,?,?)",
                             (chat, message, end))

    def reset_revisions(self, chat):
        with self.transaction():
            self._db.execute("DELETE FROM pending_notifications WHERE chat_id=? AND revision_end IS NOT NULL",
                             (chat,))
            self._db.execute("DELETE FROM kv WHERE key=?", (f"dtek_history_{chat}",))

    def queue_for_chat(self, chat, message, expires=None):
        self._db.execute("INSERT INTO pending_notifications(chat_id,text,dtek_expires) VALUES(?,?,?)",
                         (chat, message, expires))
        self._commit()

    def still_pending(self, notification_id, now):
        return self._db.execute(
            "SELECT 1 FROM pending_notifications WHERE id=? AND (dtek_expires IS NULL OR dtek_expires>?) "
            "AND (revision_end IS NULL OR revision_end>?)",
            (notification_id, now, now)).fetchone() is not None

    def open_outage(self) -> Outage | None:
        row = self._db.execute(
            "SELECT id,started_at,ended_at,start_soc,end_soc,start_known,has_gaps "
            "FROM outages WHERE ended_at IS NULL",
        ).fetchone()
        return Outage(*row) if row else None

    def start_outage(self, ts: int, soc: int | None, known: bool) -> None:
        self._db.execute(
            "INSERT INTO outages(started_at,start_soc,start_known) VALUES(?,?,?)",
            (ts, soc, int(known)),
        )
        self._commit()

    def mark_outage_gap(self) -> None:
        self._db.execute("UPDATE outages SET has_gaps=1 WHERE ended_at IS NULL")
        self._commit()

    def end_outage(self, ts: int, soc: int | None) -> None:
        self._db.execute(
            "UPDATE outages SET ended_at=?,end_soc=? WHERE ended_at IS NULL", (ts, soc),
        )
        self._commit()

    def outage_summary(self, start: int, end: int) -> tuple[int, int, bool]:
        """Count overlapping episodes, clip durations to the requested interval.

        An open outage is counted only up to the last processed sample, since
        the grid state after the last observation is not known.
        """
        last_sample = int(self.get_value("last_processed_at") or end)
        rows = self._db.execute(
            "SELECT started_at,ended_at,start_known,has_gaps FROM outages "
            "WHERE started_at < ? AND (ended_at IS NULL OR ended_at > ?)", (end, start),
        ).fetchall()
        count, seconds, incomplete = 0, 0, False
        for began, finished, known, gaps in rows:
            observed_end = finished if finished is not None else min(end, last_sample)
            if observed_end < start:
                continue
            count += 1
            seconds += max(0, min(end, observed_end) - max(start, began))
            incomplete |= not known or bool(gaps)
        return count, seconds, incomplete

    # --- стан мережі ---

    def get_last_present(self) -> bool | None:
        row = self._db.execute("SELECT value FROM kv WHERE key='last_present'").fetchone()
        return None if row is None else row[0] == "1"

    def set_last_present(self, present: bool) -> None:
        self._db.execute(
            "INSERT INTO kv(key, value) VALUES('last_present', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("1" if present else "0",),
        )
        self._commit()

    def get_last_battery_soc(self) -> int | None:
        row = self._db.execute("SELECT value FROM kv WHERE key='last_battery_soc'").fetchone()
        if row is None:
            return None
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return None

    def record_battery_state(self, soc: int, messages: list[str]) -> None:
        """Атомарно зберігає SOC і ставить порогові сповіщення в чергу."""
        with self.transaction():
            self._db.execute(
                "INSERT INTO kv(key, value) VALUES('last_battery_soc', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(soc),),
            )
            self.queue_messages(messages, "battery")

    def record_transition(
        self,
        present: bool,
        event_type: str,
        soc: int | None,
        when: datetime,
        message: str,
    ) -> None:
        """Атомарно зберігає стан, подію та чергу повідомлень для підписників."""
        ts = when.isoformat(timespec="seconds")
        with self.transaction():
            self._db.execute(
                "INSERT INTO kv(key, value) VALUES('last_present', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if present else "0",),
            )
            self._db.execute(
                "INSERT INTO events(type, ts, soc) VALUES(?, ?, ?)",
                (event_type, ts, soc),
            )
            self.queue_messages([message], "grid")

    # --- підписники ---

    def add_subscriber(self, chat_id: int) -> None:
        self._db.execute("INSERT OR IGNORE INTO subscribers(chat_id) VALUES(?)", (chat_id,))
        self._commit()

    def remove_subscriber(self, chat_id: int) -> None:
        with self.transaction():
            self.reset_revisions(chat_id)
            self._db.execute("DELETE FROM kv WHERE key IN (?,?,?,?)",
                             (f"reports_{chat_id}", f"panel_{chat_id}",
                              f"auto_{chat_id}", f"settings_{chat_id}"))
            self._db.execute("DELETE FROM subscribers WHERE chat_id=?", (chat_id,))
            self._db.execute("DELETE FROM pending_notifications WHERE chat_id=?", (chat_id,))

    def subscribers(self) -> list[int]:
        return [r[0] for r in self._db.execute("SELECT chat_id FROM subscribers").fetchall()]

    # --- історія ---

    def add_event(self, event_type: str, soc: int | None, when: datetime | None = None) -> None:
        ts = (when or datetime.now(timezone.utc)).isoformat(timespec="seconds")
        self._db.execute(
            "INSERT INTO events(type, ts, soc) VALUES(?, ?, ?)",
            (event_type, ts, soc),
        )
        self._commit()

    def recent_events(self, limit: int = 10) -> list[tuple[str, str, int | None]]:
        return self._db.execute(
            "SELECT type, ts, soc FROM events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    # --- надійна доставка ---

    def pending_notifications(self, limit: int = 100) -> list[tuple[int, int, str, int]]:
        return self._db.execute(
            "SELECT id, chat_id, text, attempts FROM pending_notifications "
            "WHERE failed_at IS NULL ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()

    def mark_notification_sent(self, notification_id: int) -> None:
        self._db.execute("DELETE FROM pending_notifications WHERE id=?", (notification_id,))
        self._commit()

    def ready_notifications(self, now: int) -> list[tuple]:
        self._db.execute("DELETE FROM pending_notifications WHERE dtek_expires<=? OR revision_end<=?", (now,now))
        self._commit()
        return self._db.execute(
            """SELECT id, chat_id, text, attempts FROM pending_notifications AS n
               WHERE failed_at IS NULL AND NOT EXISTS (
                 SELECT 1 FROM pending_notifications AS earlier
                 WHERE earlier.chat_id=n.chat_id AND earlier.id<=n.id
                   AND earlier.failed_at IS NULL AND earlier.next_retry_at>?
               ) ORDER BY id LIMIT 100""", (now,)
        ).fetchall()

    def mark_notification_failed(self, notification_id: int, retry_at=0, error=None, failed_at=None):
        self._db.execute(
            "UPDATE pending_notifications SET attempts=attempts+1, next_retry_at=?, "
            "last_error=?, failed_at=? WHERE id=?",
            (retry_at, error, failed_at, notification_id),
        )
        self._commit()
