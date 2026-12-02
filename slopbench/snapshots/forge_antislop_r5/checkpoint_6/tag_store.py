"""SQLite persistence for module metadata tags."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from forge_input import ForgeError
from module_store import ModuleStore, open_module_store
from tag import Tag, TagInput


@contextmanager
def open_tag_store(data_dir: Path) -> Iterator["TagStore"]:
    with open_module_store(data_dir) as modules:
        modules.connection.execute("""
            CREATE TABLE IF NOT EXISTS tags (
                uuid TEXT PRIMARY KEY,
                module_uuid TEXT NOT NULL REFERENCES modules(uuid),
                key BLOB NOT NULL,
                value BLOB NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (module_uuid, key)
            )
        """)
        yield TagStore(modules)


def decode_tag(row: sqlite3.Row) -> Tag:
    return Tag(
        uuid=row["uuid"],
        module_uuid=row["module_uuid"],
        key=row["key"].decode("utf-8", errors="surrogatepass"),
        value=row["value"].decode("utf-8", errors="surrogatepass"),
        created_at=row["created_at"],
    )


class TagStore:
    def __init__(self, modules: ModuleStore):
        self.modules = modules
        self.connection = modules.connection

    def create(self, fields: TagInput) -> Tag:
        tag = Tag(
            **fields,
            uuid=str(uuid4()),
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        with self.connection:
            self.modules.get(tag["module_uuid"])
            inserted = self.connection.execute("""
                INSERT INTO tags (uuid, module_uuid, key, value, created_at)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(module_uuid, key) DO NOTHING
            """, (
                tag["uuid"],
                tag["module_uuid"],
                tag["key"].encode("utf-8", errors="surrogatepass"),
                tag["value"].encode("utf-8", errors="surrogatepass"),
                tag["created_at"],
            ))
            if inserted.rowcount == 0:
                raise ForgeError(
                    "conflict", f"Module {tag['module_uuid']!r} already has tag {tag['key']!r}"
                )
        return tag

    def list_tags(self, module_uuid: str | None, key: str | None) -> list[Tag]:
        module_bytes = (
            module_uuid.encode("utf-8", errors="surrogatepass") if module_uuid is not None else None
        )
        key_bytes = key.encode("utf-8", errors="surrogatepass") if key is not None else None
        rows = self.connection.execute("""
            SELECT * FROM tags
            WHERE (? IS NULL OR module_uuid = CAST(? AS TEXT)) AND (? IS NULL OR key = ?)
            ORDER BY module_uuid, key, uuid
        """, (module_bytes, module_bytes, key_bytes, key_bytes))
        return [decode_tag(row) for row in rows]

    def get(self, uuid: str) -> Tag:
        row = self.connection.execute(
            "SELECT * FROM tags WHERE uuid = CAST(? AS TEXT)",
            (uuid.encode("utf-8", errors="surrogatepass"),),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"No tag matches identifier {uuid!r}")
        return decode_tag(row)

    def delete(self, uuid: str) -> None:
        with self.connection:
            deleted = self.connection.execute(
                "DELETE FROM tags WHERE uuid = CAST(? AS TEXT)",
                (uuid.encode("utf-8", errors="surrogatepass"),),
            )
            if deleted.rowcount == 0:
                raise ForgeError("not_found", f"No tag matches identifier {uuid!r}")
