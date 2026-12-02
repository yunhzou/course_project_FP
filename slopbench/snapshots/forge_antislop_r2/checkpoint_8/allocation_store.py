"""Persist allocations and apply batch changes atomically."""

import json
import sqlite3
from collections.abc import Iterable
from contextlib import nullcontext
from datetime import datetime, timezone
from uuid import uuid4

from allocations import Allocation, BindingRequest
from blueprint_store import BlueprintStore
from forge_input import ForgeError


AllocationRow = tuple[str, str, int, str, str | None, str, str | None]


def allocation_from_row(row: AllocationRow, *, include_tenant: bool = False) -> Allocation:
    uuid, encoded_name, index, status, assignment_id, created_at, encoded_tenant = row
    allocation = Allocation(
        uuid=uuid,
        blueprint_name=json.loads(encoded_name),
        requirement_set_index=index,
        binding_status=status,
        assignment_id=assignment_id,
        created_at=created_at,
    )
    if include_tenant:
        allocation["tenant_id"] = (
            json.loads(encoded_tenant) if encoded_tenant is not None else None
        )
    return allocation


class AllocationStore:
    """Store allocations in the same database as their source blueprints."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS allocations (
                uuid TEXT PRIMARY KEY,
                blueprint_name TEXT NOT NULL,
                requirement_set_index INTEGER NOT NULL,
                binding_status TEXT NOT NULL,
                assignment_id TEXT,
                created_at TEXT NOT NULL,
                tenant_id TEXT
            )
            """
        )
        has_tenant = "SELECT 1 FROM pragma_table_info('allocations') WHERE name = 'tenant_id'"
        if self.connection.execute(has_tenant).fetchone() is None:
            with nullcontext() if self.connection.in_transaction else self.connection:
                if not self.connection.in_transaction:
                    self.connection.execute("BEGIN IMMEDIATE")
                # Another process may have migrated while this connection waited for the lock.
                if self.connection.execute(has_tenant).fetchone() is None:
                    self.connection.execute("ALTER TABLE allocations ADD COLUMN tenant_id TEXT")

    def create(self, blueprint_name: str) -> list[Allocation]:
        blueprints = BlueprintStore(self.connection)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            blueprint = blueprints.get_by_name(blueprint_name)
            created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            encoded_name = json.dumps(blueprint_name)
            rows = []
            for index, requirement in enumerate(blueprint["requirement_sets"]):
                count = 2 if "category=TYPE_A" in requirement.get("capabilities", []) else 1
                rows.extend(
                    (str(uuid4()), encoded_name, index, "unbound", None, created_at, None)
                    for _ in range(count)
                )
            self.connection.executemany(
                """
                INSERT INTO allocations (
                    uuid, blueprint_name, requirement_set_index,
                    binding_status, assignment_id, created_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return [allocation_from_row(row) for row in rows]

    def list_all(
        self,
        *,
        assignment: str | None = None,
        status: str | None = None,
        include_tenant: bool = False,
    ) -> list[Allocation]:
        query = """
            SELECT uuid, blueprint_name, requirement_set_index,
                   binding_status, assignment_id, created_at, tenant_id FROM allocations
        """
        conditions = []
        values = []
        if assignment is not None:
            conditions.append("assignment_id = ?")
            values.append(assignment)
        if status is not None:
            conditions.append("binding_status = ?")
            values.append(status)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY created_at, uuid"
        return [
            allocation_from_row(row, include_tenant=include_tenant)
            for row in self.connection.execute(query, values)
        ]

    def get(self, uuid: str, *, include_tenant: bool = False) -> Allocation:
        row = self.connection.execute(
            """
            SELECT uuid, blueprint_name, requirement_set_index,
                   binding_status, assignment_id, created_at, tenant_id
            FROM allocations WHERE uuid = ?
            """,
            (uuid,),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Allocation UUID not found: {uuid!r}")
        return allocation_from_row(row, include_tenant=include_tenant)

    def bind(self, request: BindingRequest) -> None:
        assignment_id = request["assignment_id"]
        operations = request["allocations"]
        tenant = json.dumps(request["tenant_id"]) if "tenant_id" in request else None
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._require_ids(operations)
            if "add" in operations.values() and self.connection.execute(
                """
                SELECT 1 FROM allocations
                WHERE assignment_id = ? AND binding_status = 'bound' LIMIT 1
                """,
                (assignment_id,),
            ).fetchone() is not None:
                raise ForgeError(
                    "duplicate_assignment",
                    f"Assignment already has bound allocations: {assignment_id!r}",
                )

            bindings = {
                "add": {"status": "bound", "assignment": assignment_id},
                "remove": {"status": "unbound", "assignment": None},
            }
            self.connection.executemany(
                """
                UPDATE allocations
                SET binding_status = :status,
                    assignment_id = :assignment,
                    tenant_id = COALESCE(:tenant, tenant_id)
                WHERE uuid = :uuid
                  AND (binding_status IS NOT :status OR assignment_id IS NOT :assignment
                       OR (:tenant IS NOT NULL AND tenant_id IS NOT :tenant))
                """,
                (
                    {**bindings[operation], "uuid": uuid, "tenant": tenant}
                    for uuid, operation in operations.items()
                ),
            )

    def delete_assignment(self, assignment_id: str) -> int:
        with self.connection:
            return self.connection.execute(
                "DELETE FROM allocations WHERE assignment_id = ?", (assignment_id,)
            ).rowcount

    def delete_ids(self, uuids: list[str]) -> int:
        unique_ids = dict.fromkeys(uuids)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self._require_ids(unique_ids)
            return self.connection.executemany(
                "DELETE FROM allocations WHERE uuid = ?", ((uuid,) for uuid in unique_ids)
            ).rowcount

    def _require_ids(self, uuids: Iterable[str]) -> None:
        for uuid in uuids:
            if self.connection.execute(
                "SELECT 1 FROM allocations WHERE uuid = ?", (uuid,)
            ).fetchone() is None:
                raise ForgeError("not_found", f"Allocation UUID not found: {uuid!r}")
