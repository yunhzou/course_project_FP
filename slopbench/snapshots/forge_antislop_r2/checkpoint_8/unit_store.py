"""SQLite persistence, state transitions, and inventory queries for units."""

import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from forge_input import ForgeError, matches_filter
from units import Unit, UnitInput


def unit_from_document(document: str) -> Unit:
    """Supply the fields missing from units stored before state transitions."""
    unit = json.loads(document)
    unit.setdefault("capabilities", [])
    unit.setdefault("reserved_capacity", unit["capacity"] if unit["status"] == "inactive" else 0)
    return unit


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
            reserved_capacity=0,
        )
        with self.connection:
            self.connection.execute(
                "INSERT INTO units (uuid, document) VALUES (?, ?)",
                (unit["uuid"], json.dumps(unit)),
            )
        return unit

    def list_all(self, filters: list[tuple[str, str]]) -> list[Unit]:
        units = [
            unit
            for unit in self._iter_units()
            if all(matches_filter(unit, field, value) for field, value in filters)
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
        return unit_from_document(row[0])

    def add_module(self, unit_uuid: str, module_uuid: str) -> None:
        """Record a module in the same write transaction as its creation."""
        unit = self.get(unit_uuid)
        unit["module_uuids"].append(module_uuid)
        unit["module_uuids"].sort()
        self.connection.execute(
            "UPDATE units SET document = ? WHERE uuid = ?", (json.dumps(unit), unit_uuid)
        )

    def transition(self, uuid: str, status: Literal["active", "inactive"]) -> Unit:
        source_status = "inactive" if status == "active" else "active"
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            unit = self.get(uuid)
            if unit["status"] != source_status:
                raise ForgeError(
                    "invalid_transition", f"Unit {uuid!r} must be {source_status} to become {status}"
                )

            unit["status"] = status
            unit["reserved_capacity"] = unit["capacity"] if status == "inactive" else 0
            self.connection.execute(
                "UPDATE units SET document = ? WHERE uuid = ?", (json.dumps(unit), uuid)
            )
        return unit

    def available_capabilities(self) -> list[str]:
        """Derive the ledger from active units so shared capabilities stay available."""
        capabilities = {
            capability
            for unit in self._iter_units()
            if unit["status"] == "active"
            for capability in unit["capabilities"]
        }
        return sorted(capabilities)

    def _iter_units(self) -> Iterator[Unit]:
        for (document,) in self.connection.execute("SELECT document FROM units"):
            yield unit_from_document(document)
