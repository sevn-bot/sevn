"""Validate complete surface snapshots against the host catalog."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import cast

from a2ui.core.exceptions import A2uiError
from a2ui.core.processing.message_processor import MessageProcessor, MessageProcessorOptions
from a2ui.core.schema.v0_9.server_to_client import (
    A2uiMessageListWrapper,
    CreateSurfaceMessage,
    DeleteSurfaceMessage,
    UpdateComponentsMessage,
    UpdateDataModelMessage,
)
from a2ui.core.validation import STRICT_VALIDATION
from pydantic import ValidationError

from sevn.contracts.errors import JsonObject, JsonValue
from sevn.genui.catalog import A2UIMessage, catalogs
from sevn.genui.errors import SurfaceError
from sevn.log import redact_string

_MAX_COMPONENTS = 200
_MAX_SNAPSHOT_BYTES = 512 * 1024


@dataclass(frozen=True, slots=True)
class ValidatedSurface:
    updates: list[JsonObject]
    snapshot: list[JsonObject]
    closed: bool


def validate_surface(
    surface_id: str,
    existing: list[JsonObject],
    updates: list[JsonObject],
) -> ValidatedSurface:
    if not updates:
        raise SurfaceError("invalid_ui", "messages must contain at least one operation")
    snapshot = existing + updates
    encoded = json.dumps(snapshot, ensure_ascii=False)
    if contains_credentials(cast(list[JsonValue], snapshot)):
        raise SurfaceError("invalid_ui", "surface messages must not contain credentials")
    if len(encoded.encode()) > _MAX_SNAPSHOT_BYTES:
        raise SurfaceError("invalid_ui", "messages exceed the 512 KiB surface limit")
    try:
        operations = A2uiMessageListWrapper.model_validate({"messages": snapshot}).messages
    except ValidationError as exc:
        paths = {".".join(map(str, err["loc"])) for err in exc.errors(include_input=False)}
        raise SurfaceError("invalid_ui", redact_string(", ".join(sorted(paths)))) from None
    processor = MessageProcessor(
        list(catalogs()), options=MessageProcessorOptions(validation_config=STRICT_VALIDATION)
    )
    components: set[str] = set()
    closed = True
    for index, operation in enumerate(operations):
        prefix = f"messages.{index}"
        closed = _check_operation(operation, surface_id, components, closed, prefix)
        try:
            processor.process_messages(
                [
                    cast(
                        JsonObject,
                        operation.model_dump(by_alias=True, exclude_none=True, mode="json"),
                    )
                ]
            )
        except A2uiError as exc:
            paths = ", ".join(detail.path for detail in exc.details) or "components"
            raise SurfaceError("invalid_ui", redact_string(f"{prefix}.{paths}: {exc}")) from None
    return ValidatedSurface(updates, snapshot, closed)


def contains_credentials(value: JsonValue) -> bool:
    if isinstance(value, str):
        return redact_string(value) != value
    if isinstance(value, list):
        return any(contains_credentials(item) for item in value)
    if isinstance(value, dict):
        return any(
            contains_credentials(key) or contains_credentials(item) for key, item in value.items()
        )
    return False


def _check_operation(
    operation: A2UIMessage, surface_id: str, components: set[str], closed: bool, path: str
) -> bool:
    if isinstance(operation, CreateSurfaceMessage):
        value = operation.create_surface
        if not closed:
            raise SurfaceError("invalid_ui", f"{path}.createSurface: surface already exists")
        if value.send_data_model:
            raise SurfaceError("invalid_ui", f"{path}.createSurface.sendDataModel is unsupported")
        components.clear()
    elif isinstance(operation, UpdateComponentsMessage):
        value = operation.update_components
        for index, item in enumerate(value.components):
            component_id = item.get("id")
            if not isinstance(component_id, str) or not component_id:
                raise SurfaceError("invalid_ui", f"{path}.updateComponents.components.{index}.id")
            components.add(component_id)
        if len(components) > _MAX_COMPONENTS:
            raise SurfaceError("invalid_ui", f"{path}.updateComponents.components: at most 200")
    elif isinstance(operation, UpdateDataModelMessage):
        value = operation.update_data_model
    else:
        value = operation.delete_surface
    if value.surface_id != surface_id:
        raise SurfaceError("invalid_ui", f"{path}.surfaceId must match surface_id")
    if not isinstance(operation, CreateSurfaceMessage) and closed:
        raise SurfaceError("invalid_ui", f"{path}: createSurface must come first")
    return isinstance(operation, DeleteSurfaceMessage)
