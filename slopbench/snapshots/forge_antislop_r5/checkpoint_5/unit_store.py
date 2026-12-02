"""SQLite persistence for inventory units and their active capabilities."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from forge_input import ForgeError
from unit import Unit, UnitInput, matches_filter


@contextmanager
def open_unit_store(data_dir: Path) -> Iterator["UnitStore"]:
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(data_dir / "forge.sqlite3")) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with connection:
            # Serialize schema upgrades when several CLI processes open an older store.
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS units (
                    uuid TEXT PRIMARY KEY,
                    category BLOB NOT NULL,
                    manufacturer BLOB NOT NULL,
                    host BLOB NOT NULL,
                    status TEXT NOT NULL,
                    parent_uuid TEXT REFERENCES units(uuid),
                    module_uuids TEXT NOT NULL,
                    capacity TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    capabilities TEXT NOT NULL DEFAULT '[]'
                )
            """)
            columns = connection.execute("PRAGMA table_info(units)")
            if not any(column[1] == "capabilities" for column in columns):
                connection.execute("""
                    ALTER TABLE units ADD COLUMN capabilities TEXT NOT NULL DEFAULT '[]'
                """)
        connection.row_factory = sqlite3.Row
        yield UnitStore(connection)


def decode_unit(row: sqlite3.Row) -> Unit:
    capacity = int(row["capacity"])
    status = row["status"]
    return Unit(
        uuid=row["uuid"],
        category=row["category"].decode("utf-8", errors="surrogatepass"),
        manufacturer=row["manufacturer"].decode("utf-8", errors="surrogatepass"),
        host=row["host"].decode("utf-8", errors="surrogatepass"),
        status=status,
        parent_uuid=row["parent_uuid"],
        module_uuids=sorted(json.loads(row["module_uuids"])),
        capacity=capacity,
        created_at=row["created_at"],
        capabilities=json.loads(row["capabilities"]),
        reserved_capacity=capacity if status == "inactive" else 0,
    )


class UnitStore:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def create(self, fields: UnitInput) -> Unit:
        unit = Unit(
            **fields,
            uuid=str(uuid4()),
            status="active",
            module_uuids=[],
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            reserved_capacity=0,
        )
        with self.connection:
            if unit["parent_uuid"] is not None:
                self.get(unit["parent_uuid"])

            # UTF-8 bytes preserve ordering. Decimal text avoids SQLite's integer size limit.
            self.connection.execute("""
                INSERT INTO units (
                    uuid, category, manufacturer, host, status,
                    parent_uuid, module_uuids, capacity, created_at, capabilities
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                unit["uuid"],
                unit["category"].encode("utf-8", errors="surrogatepass"),
                unit["manufacturer"].encode("utf-8", errors="surrogatepass"),
                unit["host"].encode("utf-8", errors="surrogatepass"),
                unit["status"],
                unit["parent_uuid"],
                json.dumps(unit["module_uuids"]),
                str(unit["capacity"]),
                unit["created_at"],
                json.dumps(unit["capabilities"]),
            ))
        return unit

    def list_units(self, filters: list[tuple[str, str]]) -> list[Unit]:
        rows = self.connection.execute(
            "SELECT * FROM units ORDER BY host, category, created_at, uuid"
        )
        return [
            unit for unit in map(decode_unit, rows)
            if all(matches_filter(unit, key, value) for key, value in filters)
        ]

    def get(self, uuid: str) -> Unit:
        row = self.connection.execute(
            "SELECT * FROM units WHERE uuid = CAST(? AS TEXT)",
            (uuid.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"No unit matches identifier {uuid!r}")
        return decode_unit(row)

    def transition(self, uuid: str, current_status: str, target_status: str) -> Unit:
        with self.connection:
            updated = self.connection.execute("""
                UPDATE units SET status = ?
                WHERE uuid = CAST(? AS TEXT) AND status = ?
            """, (target_status, uuid.encode("utf-8", errors="surrogatepass"), current_status))
            unit = self.get(uuid)
            if updated.rowcount == 0:
                raise ForgeError(
                    "invalid_transition",
                    f"Unit {uuid!r} cannot transition from {unit['status']} to {target_status}",
                )
            return unit

    def active_capabilities(self) -> list[str]:
        rows = self.connection.execute("SELECT capabilities FROM units WHERE status = 'active'")
        return sorted({
            capability
            for row in rows
            for capability in json.loads(row["capabilities"])
        })
