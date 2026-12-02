"""Manage unit modules and the firmware images currently loaded on them."""

import re
import sqlite3
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import units
from blueprints import ForgeError

IMAGE_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def initialize(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS modules (
            uuid BLOB PRIMARY KEY NOT NULL,
            unit_uuid TEXT NOT NULL,
            component_type BLOB NOT NULL,
            firmware_image TEXT,
            created_at TEXT NOT NULL
        )
        """
    )


def validate_image(image: object) -> str:
    if not isinstance(image, str) or IMAGE_UUID.fullmatch(image) is None:
        raise ForgeError("invalid_image", "Firmware image must be a lowercase UUID")
    return image


def create(connection: sqlite3.Connection, payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Module input must be a JSON object")

    unit_uuid = payload.get("unit_uuid")
    if not isinstance(unit_uuid, str) or not unit_uuid:
        raise ForgeError("validation_error", "unit_uuid must be a non-empty string")
    component_type = payload.get("component_type")
    if not isinstance(component_type, str) or not component_type:
        raise ForgeError("validation_error", "component_type must be a non-empty string")

    image = payload.get("firmware_image")
    if image is not None:
        image = validate_image(image)

    # Lock before reading the parent so concurrent writes cannot lose a module UUID.
    connection.execute("BEGIN IMMEDIATE")
    unit = units.get(connection, unit_uuid)
    module_uuid = str(uuid4())
    module = {
        "uuid": module_uuid,
        "unit_uuid": unit_uuid,
        "component_type": component_type,
        "firmware_image": image,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    connection.execute(
        """
        INSERT INTO modules (uuid, unit_uuid, component_type, firmware_image, created_at)
        VALUES (:uuid, :unit_uuid, :component_type, :firmware_image, :created_at)
        """,
        {
            **module,
            "uuid": module_uuid.encode("ascii"),
            "component_type": component_type.encode("utf-8", "surrogatepass"),
        },
    )
    unit["module_uuids"].append(module_uuid)
    unit["module_uuids"].sort()
    units.save(connection, unit)
    return module


def decode_row(row: sqlite3.Row) -> dict[str, Any]:
    module = dict(row)
    module["uuid"] = module["uuid"].decode("ascii")
    module["component_type"] = module["component_type"].decode("utf-8", "surrogatepass")
    return module


def list_all(
    connection: sqlite3.Connection, filters: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute("SELECT * FROM modules ORDER BY unit_uuid, created_at, uuid")
    records = (decode_row(row) for row in rows)
    return [
        module for module in records
        if all(units.matches(module, field, value) for field, value in filters)
    ]


def get(connection: sqlite3.Connection, identifier: str) -> dict[str, Any]:
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        "SELECT * FROM modules WHERE uuid = ?", (identifier.encode("utf-8", "surrogatepass"),)
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No module has UUID {identifier!r}")
    return decode_row(row)


def flash(connection: sqlite3.Connection, identifier: str, image: str) -> dict[str, Any]:
    """Check the target and current image availability within the flash transaction."""
    image = validate_image(image)
    connection.execute("BEGIN IMMEDIATE")
    module = get(connection, identifier)
    if connection.execute(
        "SELECT 1 FROM modules WHERE firmware_image = ? LIMIT 1", (image,)
    ).fetchone() is None:
        raise ForgeError("flash_failed", f"No module has firmware image {image!r}")

    connection.execute(
        "UPDATE modules SET firmware_image = ? WHERE uuid = ?",
        (image, identifier.encode("utf-8", "surrogatepass")),
    )
    module["firmware_image"] = image
    return module
