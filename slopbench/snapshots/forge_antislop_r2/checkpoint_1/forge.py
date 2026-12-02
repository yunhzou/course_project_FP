"""Command-line entry point for Forge."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from blueprint_store import BlueprintStore, open_database
from blueprints import ForgeError, read_blueprint


class ForgeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ForgeError("validation_error", message)


def parse_arguments() -> argparse.Namespace:
    parser = ForgeParser(description="Manage cluster resource blueprints.")
    parser.add_argument("--data-dir", required=True, type=Path)
    resources = parser.add_subparsers(dest="resource", required=True)
    blueprint = resources.add_parser("blueprint")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create", help="Create a blueprint from JSON on stdin.")
    commands.add_parser("list", help="List all blueprints.")
    commands.add_parser("get", help="Get a blueprint by UUID.").add_argument("uuid")
    delete = commands.add_parser("delete", help="Delete blueprints by UUID or names.")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("uuid", nargs="?")
    target.add_argument("--names", help="Comma-separated blueprint names.")
    return parser.parse_args()


def main() -> int:
    try:
        args = parse_arguments()
        data = read_blueprint(sys.stdin.buffer) if args.command == "create" else None
        with closing(open_database(args.data_dir)) as connection:
            store = BlueprintStore(connection)
            if data is not None:
                result = store.create(data)
            elif args.command == "list":
                result = store.list_all()
            elif args.command == "get":
                result = store.get(args.uuid)
            else:
                count = (
                    store.delete_names(args.names.split(","))
                    if args.names is not None
                    else store.delete(args.uuid)
                )
                result = {"deleted": count}
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": str(error)}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({"error": "validation_error", "detail": str(error)}))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    # The blueprint format places no upper bound on resource counts.
    sys.set_int_max_str_digits(0)
    sys.exit(main())
