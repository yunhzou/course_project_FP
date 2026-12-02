"""SQLite persistence and ordered inventory queries for units."""

import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from forge_input import ForgeError
from units import Unit, UnitInput, matches_unit_filter


class UnitStore:
    """Store units as JSON in the shared database, indexed by UUID."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS units (
                uuid TEXT PRIMARY KEY,
                document TEXT NOT NULL
            )
            """
        )

    def create(self, data: UnitInput) -> Unit:
        if data["parent_uuid"] is not None:
            self.get(data["parent_uuid"])

        unit = Unit(
            **data,
            uuid=str(uuid4()),
            status="active",
            module_uuids=[],
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        with self.connection:
            self.connection.execute(
                "INSERT INTO units (uuid, document) VALUES (?, ?)",
                (unit["uuid"], json.dumps(unit)),
            )
        return unit

    def list_all(self, filters: list[tuple[str, str]]) -> list[Unit]:
        rows = self.connection.execute("SELECT document FROM units")
        units = [
            unit
            for unit in (json.loads(document) for (document,) in rows)
            if all(matches_unit_filter(unit, field, value) for field, value in filters)
        ]
        return sorted(
            units,
            key=lambda unit: (unit["host"], unit["category"], unit["created_at"], unit["uuid"]),
        )

    def get(self, uuid: str) -> Unit:
        row = None
        if uuid.isascii():
            row = self.connection.execute(
                "SELECT document FROM units WHERE uuid = ?", (uuid,)
            ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Unit UUID not found: {uuid!r}")
        return json.loads(row[0])
