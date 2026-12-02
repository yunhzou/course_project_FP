"""SQLite persistence for allocations and their binding fields."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from allocation import Allocation, expand_blueprint
from blueprint_store import BlueprintStore, open_store
from forge_input import ForgeError


@contextmanager
def open_allocation_store(data_dir: Path) -> Iterator["AllocationStore"]:
    with open_store(data_dir) as blueprints:
        connection = blueprints.connection
        with connection:
            # Serialize the schema upgrade when multiple commands open a legacy store.
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS allocations (
                    uuid TEXT PRIMARY KEY,
                    blueprint_name BLOB NOT NULL,
                    requirement_set_index INTEGER NOT NULL,
                    binding_status TEXT NOT NULL,
                    assignment_id TEXT,
                    created_at TEXT NOT NULL,
                    tenant_id BLOB
                )
            """)
            columns = connection.execute("PRAGMA table_info(allocations)")
            if not any(column["name"] == "tenant_id" for column in columns):
                connection.execute("ALTER TABLE allocations ADD COLUMN tenant_id BLOB")
        yield AllocationStore(blueprints)


def decode_allocation(row: sqlite3.Row, include_tenant: bool) -> Allocation:
    allocation = Allocation(
        uuid=row["uuid"],
        blueprint_name=row["blueprint_name"].decode("utf-8", errors="surrogatepass"),
        requirement_set_index=row["requirement_set_index"],
        binding_status=row["binding_status"],
        assignment_id=row["assignment_id"],
        created_at=row["created_at"],
    )
    if include_tenant:
        tenant_id = row["tenant_id"]
        allocation["tenant_id"] = (
            tenant_id.decode("utf-8", errors="surrogatepass") if tenant_id is not None else None
        )
    return allocation


class AllocationStore:
    def __init__(self, blueprints: BlueprintStore):
        self.blueprints = blueprints
        self.connection = blueprints.connection

    def create(self, blueprint_name: str) -> list[Allocation]:
        with self.connection:
            # Keep the source blueprint stable until its allocation batch is committed.
            self.connection.execute("BEGIN IMMEDIATE")
            allocations = expand_blueprint(self.blueprints.get_by_name(blueprint_name))
            name_bytes = blueprint_name.encode("utf-8", errors="surrogatepass")
            self.connection.executemany("""
                INSERT INTO allocations (
                    uuid, blueprint_name, requirement_set_index, binding_status,
                    assignment_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (
                (allocation["uuid"], name_bytes, allocation["requirement_set_index"],
                 allocation["binding_status"], allocation["assignment_id"], allocation["created_at"])
                for allocation in allocations
            ))
        return allocations

    def list_allocations(
        self, assignment: str | None, status: str | None, *, include_tenant: bool = False
    ) -> list[Allocation]:
        rows = self.connection.execute("""
            SELECT * FROM allocations
            WHERE (? IS NULL OR assignment_id = ?) AND (? IS NULL OR binding_status = ?)
            ORDER BY created_at, uuid
        """, (assignment, assignment, status, status))
        return [decode_allocation(row, include_tenant) for row in rows]

    def get(self, uuid: str, *, include_tenant: bool = False) -> Allocation:
        row = self.connection.execute(
            "SELECT * FROM allocations WHERE uuid = ?", (uuid,)
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"No allocation matches identifier {uuid!r}")
        return decode_allocation(row, include_tenant)

    def bind(
        self, assignment_id: str, operations: dict[str, str], tenant_id: str | None = None
    ) -> None:
        tenant_bytes = (
            tenant_id.encode("utf-8", errors="surrogatepass") if tenant_id is not None else None
        )
        with self.connection:
            # Keep the duplicate check and updates under the same write lock.
            self.connection.execute("BEGIN IMMEDIATE")
            allocations = [self.get(uuid) for uuid in operations]

            if "add" in operations.values() and self.connection.execute("""
                SELECT 1 FROM allocations
                WHERE assignment_id = ? AND binding_status = 'bound'
                LIMIT 1
            """, (assignment_id,)).fetchone() is not None:
                raise ForgeError("duplicate_assignment", f"Assignment {assignment_id!r} already has bound allocations")

            for allocation in allocations:
                uuid = allocation["uuid"]
                adding = operations[uuid] == "add"
                if not adding and allocation["binding_status"] == "unbound" and tenant_id is None:
                    continue
                self.connection.execute("""
                    UPDATE allocations
                    SET binding_status = ?, assignment_id = ?, tenant_id = COALESCE(?, tenant_id)
                    WHERE uuid = ?
                """, ("bound" if adding else "unbound",
                      assignment_id if adding else None, tenant_bytes, uuid))

    def delete_assignment(self, assignment_id: str) -> int:
        with self.connection:
            return self.connection.execute(
                "DELETE FROM allocations WHERE assignment_id = ?", (assignment_id,)
            ).rowcount

    def delete_ids(self, ids: list[str]) -> int:
        unique_ids = dict.fromkeys(ids)
        with self.connection:
            for uuid in unique_ids:
                deleted = self.connection.execute(
                    "DELETE FROM allocations WHERE uuid = ?", (uuid,)
                )
                if deleted.rowcount == 0:
                    raise ForgeError("not_found", f"No allocation matches identifier {uuid!r}")
        return len(unique_ids)
