"""Measurements from a final Naparnik event and API-specific usage fields."""

from typing import Any


_COUNTERS = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens")


def read_measurement(event: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    usage = event.get("usage")
    if isinstance(usage, dict):
        counts = {
            name: value for name in _COUNTERS
            if type(value := usage.get(name)) is int and 0 <= value < 2**63
        }
        if counts:
            result["usage"] = counts
    details = event.get("details")
    window = details.get("max_context_length") if isinstance(details, dict) else None
    if type(window) is int and 0 < window < 2**63:
        result["max_context_length"] = window
    return result


def resolved_usage(measured: dict[str, int], estimated_input: int, estimated_output: int) -> dict[str, int]:
    cached = measured.get("cached_tokens")
    reasoning = measured.get("reasoning_tokens")
    input_tokens = measured.get("prompt_tokens", max(estimated_input, cached or 0))
    output_tokens = measured.get("completion_tokens", max(estimated_output, reasoning or 0))
    usage = {
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": measured.get("total_tokens", input_tokens + output_tokens),
    }
    if cached is not None and cached <= input_tokens:
        usage["cached_tokens"] = cached
    if reasoning is not None and reasoning <= output_tokens:
        usage["reasoning_tokens"] = reasoning
    return usage


def openai_usage(measured: dict[str, int], estimated_input: int, estimated_output: int) -> dict[str, Any]:
    usage = resolved_usage(measured, estimated_input, estimated_output)
    if (cached := usage.pop("cached_tokens", None)) is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached}
    if (reasoning := usage.pop("reasoning_tokens", None)) is not None:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return usage
