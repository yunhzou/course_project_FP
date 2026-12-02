"""SQLite persistence and uniqueness enforcement for module tags."""

import json
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from forge_input import ForgeError
from module_store import ModuleStore
from tags import Tag, TagInput


class TagStore:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tags (
                uuid TEXT PRIMARY KEY,
                module_uuid TEXT NOT NULL,
                key TEXT NOT NULL,
                document TEXT NOT NULL,
                UNIQUE (module_uuid, key)
            )
            """
        )

    def create(self, data: TagInput) -> Tag:
        ModuleStore(self.connection).get(data["module_uuid"])
        tag = Tag(
            **data,
            uuid=str(uuid4()),
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        with self.connection:
            # JSON encoding lets the unique index store every valid input string.
            inserted = self.connection.execute(
                """
                INSERT INTO tags (uuid, module_uuid, key, document) VALUES (?, ?, ?, ?)
                ON CONFLICT(module_uuid, key) DO NOTHING
                """,
                (tag["uuid"], tag["module_uuid"], json.dumps(tag["key"]), json.dumps(tag)),
            ).rowcount
            if not inserted:
                raise ForgeError(
                    "conflict",
                    f"Tag key {tag['key']!r} already exists on module {tag['module_uuid']!r}",
                )
        return tag

    def list_all(self, *, module_uuid: str | None = None, key: str | None = None) -> list[Tag]:
        tags = (
            json.loads(document)
            for (document,) in self.connection.execute("SELECT document FROM tags")
        )
        return sorted(
            (
                tag for tag in tags
                if (module_uuid is None or tag["module_uuid"] == module_uuid)
                and (key is None or tag["key"] == key)
            ),
            key=lambda tag: (tag["module_uuid"], tag["key"], tag["uuid"]),
        )

    def get(self, uuid: str) -> Tag:
        row = None
        if uuid.isascii():
            row = self.connection.execute(
                "SELECT document FROM tags WHERE uuid = ?", (uuid,)
            ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Tag UUID not found: {uuid!r}")
        return json.loads(row[0])

    def delete(self, uuid: str) -> int:
        with self.connection:
            count = (
                self.connection.execute("DELETE FROM tags WHERE uuid = ?", (uuid,)).rowcount
                if uuid.isascii()
                else 0
            )
        if not count:
            raise ForgeError("not_found", f"Tag UUID not found: {uuid!r}")
        return count
