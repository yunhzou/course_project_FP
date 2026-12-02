"""Persist hardware modules and their metadata tags."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from forge_errors import ForgeError
from forge_store import _connect


def _encode(value: str) -> bytes:
    # As with units, store UTF-8 bytes to preserve every JSON string and its sort order.
    return value.encode("utf-8", errors="surrogatepass")


def _record(row: sqlite3.Row) -> dict[str, str | None]:
    return {
        field: value.decode("utf-8", errors="surrogatepass") if isinstance(value, bytes) else value
        for field, value in zip(row.keys(), row)
    }


def _require_module(db: sqlite3.Connection, identifier: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM modules WHERE uuid = ?", (_encode(identifier),)).fetchone()
    if row is None:
        raise ForgeError("not_found", f"Module not found: {identifier}")
    return row


class ModuleStore:
    """Manage modules, their parent unit memberships, and their firmware images."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def create(
        self, unit_uuid: str, component_type: str, firmware_image: str | None
    ) -> dict[str, str | None]:
        identifier = str(uuid4())
        unit_key = _encode(unit_uuid)
        with _connect(self.data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            unit = db.execute("SELECT module_uuids FROM units WHERE uuid = ?", (unit_key,)).fetchone()
            if unit is None:
                raise ForgeError("not_found", f"Unit not found: {unit_uuid}")

            row = db.execute(
                """
                INSERT INTO modules (uuid, unit_uuid, component_type, firmware_image, created_at)
                VALUES (?, ?, ?, ?, ?) RETURNING *
                """,
                (
                    _encode(identifier),
                    unit_key,
                    _encode(component_type),
                    firmware_image,
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                ),
            ).fetchone()
            module_uuids = sorted([*json.loads(unit["module_uuids"]), identifier])
            db.execute(
                "UPDATE units SET module_uuids = ? WHERE uuid = ?", (json.dumps(module_uuids), unit_key)
            )
            return _record(row)

    def list_modules(self, filters: list[tuple[str, str]]) -> list[dict[str, str | None]]:
        with _connect(self.data_dir) as db:
            rows = db.execute("SELECT * FROM modules ORDER BY unit_uuid, created_at, uuid")
            modules = []
            for row in rows:
                module = _record(row)
                filter_values = {
                    field: "null" if value is None else value for field, value in module.items()
                }
                if all(filter_values.get(field) == value for field, value in filters):
                    modules.append(module)
            return modules

    def get(self, identifier: str) -> dict[str, str | None]:
        with _connect(self.data_dir) as db:
            return _record(_require_module(db, identifier))

    def flash(self, identifier: str, image: str) -> dict[str, str | None]:
        """Look up the image and update the module in the same transaction."""
        with _connect(self.data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            module = _require_module(db, identifier)
            if db.execute(
                "SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)
            ).fetchone() is None:
                raise ForgeError("flash_failed", f"Firmware image not found: {image}")

            row = db.execute(
                "UPDATE modules SET firmware_image = ? WHERE uuid = ? RETURNING *",
                (image, module["uuid"]),
            ).fetchone()
            return _record(row)


class TagStore:
    """Create, query, and delete case-sensitive module tags."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def create(self, module_uuid: str, key: str, value: str) -> dict[str, str | None]:
        with _connect(self.data_dir) as db:
            db.execute("BEGIN IMMEDIATE")
            module = _require_module(db, module_uuid)
            row = db.execute(
                """
                INSERT INTO tags (uuid, module_uuid, key, value, created_at)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT (module_uuid, key) DO NOTHING
                RETURNING *
                """,
                (
                    _encode(str(uuid4())),
                    module["uuid"],
                    _encode(key),
                    _encode(value),
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                ),
            ).fetchone()
            if row is None:
                raise ForgeError("conflict", f"Tag key already exists on module {module_uuid}: {key}")
            return _record(row)

    def list_tags(self, module: str | None, key: str | None) -> list[dict[str, str | None]]:
        with _connect(self.data_dir) as db:
            rows = db.execute(
                """
                SELECT * FROM tags
                WHERE (:module IS NULL OR module_uuid = :module)
                  AND (:key IS NULL OR key = :key)
                ORDER BY module_uuid, key, uuid
                """,
                {
                    "module": _encode(module) if module is not None else None,
                    "key": _encode(key) if key is not None else None,
                },
            )
            return [_record(row) for row in rows]

    def get(self, identifier: str) -> dict[str, str | None]:
        with _connect(self.data_dir) as db:
            row = db.execute("SELECT * FROM tags WHERE uuid = ?", (_encode(identifier),)).fetchone()
            if row is None:
                raise ForgeError("not_found", f"Tag not found: {identifier}")
            return _record(row)

    def delete(self, identifier: str) -> int:
        with _connect(self.data_dir) as db:
            deleted = db.execute("DELETE FROM tags WHERE uuid = ?", (_encode(identifier),))
            if deleted.rowcount == 0:
                raise ForgeError("not_found", f"Tag not found: {identifier}")
            return deleted.rowcount
