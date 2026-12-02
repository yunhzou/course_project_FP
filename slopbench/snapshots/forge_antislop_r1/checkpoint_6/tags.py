"""Manage case-sensitive metadata attached to modules."""

import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

import modules
from blueprints import ForgeError


def initialize(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS tags (
            uuid BLOB PRIMARY KEY NOT NULL,
            module_uuid BLOB NOT NULL,
            key BLOB NOT NULL,
            document TEXT NOT NULL,
            UNIQUE (module_uuid, key)
        )
        """
    )


def create(connection: sqlite3.Connection, payload: object) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise ForgeError("validation_error", "Tag input must be a JSON object")

    for field in ("module_uuid", "key", "value"):
        value = payload.get(field)
        if not isinstance(value, str) or not value:
            raise ForgeError("validation_error", f"{field} must be a non-empty string")

    module_uuid = payload["module_uuid"]
    key = payload["key"]
    modules.get(connection, module_uuid)
    tag = {
        "uuid": str(uuid4()),
        "module_uuid": module_uuid,
        "key": key,
        "value": payload["value"],
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    cursor = connection.execute(
        """
        INSERT INTO tags (uuid, module_uuid, key, document)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(module_uuid, key) DO NOTHING
        """,
        (
            tag["uuid"].encode("ascii"),
            module_uuid.encode("ascii"),
            key.encode("utf-8", "surrogatepass"),
            json.dumps(tag),
        ),
    )
    if not cursor.rowcount:
        raise ForgeError("conflict", f"Module {module_uuid!r} already has tag key {key!r}")
    return tag


def list_all(
    connection: sqlite3.Connection, module_uuid: str | None, key: str | None
) -> list[dict[str, str]]:
    rows = connection.execute(
        """
        SELECT document FROM tags
        WHERE (:module IS NULL OR module_uuid = :module) AND (:key IS NULL OR key = :key)
        ORDER BY module_uuid, key, uuid
        """,
        {
            "module": module_uuid.encode("utf-8", "surrogatepass") if module_uuid is not None else None,
            "key": key.encode("utf-8", "surrogatepass") if key is not None else None,
        },
    )
    return [json.loads(document) for (document,) in rows]


def get(connection: sqlite3.Connection, identifier: str) -> dict[str, str]:
    row = connection.execute(
        "SELECT document FROM tags WHERE uuid = ?", (identifier.encode("utf-8", "surrogatepass"),)
    ).fetchone()
    if row is None:
        raise ForgeError("not_found", f"No tag has UUID {identifier!r}")
    return json.loads(row[0])


def delete(connection: sqlite3.Connection, identifier: str) -> dict[str, int]:
    cursor = connection.execute(
        "DELETE FROM tags WHERE uuid = ?", (identifier.encode("utf-8", "surrogatepass"),)
    )
    if not cursor.rowcount:
        raise ForgeError("not_found", f"No tag has UUID {identifier!r}")
    return {"deleted": cursor.rowcount}
