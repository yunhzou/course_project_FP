"""Tag records and create validation."""

from typing import BinaryIO, TypedDict

from forge_input import ForgeError, read_json, required_string


class TagInput(TypedDict):
    module_uuid: str
    key: str
    value: str


class Tag(TagInput):
    uuid: str
    created_at: str


def read_tag(source: BinaryIO) -> TagInput:
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Tag input must be a JSON object")

    return TagInput(
        module_uuid=required_string(data, "module_uuid"),
        key=required_string(data, "key"),
        value=required_string(data, "value"),
    )
