"""A tool's names as a scripted model may see them (plan 0085 D12).

Once ``sevn.runtime.tool_names`` exists, ``resolve_model`` wraps every model, the test override
included, so a scripted model sees provider-safe aliases instead of dotted names. Tests that read
tool names inside a scripted model compare against both forms.
"""

from __future__ import annotations


def provider_view(name: str) -> set[str]:
    """``name`` and, once D12 is implemented, its provider alias."""
    try:
        from sevn.runtime.tool_names import provider_name
    except ImportError:
        return {name}
    return {name, provider_name(name)}
