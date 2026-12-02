"""Validate, persist, and filter hardware units in the Forge inventory."""

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from blueprints import ForgeError

REQUIRED_TEXT_FIELDS = ("category", "manufacturer", "host")
SYSTEM_FIELDS = ("uuid", "status", "module_uuids", "created_at")


def new_unit(payload: object) -> dict[str, Any]:
    """Report all field validation errors before assigning generated values."""
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Unit input must be a JSON object")

    errors = []
    for field in REQUIRED_TEXT_FIELDS:
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            errors.append(f"{field} is required and must be a non-empty string")

    capacity = payload.get("capacity")
    if type(capacity) is not int or capacity < 0:
        errors.append("capacity is required and must be a non-negative integer")

    parent_uuid = payload.get("parent_uuid")
    if "parent_uuid" in payload and (not isinstance(parent_uuid, str) or not parent_uuid):
        errors.append("parent_uuid must be a non-empty string when provided")

    errors.extend(f"{field} is system-assigned" for field in SYSTEM_FIELDS if field in payload)
    if errors:
        raise ForgeError("validation_error", ". ".join(errors))

    return {
        "uuid": str(uuid4()),
        "category": payload["category"],
        "manufacturer": payload["manufacturer"],
        "host": payload["host"],
        "status": "active",
        "parent_uuid": parent_uuid,
        "module_uuids": [],
        "capacity": capacity,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def initialize(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS units (
            uuid BLOB PRIMARY KEY NOT NULL,
            host BLOB NOT NULL,
            category BLOB NOT NULL,
            created_at TEXT NOT NULL,
            document TEXT NOT NULL
        )
        """
    )


def create(connection: sqlite3.Connection, unit: dict[str, Any]) -> dict[str, Any]:
    if unit["parent_uuid"] is not None:
        get(connection, unit["parent_uuid"])

    # JSON preserves capacities beyond SQLite's integer range.
    connection.execute(
        "INSERT INTO units (uuid, host, category, created_at, document) VALUES (?, ?, ?, ?, ?)",
        (
            unit["uuid"].encode("ascii"),
            unit["host"].encode("utf-8", "surrogatepass"),
            unit["category"].encode("utf-8", "surrogatepass"),
            unit["created_at"],
            json.dumps(unit),
        ),
    )
    return unit


def get(connection: sqlite3.Connection, identifier: str) -> dict[str, Any]:
    row = connection.execute(
        "SELECT document FROM units WHERE uuid = ?",
        (identifier.encode("utf-8", "surrogatepass"),),
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No unit has UUID {identifier!r}")
    return json.loads(row[0])


def parse_filters(expressions: list[str]) -> list[tuple[str, str]]:
    filters = []
    for expression in expressions:
        field, separator, value = expression.partition("=")
        if not separator:
            raise ForgeError("validation_error", f"Expected field=value filter, got {expression!r}")
        filters.append((field, value))
    return filters


def matches(unit: dict[str, Any], field: str, expected: str) -> bool:
    if field not in unit:
        return False
    value = unit[field]
    if value is None:
        return expected == "null"
    return isinstance(value, (str, int)) and str(value) == expected


def list_all(
    connection: sqlite3.Connection, filters: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    rows = connection.execute("SELECT document FROM units ORDER BY host, category, created_at, uuid")
    records = (json.loads(document) for (document,) in rows)
    return [
        unit for unit in records
        if all(matches(unit, field, value) for field, value in filters)
    ]
