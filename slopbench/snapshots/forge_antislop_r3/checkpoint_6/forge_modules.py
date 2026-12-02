"""Persist Forge modules and update their firmware images."""

import sqlite3
from uuid import uuid4

from forge_errors import ForgeError
from forge_store import utc_timestamp
from forge_units import UnitStore, matches_filter
from forge_validation import validate_image


MODULE_SCHEMA = """
CREATE TABLE IF NOT EXISTS modules (
    uuid TEXT PRIMARY KEY,
    unit_uuid TEXT NOT NULL,
    component_type BLOB NOT NULL,
    firmware_image TEXT,
    created_at TEXT NOT NULL
)
"""
MODULE_COLUMNS = "uuid, unit_uuid, component_type, firmware_image, created_at"
ModuleRecord = dict[str, str | None]


def module_record(row: tuple[str, str, bytes, str | None, str]) -> ModuleRecord:
    uuid, unit_uuid, component_type, firmware_image, created_at = row
    return {
        "uuid": uuid,
        "unit_uuid": unit_uuid,
        "component_type": component_type.decode("utf-8", errors="surrogatepass"),
        "firmware_image": firmware_image,
        "created_at": created_at,
    }


class ModuleStore:
    """Read and mutate modules through an open SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.execute(MODULE_SCHEMA)

    def create(
        self, unit_uuid: str, component_type: str, firmware_image: str | None
    ) -> ModuleRecord:
        units = UnitStore(self.connection)
        row = (
            str(uuid4()),
            unit_uuid,
            component_type.encode("utf-8", errors="surrogatepass"),
            firmware_image,
            utc_timestamp(),
        )
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            units.add_module(unit_uuid, row[0])
            self.connection.execute(
                f"INSERT INTO modules ({MODULE_COLUMNS}) VALUES (?, ?, ?, ?, ?)", row
            )
        return module_record(row)

    def list_all(self, filters: list[tuple[str, str]]) -> list[ModuleRecord]:
        rows = self.connection.execute(
            f"SELECT {MODULE_COLUMNS} FROM modules ORDER BY unit_uuid, created_at, uuid"
        )
        return [
            module for module in map(module_record, rows)
            if all(matches_filter(module, *item) for item in filters)
        ]

    def get(self, identifier: str) -> ModuleRecord:
        row = self.connection.execute(
            f"SELECT {MODULE_COLUMNS} FROM modules WHERE uuid = CAST(? AS TEXT)",
            (identifier.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Module not found: {identifier}")
        return module_record(row)

    def flash(self, identifier: str, image: str) -> ModuleRecord:
        """Check image availability and flash under the same write lock."""
        validate_image(image)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            module = self.get(identifier)
            known_image = self.connection.execute(
                "SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)
            ).fetchone()
            if known_image is None:
                raise ForgeError("flash_failed", f"Firmware image not found: {image}")
            self.connection.execute(
                "UPDATE modules SET firmware_image = ? WHERE uuid = ?", (image, module["uuid"])
            )
            module["firmware_image"] = image
        return module
