"""Persist allocations and apply batch changes atomically."""

import json
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timezone
from uuid import uuid4

from allocations import Allocation, BindingRequest
from blueprint_store import BlueprintStore
from forge_input import ForgeError


def allocation_from_row(row: tuple[str, str, int, str, str | None, str]) -> Allocation:
    uuid, encoded_name, index, status, assignment_id, created_at = row
    return Allocation(
        uuid=uuid,
        blueprint_name=json.loads(encoded_name),
        requirement_set_index=index,
        binding_status=status,
        assignment_id=assignment_id,
        created_at=created_at,
    )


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
                created_at TEXT NOT NULL
            )
            """
        )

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
                    (str(uuid4()), encoded_name, index, "unbound", None, created_at)
                    for _ in range(count)
                )
            self.connection.executemany(
                """
                INSERT INTO allocations (
                    uuid, blueprint_name, requirement_set_index,
                    binding_status, assignment_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return [allocation_from_row(row) for row in rows]

    def list_all(
        self, *, assignment: str | None = None, status: str | None = None
    ) -> list[Allocation]:
        query = """
            SELECT uuid, blueprint_name, requirement_set_index,
                   binding_status, assignment_id, created_at FROM allocations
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
        return [allocation_from_row(row) for row in self.connection.execute(query, values)]

    def get(self, uuid: str) -> Allocation:
        row = self.connection.execute(
            """
            SELECT uuid, blueprint_name, requirement_set_index,
                   binding_status, assignment_id, created_at FROM allocations WHERE uuid = ?
            """,
            (uuid,),
        ).fetchone()
        if row is None:
            raise ForgeError("not_found", f"Allocation UUID not found: {uuid!r}")
        return allocation_from_row(row)

    def bind(self, request: BindingRequest) -> None:
        assignment_id = request["assignment_id"]
        operations = request["allocations"]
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
                UPDATE allocations SET binding_status = :status, assignment_id = :assignment
                WHERE uuid = :uuid
                  AND (binding_status IS NOT :status OR assignment_id IS NOT :assignment)
                """,
                ({**bindings[operation], "uuid": uuid} for uuid, operation in operations.items()),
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
