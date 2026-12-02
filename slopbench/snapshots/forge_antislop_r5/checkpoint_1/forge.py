"""Command-line interface for Forge (Python 3.11+)."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from blueprint import ForgeError, read_blueprint
from blueprint_store import open_store


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> None:
        raise ForgeError("validation_error", message)


def parse_args() -> argparse.Namespace:
    parser = ArgumentParser(description="Manage hardware requirement blueprints.")
    parser.add_argument("--data-dir", type=Path, required=True)

    resources = parser.add_subparsers(required=True)
    blueprint = resources.add_parser("blueprint")
    commands = blueprint.add_subparsers(dest="command", required=True)
    commands.add_parser("create")
    commands.add_parser("list")
    commands.add_parser("get").add_argument("uuid")

    delete = commands.add_parser("delete")
    target = delete.add_mutually_exclusive_group(required=True)
    target.add_argument("uuid", nargs="?")
    target.add_argument("--names")
    return parser.parse_args()


def run_command(args: argparse.Namespace):
    if args.command == "create":
        name, requirement_sets = read_blueprint(sys.stdin.buffer)
        with open_store(args.data_dir) as store:
            return store.create(name, requirement_sets)

    with open_store(args.data_dir) as store:
        match args.command:
            case "list":
                return store.list_blueprints()
            case "get":
                return store.get(args.uuid)
            case "delete":
                if args.names is not None:
                    return {"deleted": store.delete_names(args.names.split(","))}
                store.delete(args.uuid)
                return {"deleted": 1}


def main() -> int:
    # The blueprint format places no digit limit on resource counts.
    sys.set_int_max_str_digits(0)
    try:
        result = run_command(parse_args())
    except ForgeError as error:
        print(json.dumps({"error": error.category, "detail": error.detail}))
        return 1
    except (OSError, sqlite3.Error) as error:
        print(json.dumps({
            "error": "validation_error",
            "detail": f"Unable to complete the operation ({error})",
        }))
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
