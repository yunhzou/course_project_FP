"""Persist metadata tags attached to Forge modules."""

import sqlite3
from uuid import uuid4

from forge_errors import ForgeError
from forge_modules import ModuleStore
from forge_store import utc_timestamp


TAG_SCHEMA = """
CREATE TABLE IF NOT EXISTS tags (
    uuid TEXT PRIMARY KEY,
    module_uuid TEXT NOT NULL,
    key BLOB NOT NULL,
    value BLOB NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (module_uuid, key)
)
"""
TAG_COLUMNS = "uuid, module_uuid, key, value, created_at"


def tag_record(row: tuple[str, str, bytes, bytes, str]) -> dict[str, str]:
    uuid, module_uuid, key, value, created_at = row
    return {
        "uuid": uuid,
        "module_uuid": module_uuid,
        "key": key.decode("utf-8", errors="surrogatepass"),
        "value": value.decode("utf-8", errors="surrogatepass"),
        "created_at": created_at,
    }


class TagStore:
    """Read and mutate tags through an open SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.execute(TAG_SCHEMA)

    def create(self, module_uuid: str, key: str, value: str) -> dict[str, str]:
        ModuleStore(self.connection).get(module_uuid)
        row = (
            str(uuid4()),
            module_uuid,
            key.encode("utf-8", errors="surrogatepass"),
            value.encode("utf-8", errors="surrogatepass"),
            utc_timestamp(),
        )
        with self.connection:
            inserted = self.connection.execute(
                f"""
                INSERT INTO tags ({TAG_COLUMNS}) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (module_uuid, key) DO NOTHING
                """,
                row,
            )
            if not inserted.rowcount:
                raise ForgeError("conflict", f"Tag key already exists on module {module_uuid}: {key!r}")
        return tag_record(row)

    def list_all(self, module_uuid: str | None, key: str | None) -> list[dict[str, str]]:
        rows = self.connection.execute(
            f"""
            SELECT {TAG_COLUMNS} FROM tags
            WHERE (:module IS NULL OR module_uuid = CAST(:module AS TEXT))
              AND (:key IS NULL OR key = :key)
            ORDER BY module_uuid, key, uuid
            """,
            {
                field: value.encode("utf-8", errors="surrogatepass") if value is not None else None
                for field, value in (("module", module_uuid), ("key", key))
            },
        )
        return [tag_record(row) for row in rows]

    def get(self, identifier: str) -> dict[str, str]:
        row = self.connection.execute(
            f"SELECT {TAG_COLUMNS} FROM tags WHERE uuid = CAST(? AS TEXT)",
            (identifier.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Tag not found: {identifier}")
        return tag_record(row)

    def delete(self, identifier: str) -> int:
        with self.connection:
            deleted = self.connection.execute(
                "DELETE FROM tags WHERE uuid = CAST(? AS TEXT)",
                (identifier.encode("utf-8", errors="surrogatepass"),),
            ).rowcount
            if not deleted:
                raise ForgeError("not_found", f"Tag not found: {identifier}")
        return deleted
