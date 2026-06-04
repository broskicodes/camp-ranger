from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


def default_store_path() -> Path:
    base = Path(os.environ.get("CAMP_RANGER_HOME", Path.home() / ".camp_ranger"))
    return base / "camp_ranger.sqlite"


@dataclass(frozen=True)
class SavedSearch:
    search_id: int
    name: str
    start_date: date
    end_date: date
    nights: int
    selection: list[dict[str, Any]]


@dataclass(frozen=True)
class AvailabilityState:
    key: str
    details: dict[str, Any]


class CampRangerStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_store_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def initialize(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                create table if not exists grid_cache (
                    facility_id integer not null,
                    chunk_start text not null,
                    payload text not null,
                    fetched_at text not null,
                    primary key (facility_id, chunk_start)
                )
                """
            )
            conn.execute(
                """
                create table if not exists saved_searches (
                    id integer primary key autoincrement,
                    name text not null unique,
                    start_date text not null,
                    end_date text not null,
                    nights integer not null,
                    selection_json text not null,
                    updated_at text not null
                )
                """
            )
            conn.execute(
                """
                create table if not exists availability_state (
                    monitor_name text not null,
                    availability_key text not null,
                    details_json text not null,
                    present integer not null,
                    first_seen_at text not null,
                    last_seen_at text not null,
                    last_missing_at text,
                    primary key (monitor_name, availability_key)
                )
                """
            )

    def get_grid(self, facility_id: int, chunk_start: date) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                select payload
                from grid_cache
                where facility_id = ? and chunk_start = ?
                """,
                (facility_id, chunk_start.isoformat()),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["payload"])

    def put_grid(
        self,
        facility_id: int,
        chunk_start: date,
        payload: dict[str, Any],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                insert into grid_cache (facility_id, chunk_start, payload, fetched_at)
                values (?, ?, ?, ?)
                on conflict(facility_id, chunk_start) do update set
                    payload = excluded.payload,
                    fetched_at = excluded.fetched_at
                """,
                (
                    facility_id,
                    chunk_start.isoformat(),
                    json.dumps(payload),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def save_search(
        self,
        name: str,
        start_date: date,
        end_date: date,
        nights: int,
        selection: list[dict[str, Any]],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                insert into saved_searches
                    (name, start_date, end_date, nights, selection_json, updated_at)
                values (?, ?, ?, ?, ?, ?)
                on conflict(name) do update set
                    start_date = excluded.start_date,
                    end_date = excluded.end_date,
                    nights = excluded.nights,
                    selection_json = excluded.selection_json,
                    updated_at = excluded.updated_at
                """,
                (
                    name,
                    start_date.isoformat(),
                    end_date.isoformat(),
                    nights,
                    json.dumps(selection),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def list_searches(self) -> list[SavedSearch]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                select id, name, start_date, end_date, nights, selection_json
                from saved_searches
                order by lower(name)
                """
            ).fetchall()
        return [
            SavedSearch(
                search_id=int(row["id"]),
                name=str(row["name"]),
                start_date=date.fromisoformat(row["start_date"]),
                end_date=date.fromisoformat(row["end_date"]),
                nights=int(row["nights"]),
                selection=json.loads(row["selection_json"]),
            )
            for row in rows
        ]

    def get_search(self, search_id: int) -> SavedSearch | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                select id, name, start_date, end_date, nights, selection_json
                from saved_searches
                where id = ?
                """,
                (search_id,),
            ).fetchone()
        if row is None:
            return None
        return SavedSearch(
            search_id=int(row["id"]),
            name=str(row["name"]),
            start_date=date.fromisoformat(row["start_date"]),
            end_date=date.fromisoformat(row["end_date"]),
            nights=int(row["nights"]),
            selection=json.loads(row["selection_json"]),
        )

    def get_present_availability(self, monitor_name: str) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                select availability_key, details_json
                from availability_state
                where monitor_name = ? and present = 1
                """,
                (monitor_name,),
            ).fetchall()
        return {
            str(row["availability_key"]): json.loads(row["details_json"])
            for row in rows
        }

    def replace_present_availability(
        self,
        monitor_name: str,
        observed: dict[str, dict[str, Any]],
    ) -> list[AvailabilityState]:
        previous = self.get_present_availability(monitor_name)
        now = datetime.now(timezone.utc).isoformat()
        new_keys = sorted(set(observed) - set(previous))
        missing_keys = sorted(set(previous) - set(observed))

        with self._connect() as conn:
            for key, details in observed.items():
                existing = conn.execute(
                    """
                    select first_seen_at
                    from availability_state
                    where monitor_name = ? and availability_key = ?
                    """,
                    (monitor_name, key),
                ).fetchone()
                first_seen_at = existing["first_seen_at"] if existing else now
                conn.execute(
                    """
                    insert into availability_state
                        (monitor_name, availability_key, details_json, present,
                         first_seen_at, last_seen_at, last_missing_at)
                    values (?, ?, ?, 1, ?, ?, null)
                    on conflict(monitor_name, availability_key) do update set
                        details_json = excluded.details_json,
                        present = 1,
                        last_seen_at = excluded.last_seen_at,
                        last_missing_at = null
                    """,
                    (
                        monitor_name,
                        key,
                        json.dumps(details),
                        first_seen_at,
                        now,
                    ),
                )
            for key in missing_keys:
                conn.execute(
                    """
                    update availability_state
                    set present = 0, last_missing_at = ?
                    where monitor_name = ? and availability_key = ?
                    """,
                    (now, monitor_name, key),
                )

        return [
            AvailabilityState(key=key, details=observed[key])
            for key in new_keys
        ]

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn
