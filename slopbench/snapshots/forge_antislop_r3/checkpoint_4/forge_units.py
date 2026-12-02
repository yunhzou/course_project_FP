"""SQLite persistence and filtering for Forge units."""

import json
import sqlite3
from operator import itemgetter
from typing import Any
from uuid import uuid4

from forge_errors import ForgeError
from forge_store import utc_timestamp


UNIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS units (
    uuid TEXT PRIMARY KEY,
    unit TEXT NOT NULL
)
"""


def matches_filter(unit: dict[str, Any], field: str, expected: str) -> bool:
    if field not in unit:
        return False
    value = unit[field]
    if value is None:
        return expected == "null"
    return isinstance(value, (str, int)) and str(value) == expected


class UnitStore:
    """Create, retrieve, and list units through an open SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.execute(UNIT_SCHEMA)

    def create(self, definition: dict[str, Any]) -> dict[str, Any]:
        unit = {
            "uuid": str(uuid4()),
            **definition,
            "status": "active",
            "module_uuids": [],
            "created_at": utc_timestamp(),
        }
        parent_uuid = unit["parent_uuid"]
        with self.connection:
            inserted = self.connection.execute(
                """
                INSERT INTO units (uuid, unit)
                SELECT :uuid, :unit
                WHERE :parent_uuid IS NULL OR EXISTS (
                    SELECT 1 FROM units WHERE uuid = CAST(:parent_uuid AS TEXT)
                )
                """,
                {
                    "uuid": unit["uuid"],
                    "unit": json.dumps(unit),
                    "parent_uuid": (
                        parent_uuid.encode("utf-8", errors="surrogatepass")
                        if parent_uuid is not None else None
                    ),
                },
            )
            if inserted.rowcount == 0:
                raise ForgeError("not_found", f"Parent unit not found: {parent_uuid}")
        return unit

    def get(self, identifier: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT unit FROM units WHERE uuid = CAST(? AS TEXT)",
            (identifier.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Unit not found: {identifier}")
        return json.loads(row[0])

    def list_all(self, filters: list[tuple[str, str]]) -> list[dict[str, Any]]:
        rows = self.connection.execute("SELECT unit FROM units")
        units = (json.loads(record) for (record,) in rows)
        return sorted(
            (unit for unit in units if all(matches_filter(unit, *item) for item in filters)),
            key=itemgetter("host", "category", "created_at", "uuid"),
        )
