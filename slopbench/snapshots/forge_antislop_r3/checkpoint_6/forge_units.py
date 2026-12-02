"""SQLite persistence, filtering, and state transitions for Forge units."""

import json
import sqlite3
from collections.abc import Iterator
from operator import itemgetter
from typing import Any, Literal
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


def read_unit_record(record: str) -> dict[str, Any]:
    """Supply field defaults for units created before state transitions were added."""
    unit = json.loads(record)
    unit.setdefault("capabilities", [])
    unit.setdefault(
        "reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0
    )
    return unit


class UnitStore:
    """Read and mutate units through an open SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.execute(UNIT_SCHEMA)

    def create(self, definition: dict[str, Any]) -> dict[str, Any]:
        unit = {
            "uuid": str(uuid4()),
            **definition,
            "capabilities": sorted(set(definition.get("capabilities", []))),
            "status": "active",
            "reserved_capacity": 0,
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
        return read_unit_record(row[0])

    def add_module(self, identifier: str, module_uuid: str) -> None:
        """Attach a module within the caller's module creation transaction."""
        unit = self.get(identifier)
        unit["module_uuids"] = sorted([*unit.get("module_uuids", []), module_uuid])
        self.connection.execute(
            "UPDATE units SET unit = ? WHERE uuid = ?", (json.dumps(unit), unit["uuid"])
        )

    def transition(self, identifier: str, status: Literal["active", "inactive"]) -> dict[str, Any]:
        """Check the current status and save the transition under one write lock."""
        required_status = "inactive" if status == "active" else "active"
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            unit = self.get(identifier)
            if unit["status"] != required_status:
                raise ForgeError(
                    "invalid_transition",
                    f"Cannot change unit {identifier} from {unit['status']} to {status}",
                )
            unit["status"] = status
            unit["reserved_capacity"] = unit["capacity"] if status == "inactive" else 0
            self.connection.execute(
                "UPDATE units SET unit = ? WHERE uuid = ?", (json.dumps(unit), unit["uuid"])
            )
        return unit

    def list_all(self, filters: list[tuple[str, str]]) -> list[dict[str, Any]]:
        return sorted(
            (
                unit for unit in self._units()
                if all(matches_filter(unit, *item) for item in filters)
            ),
            key=itemgetter("host", "category", "created_at", "uuid"),
        )

    def available_capabilities(self) -> list[str]:
        """Derive the ledger from active units so shared capabilities stay available."""
        return sorted(
            {
                capability
                for unit in self._units()
                if unit["status"] == "active"
                for capability in unit["capabilities"]
            }
        )

    def _units(self) -> Iterator[dict[str, Any]]:
        for (record,) in self.connection.execute("SELECT unit FROM units"):
            yield read_unit_record(record)
