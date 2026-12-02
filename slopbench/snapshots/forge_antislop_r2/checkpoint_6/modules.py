"""Module records and firmware image validation."""

import re
from typing import BinaryIO, TypedDict

from forge_input import ForgeError, read_json, required_string


IMAGE_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ModuleInput(TypedDict):
    unit_uuid: str
    component_type: str
    firmware_image: str | None


class Module(ModuleInput):
    uuid: str
    created_at: str


def validate_image(image: object) -> str:
    if not isinstance(image, str) or not IMAGE_UUID.fullmatch(image):
        raise ForgeError("invalid_image", "Firmware image must be a lowercase UUID")
    return image


def read_module(source: BinaryIO) -> ModuleInput:
    data = read_json(source)
    if not isinstance(data, dict):
        raise ForgeError("validation_error", "Module input must be a JSON object")

    unit_uuid = required_string(data, "unit_uuid")
    component_type = required_string(data, "component_type")
    image = data.get("firmware_image")
    return ModuleInput(
        unit_uuid=unit_uuid,
        component_type=component_type,
        firmware_image=validate_image(image) if image is not None else None,
    )
