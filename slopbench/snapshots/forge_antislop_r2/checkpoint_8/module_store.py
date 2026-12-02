"""SQLite persistence for modules and atomic firmware changes."""

import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from forge_input import ForgeError, matches_filter
from modules import Module, ModuleInput
from unit_store import UnitStore


class ModuleStore:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS modules (
                uuid TEXT PRIMARY KEY,
                document TEXT NOT NULL
            )
            """
        )

    def create(self, data: ModuleInput) -> Module:
        units = UnitStore(self.connection)
        module = Module(
            **data,
            uuid=str(uuid4()),
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            units.add_module(module["unit_uuid"], module["uuid"])
            self.connection.execute(
                "INSERT INTO modules (uuid, document) VALUES (?, ?)",
                (module["uuid"], json.dumps(module)),
            )
        return module

    def list_all(self, filters: list[tuple[str, str]]) -> list[Module]:
        rows = self.connection.execute("SELECT document FROM modules")
        modules = (json.loads(document) for (document,) in rows)
        return sorted(
            (
                module for module in modules
                if all(matches_filter(module, field, value) for field, value in filters)
            ),
            key=lambda module: (module["unit_uuid"], module["created_at"], module["uuid"]),
        )

    def get(self, uuid: str) -> Module:
        row = None
        if uuid.isascii():
            row = self.connection.execute(
                "SELECT document FROM modules WHERE uuid = ?", (uuid,)
            ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Module UUID not found: {uuid!r}")
        return json.loads(row[0])

    def flash(self, uuid: str, image: str) -> Module:
        """Check that the validated image is still loaded before applying it."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            module = self.get(uuid)
            if self.connection.execute(
                "SELECT 1 FROM modules WHERE json_extract(document, '$.firmware_image') = ? LIMIT 1",
                (image,),
            ).fetchone() is None:
                raise ForgeError("flash_failed", f"Firmware image not found: {image!r}")

            module["firmware_image"] = image
            self.connection.execute(
                "UPDATE modules SET document = ? WHERE uuid = ?", (json.dumps(module), uuid)
            )
        return module
