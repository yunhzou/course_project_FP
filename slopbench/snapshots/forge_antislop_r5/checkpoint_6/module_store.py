"""SQLite persistence for modules and their firmware images."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from forge_input import ForgeError, matches_filter
from module import Module, ModuleInput, validate_image
from unit_store import UnitStore, open_unit_store


@contextmanager
def open_module_store(data_dir: Path) -> Iterator["ModuleStore"]:
    with open_unit_store(data_dir) as units:
        units.connection.execute("""
            CREATE TABLE IF NOT EXISTS modules (
                uuid TEXT PRIMARY KEY,
                unit_uuid TEXT NOT NULL REFERENCES units(uuid),
                component_type BLOB NOT NULL,
                firmware_image TEXT,
                created_at TEXT NOT NULL
            )
        """)
        yield ModuleStore(units)


def decode_module(row: sqlite3.Row) -> Module:
    return Module(
        uuid=row["uuid"],
        unit_uuid=row["unit_uuid"],
        component_type=row["component_type"].decode("utf-8", errors="surrogatepass"),
        firmware_image=row["firmware_image"],
        created_at=row["created_at"],
    )


class ModuleStore:
    def __init__(self, units: UnitStore):
        self.units = units
        self.connection = units.connection

    def create(self, fields: ModuleInput) -> Module:
        module = Module(
            **fields,
            uuid=str(uuid4()),
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        with self.connection:
            # Serialize additions to the same unit's module list.
            self.connection.execute("BEGIN IMMEDIATE")
            unit = self.units.get(module["unit_uuid"])
            self.connection.execute("""
                INSERT INTO modules (uuid, unit_uuid, component_type, firmware_image, created_at)
                VALUES (?, ?, ?, ?, ?)
            """, (
                module["uuid"],
                unit["uuid"],
                module["component_type"].encode("utf-8", errors="surrogatepass"),
                module["firmware_image"],
                module["created_at"],
            ))
            self.connection.execute(
                "UPDATE units SET module_uuids = ? WHERE uuid = ?",
                (json.dumps(sorted([*unit["module_uuids"], module["uuid"]])), unit["uuid"]),
            )
        return module

    def list_modules(self, filters: list[tuple[str, str]]) -> list[Module]:
        rows = self.connection.execute(
            "SELECT * FROM modules ORDER BY unit_uuid, created_at, uuid"
        )
        return [
            module for module in map(decode_module, rows)
            if all(matches_filter(module, key, value) for key, value in filters)
        ]

    def get(self, uuid: str) -> Module:
        row = self.connection.execute(
            "SELECT * FROM modules WHERE uuid = CAST(? AS TEXT)",
            (uuid.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"No module matches identifier {uuid!r}")
        return decode_module(row)

    def flash(self, uuid: str, image: str) -> Module:
        validate_image(image)
        with self.connection:
            # Keep the image available between lookup and update.
            self.connection.execute("BEGIN IMMEDIATE")
            module = self.get(uuid)
            if self.connection.execute(
                "SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)
            ).fetchone() is None:
                raise ForgeError("flash_failed", f"No module has firmware image {image!r}")

            self.connection.execute(
                "UPDATE modules SET firmware_image = ? WHERE uuid = ?", (image, uuid)
            )
            module["firmware_image"] = image
        return module
