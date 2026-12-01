"""Resolve the external MCP tools selected for a Public chat turn."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from enum import IntEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

import anyio
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for
from pydantic import (
    AnyHttpUrl, BaseModel, ConfigDict, Field, SecretStr, StrictBool, StringConstraints, field_validator,
)
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012, specification_with

from ..chat_custom_tools import (
    INSTRUCTION_CARRIER_NAME,
    MCP_FIND_MAPPING_TOOL_NAME,
    MCP_MAPPING_TOOL_NAME,
    PUBLIC_INSTRUCTION_CARRIER_NAME,
    McpRequestError,
    McpToolSnapshot,
    bearer_value,
    build_upstream_mcp_tool,
    list_mcp_tools,
    redact_mcp_secret,
    safe_mcp_tool,
)
from ..config import Settings
from ..onec_models import ApiError
from ..request_trace import offer_client_json

logger = logging.getLogger(__name__)
_NONEMPTY = Annotated[str, StringConstraints(min_length=1)]
_RESERVED = {
    INSTRUCTION_CARRIER_NAME, PUBLIC_INSTRUCTION_CARRIER_NAME,
    MCP_MAPPING_TOOL_NAME, MCP_FIND_MAPPING_TOOL_NAME, "NoCall", "TaskResult",
    "Task", "TodoWrite", "FindRelated_in_Project", "FindSimilar_in_Project", "GetObject_in_Project",
}


class ChatMcpToolConfig(BaseModel):
    name: str
    enabled: bool = True


class ChatMcpServerConfig(BaseModel):
    id: str
    name: str
    url: str
    enabled: bool = True
    tools: list[ChatMcpToolConfig] = Field(default_factory=list)
    bearer_token: SecretStr | None = None


class ChatMcpConfig(BaseModel):
    servers: list[ChatMcpServerConfig] = Field(default_factory=list)


class ActiveMcpMapping(BaseModel):
    server_id: str
    tool_name: str


class McpListToolsRequest(BaseModel):
    servers: list[ChatMcpServerConfig] = Field(default_factory=list)
    preset_ids: list[str] = Field(default_factory=list)


def offer_mcp_client_json(raw: object, servers: list[ChatMcpServerConfig]) -> None:
    offer_client_json(raw, secrets=(bearer_value(server.bearer_token) for server in servers))


class McpPresetOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool | None = None
    tools: dict[str, StrictBool] = Field(default_factory=dict)

    @field_validator("enabled")
    @classmethod
    def _explicit_enabled(cls, value: bool | None) -> bool:
        if value is None:
            raise ValueError("Preset enabled must be a boolean")
        return value


class _Preset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: _NONEMPTY
    name: _NONEMPTY
    url: AnyHttpUrl
    bearer_token: SecretStr | None = None
    tools: list[_NONEMPTY]
    enabled_by_default: StrictBool = False

    @field_validator("tools")
    @classmethod
    def _unique_tools(cls, tools: list[str]) -> list[str]:
        if len(tools) != len(set(tools)):
            raise ValueError("Duplicate preset tool name")
        return tools


class _PresetFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    servers: list[_Preset]


def mcp_presets_enabled(settings: Settings) -> bool:
    return settings.ONEC_AI_API_MODE == "public" and settings.CHAT_MCP_PRESETS_ENABLED


@lru_cache(maxsize=8)
def _read_presets(path: str, *, optional: bool = False) -> tuple[_Preset, ...]:
    try:
        servers = _PresetFile.model_validate_json(Path(path).read_bytes()).servers
        if len(servers) != len({server.id for server in servers}):
            raise ValueError("Duplicate preset server ID")
        if any(redact_mcp_secret(server.id, server.bearer_token) != server.id for server in servers):
            raise ValueError("Credential used in a preset ID")
        return tuple(servers)
    except (OSError, ValueError) as error:
        if optional and isinstance(error, FileNotFoundError):
            # A missing default file can be added while the gateway is running.
            raise
        # Raw JSON and validation inputs can contain credentials.
        logger.error("Не удалось загрузить конфигурацию преднастроенных MCP.")
        return ()


def _presets(settings: Settings) -> tuple[_Preset, ...]:
    if not mcp_presets_enabled(settings):
        return ()
    if settings.CHAT_MCP_PRESETS_FILE:
        return _read_presets(settings.CHAT_MCP_PRESETS_FILE)
    try:
        default_path = Path.cwd() / "config" / "mcp-presets.json"
        return _read_presets(str(default_path), optional=True)
    except FileNotFoundError:
        return ()


def _preset_tools(server: _Preset) -> tuple[str, ...]:
    return tuple(name for name in server.tools if redact_mcp_secret(name, server.bearer_token) == name)


def preset_descriptors(settings: Settings) -> list[dict[str, Any]]:
    return [
        {
            "id": server.id,
            "name": redact_mcp_secret(server.name, server.bearer_token),
            "tools": list(_preset_tools(server)),
            "enabled_by_default": server.enabled_by_default,
        }
        for server in _presets(settings)
    ]


@dataclass(frozen=True)
class _Target:
    source: str
    id: str
    name: str
    url: str
    secret: SecretStr | None = field(repr=False)
    allowed: tuple[str, ...] | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.source, self.id


def _personal_target(server: ChatMcpServerConfig) -> _Target:
    return _Target(
        "personal", server.id, redact_mcp_secret(server.name or server.id, server.bearer_token),
        server.url, server.bearer_token,
    )


def _preset_target(server: _Preset) -> _Target:
    return _Target(
        "preset", server.id, redact_mcp_secret(server.name, server.bearer_token),
        str(server.url), server.bearer_token, _preset_tools(server),
    )


def _personal_servers(servers: list[ChatMcpServerConfig], settings: Settings) -> list[ChatMcpServerConfig]:
    if not settings.CHAT_CUSTOM_MCP_ENABLED:
        return []
    limited = servers[:settings.CHAT_CUSTOM_MCP_MAX_SERVERS]
    if len(limited) != len({server.id for server in limited}):
        raise ApiError("Повторяется идентификатор MCP-сервера.", 422, {"upstream_error_type": "validation"})
    return limited


@dataclass
class _Catalog:
    tools: dict[str, dict[str, Any]] = field(default_factory=dict)
    error: str | None = None
    loaded: bool = False


class _ObjectMatch(IntEnum):
    NEVER = 0
    POSSIBLE = 1
    ALWAYS = 2


def _allows_object_arguments(schema: dict[str, Any], validator) -> bool:
    metaschema = validator.META_SCHEMA
    dialect = specification_with(metaschema.get("$id") or metaschema["id"], default=DRAFT202012)
    legacy_ref = dialect.name in {"draft-03", "draft-04", "draft-06", "draft-07"}
    modeled = {"$ref", "type", "const", "enum", "not", "allOf", "anyOf", "oneOf"}

    def match(node: Any, resolver, ancestors: frozenset[int]) -> _ObjectMatch:
        if node is True:
            return _ObjectMatch.ALWAYS
        if node is False:
            return _ObjectMatch.NEVER
        if not isinstance(node, dict) or id(node) in ancestors:
            return _ObjectMatch.POSSIBLE
        ancestors = ancestors | {id(node)}
        outcomes = []

        if "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str):
                return _ObjectMatch.NEVER
            try:
                resolved = resolver.lookup(ref)
                reference = match(resolved.contents, resolved.resolver, ancestors)
            except Unresolvable:
                reference = _ObjectMatch.NEVER if ref.startswith("#") else _ObjectMatch.POSSIBLE
            if legacy_ref:
                return reference
            outcomes.append(reference)

        types = node.get("type", "object")
        if isinstance(types, str):
            types = [types]
        if isinstance(types, list) and all(isinstance(item, str) for item in types):
            accepts_type = "object" in types or (dialect.name == "draft-03" and "any" in types)
            if not accepts_type:
                return _ObjectMatch.NEVER
        else:
            outcomes.append(_ObjectMatch.POSSIBLE)

        if "const" in node and "const" in validator.VALIDATORS:
            outcomes.append(_ObjectMatch.POSSIBLE if isinstance(node["const"], dict) else _ObjectMatch.NEVER)
        if "enum" in node:
            contains_object = any(isinstance(value, dict) for value in node["enum"])
            outcomes.append(_ObjectMatch.POSSIBLE if contains_object else _ObjectMatch.NEVER)

        def child_match(child: Any) -> _ObjectMatch:
            return match(child, resolver.in_subresource(dialect.create_resource(child)), ancestors)

        if "not" in node and "not" in validator.VALIDATORS:
            negated = child_match(node["not"])
            if negated is _ObjectMatch.ALWAYS:
                return _ObjectMatch.NEVER
            if negated is _ObjectMatch.POSSIBLE:
                outcomes.append(negated)
        if "allOf" in node and "allOf" in validator.VALIDATORS:
            outcomes.extend(child_match(child) for child in node["allOf"])
        if "anyOf" in node and "anyOf" in validator.VALIDATORS:
            outcomes.append(max(child_match(child) for child in node["anyOf"]))
        if "oneOf" in node and "oneOf" in validator.VALIDATORS:
            branches = [child_match(child) for child in node["oneOf"]]
            possible = [branch for branch in branches if branch is not _ObjectMatch.NEVER]
            if not possible or possible.count(_ObjectMatch.ALWAYS) > 1:
                return _ObjectMatch.NEVER
            outcomes.append(possible[0] if len(possible) == 1 else _ObjectMatch.POSSIBLE)

        # Assertions such as required or dependentSchemas depend on the object.
        if any(key in validator.VALIDATORS and key not in modeled for key in node):
            outcomes.append(_ObjectMatch.POSSIBLE)
        return min(outcomes, default=_ObjectMatch.ALWAYS)

    # The empty registry resolves resources in the tool's schema without networking.
    resolver = Registry().resolver_with_root(dialect.create_resource(schema))
    return match(schema, resolver, frozenset()) is not _ObjectMatch.NEVER


def _is_tool_schema(schema: Any) -> bool:
    if not isinstance(schema, dict) or not isinstance(schema.get("$schema", ""), str):
        return False
    try:
        validator = validator_for(schema, default=Draft202012Validator)
        validator.check_schema(schema)
        return _allows_object_arguments(schema, validator)
    except (SchemaError, RecursionError, TypeError, ValueError, AttributeError):
        return False


async def _catalog(target: _Target) -> _Catalog:
    if target.allowed == ():
        return _Catalog(loaded=True)
    raw = await list_mcp_tools(target.url, target.secret)
    names = Counter(tool["name"] for tool in raw if isinstance(tool.get("name"), str) and tool["name"])
    tools = {}
    invalid = False
    for tool in raw:
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            continue
        if target.allowed is not None and name not in target.allowed:
            continue
        safe_tool = safe_mcp_tool(tool, target.secret)
        if (
            names[name] != 1 or safe_tool is None
            or not await asyncio.to_thread(_is_tool_schema, safe_tool["inputSchema"])
        ):
            invalid = True
            continue
        tools[name] = safe_tool
    if target.allowed is not None and any(name not in tools for name in target.allowed):
        invalid = True
    return _Catalog(tools, "Часть инструментов недоступна или имеет некорректную схему." if invalid else None, loaded=True)


async def _catalogs(targets: list[_Target]) -> dict[tuple[str, str], _Catalog]:
    results: dict[tuple[str, str], _Catalog] = {}
    timeout = "Не удалось получить каталог MCP вовремя."
    limit = anyio.Semaphore(4)

    async def fetch(target: _Target) -> None:
        try:
            async with limit:
                result = await _catalog(target)
        except TimeoutError:
            result = _Catalog(error=timeout)
        except McpRequestError as error:
            result = _Catalog(error=str(error))
        except RecursionError:
            result = _Catalog(error="Внешний MCP вернул некорректный каталог инструментов.")
        results[target.key] = result

    with anyio.move_on_after(16):
        async with anyio.create_task_group() as group:
            for target in targets:
                group.start_soon(fetch, target)
    return {target.key: results.get(target.key, _Catalog(error=timeout)) for target in targets}


async def public_catalog(settings: Settings, body: McpListToolsRequest, *, trace_body: object = None) -> dict[str, Any]:
    manual_requested = bool(body.servers) or not body.preset_ids
    manual_allowed = manual_requested and settings.CHAT_CUSTOM_MCP_ENABLED
    presets_allowed = bool(body.preset_ids) and mcp_presets_enabled(settings)
    if not manual_allowed and not presets_allowed:
        raise ApiError("Каталог внешних MCP недоступен.", 403, {"upstream_error_type": "access_denied"})
    offer_mcp_client_json(trace_body, body.servers)

    manual = [(_personal_target(server), server.enabled) for server in _personal_servers(body.servers, settings)]
    by_id = {server.id: server for server in _presets(settings)} if presets_allowed else {}
    presets = [_preset_target(by_id[id]) for id in dict.fromkeys(body.preset_ids) if id in by_id]
    catalogs = await _catalogs([target for target, enabled in manual if enabled] + presets)

    def row(target: _Target, enabled: bool) -> dict[str, Any]:
        catalog = catalogs.get(target.key, _Catalog())
        return {
            "id": target.id, "name": target.name, "enabled": enabled, "error": catalog.error,
            "catalog_loaded": catalog.loaded,
            "tools": [{"name": tool["name"], "description": tool["description"]} for tool in catalog.tools.values()],
        }

    return {
        "servers": [row(target, enabled) for target, enabled in manual],
        "presets": [row(target, True) for target in presets],
    }


def _selection(
    settings: Settings, config: ChatMcpConfig | None,
    choices: list[ActiveMcpMapping] | None, legacy: list[ActiveMcpMapping | None],
    overrides: dict[str, McpPresetOverride],
) -> list[tuple[_Target, set[str]]]:
    selected = []
    for server in _personal_servers(config.servers if config else [], settings):
        if server.enabled:
            disabled = {tool.name for tool in server.tools if not tool.enabled} if choices is None else set()
            names = {
                choice.tool_name for choice in (legacy if choices is None else choices)
                if choice is not None and choice.server_id == server.id and choice.tool_name not in disabled
            }
            if names:
                selected.append((_personal_target(server), names))
    for preset in _presets(settings):
        override = overrides.get(preset.id, McpPresetOverride())
        enabled = preset.enabled_by_default if override.enabled is None else override.enabled
        if enabled:
            target = _preset_target(preset)
            names = {name for name in target.allowed or () if override.tools.get(name, True)}
            if names:
                selected.append((target, names))
    return selected


def _tool_snapshots(entries: list[tuple[_Target, dict[str, Any]]]) -> dict[str, McpToolSnapshot]:
    names = Counter(tool["name"] for _, tool in entries)
    original = {name for name, count in names.items() if count == 1 and name not in _RESERVED and not name.startswith("mcp__")}
    assigned = set(original)
    snapshots = {}
    for target, tool in sorted(entries, key=lambda entry: (*entry[0].key, entry[1]["name"])):
        name = tool["name"]
        alias = name
        if name not in original:
            base = "onec_mcp__" + re.sub(r"[^a-zA-Z0-9_-]", "_", f"{target.name}__{name}")[:40]
            alias = base
            identity = json.dumps([*target.key, name], ensure_ascii=False).encode()
            suffix = hashlib.sha256(identity).hexdigest()[:10]
            attempt = 0
            while alias in assigned or alias in _RESERVED:
                alias = f"{base}_{suffix}" if attempt == 0 else f"{base}_{suffix}_{attempt}"
                attempt += 1
            assigned.add(alias)
        snapshots[alias] = McpToolSnapshot(
            server_id=target.id, server_name=target.name, server_url=target.url,
            tool_name=name, upstream_name=f"{target.name} / {name}", description=tool["description"],
            input_schema=tool["inputSchema"], parameters=tool["inputSchema"],
            carrier_name=alias, bearer_token=target.secret,
        )
    return snapshots


async def prepare_public_tools(
    settings: Settings, config: ChatMcpConfig | None,
    choices: list[ActiveMcpMapping] | None, legacy: list[ActiveMcpMapping | None],
    overrides: dict[str, McpPresetOverride],
) -> tuple[list[dict[str, Any]], dict[str, McpToolSnapshot], list[str]]:
    selected = _selection(settings, config, choices, legacy, overrides)
    catalogs = await _catalogs([target for target, _ in selected])
    entries = []
    warnings = []
    for target, names in selected:
        catalog = catalogs[target.key]
        if catalog.error:
            warnings.append(f"{target.name}: {catalog.error}")
        elif not names.issubset(catalog.tools):
            warnings.append(f"{target.name}: часть выбранных инструментов отсутствует в каталоге.")
        entries.extend((target, tool) for name, tool in catalog.tools.items() if name in names)
    snapshots = _tool_snapshots(entries)
    return [build_upstream_mcp_tool(item) for item in snapshots.values()], snapshots, warnings
