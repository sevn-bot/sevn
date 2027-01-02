"""Compose the pinned upstream A2UI models with the generated sevn catalog."""

from __future__ import annotations

import json
from functools import cache
from importlib.resources import files
from typing import cast

from a2ui.core.basic_catalog import BasicCatalog
from a2ui.core.catalog.catalog import Catalog
from a2ui.core.schema.v0_9.server_to_client import ServerToClientMessage

from sevn.contracts.errors import JsonObject

type A2UIMessage = ServerToClientMessage

SEVN_CATALOG_ID = "https://sevn.bot/a2ui/catalog.json"


@cache
def catalogs() -> tuple[Catalog, Catalog]:
    basic = BasicCatalog("v0.9.1")
    bundled = files("sevn.genui").joinpath("catalog.schema.json")
    schema = cast(JsonObject, json.loads(bundled.read_text(encoding="utf-8")))
    sevn = Catalog.from_json(schema, protocol_version="v0.9")
    components = [*basic.components.values(), *sevn.components.values()]
    functions = [*basic.functions.values(), *sevn.functions.values()]
    return (
        Catalog(basic.catalog_id, "v0.9", components=components, functions=functions),
        Catalog(sevn.catalog_id, "v0.9", components=components, functions=functions),
    )
