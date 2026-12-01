"""Allocate Public names for client functions that share a server tool name."""

from .onec_protocol import PUBLIC_RESERVED_TOOL_NAMES


PUBLIC_AGENT_TOOL_ALIASES = {name: f"buddy_{name}" for name in PUBLIC_RESERVED_TOOL_NAMES}


def alias_base(name: str) -> str | None:
    if name in PUBLIC_AGENT_TOOL_ALIASES:
        return PUBLIC_AGENT_TOOL_ALIASES[name]
    for base in PUBLIC_AGENT_TOOL_ALIASES.values():
        if name == base or (name.startswith(base + "_") and name[len(base) + 1:].isdigit()):
            return base
    return None


def assign_tool_names(
    current: dict[str, str], declared: set[str], observed: set[str],
) -> tuple[dict[str, str], set[str]]:
    """Return Public-to-client ownership and the names first reserved by this POST."""
    owners = dict(current)
    clients = set(owners.values())
    for name in observed - owners.keys() - clients - PUBLIC_AGENT_TOOL_ALIASES.keys():
        if alias_base(name) is not None:
            owners[name] = name
    clients = set(owners.values())
    requested = {
        name: base for name in declared - clients if (base := alias_base(name)) is not None
    }
    added = set()
    for name in sorted(requested.keys() - owners.keys() - PUBLIC_AGENT_TOOL_ALIASES.keys()):
        owners[name] = name
        added.add(name)

    occupied = declared | owners.keys() | PUBLIC_AGENT_TOOL_ALIASES.keys()
    for name in sorted(requested.keys() - added):
        base = requested[name]
        wire = base
        suffix = 2
        while wire in occupied:
            wire = f"{base}_{suffix}"
            suffix += 1
        owners[wire] = name
        occupied.add(wire)
        added.add(wire)
    return owners, added


def client_tool_name(owners: dict[str, str] | None, name: str) -> str:
    return owners.get(name, name) if owners is not None else name
