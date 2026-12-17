"""From a model's text to a checked answer: JSON object, then the prompt's output contract. Nothing is inferred."""
from __future__ import annotations

import json
import re
from typing import Any

from pydantic import ValidationError

from app.services.llm.errors import LLMResponseError, LLMSchemaError

# One schema-correction retry per request; a second contract failure is final.
MAX_SCHEMA_CORRECTIONS = 1


def unwrap(contract: Any, data: Any) -> Any:
    """An answer wrapped in one outer key ({"fit_analysis": {...}}, often the prompt's marker echoed back) is its
    inner object — only when the whole answer fails the contract and that inner object passes it on its own.
    Nothing is inferred. Anything else is returned unchanged."""
    from app.prompts.contracts import SIGNAL_FIELDS

    if contract is None or not isinstance(data, dict):
        return data
    keys = [k for k in data if k not in SIGNAL_FIELDS]
    if len(keys) != 1 or keys[0] in contract.model_fields or not isinstance(data[keys[0]], dict):
        return data
    inner = data[keys[0]]
    try:
        contract.model_validate({k: v for k, v in inner.items() if k not in SIGNAL_FIELDS})
    except ValidationError:
        return data
    return inner


def check_contract(contract: Any, data: dict[str, Any]) -> Any:
    """The answer as the contract's model. Escalation signals are routing hints, not part of any result."""
    from app.prompts.contracts import SIGNAL_FIELDS, diagnose

    try:
        return contract.model_validate({k: v for k, v in data.items() if k not in SIGNAL_FIELDS})
    except ValidationError as exc:
        reason, looks_like = diagnose(contract, data)
        problems = [f"{'.'.join(str(p) for p in error['loc']) or 'result'}: {error['msg']}"
                    for error in exc.errors()[:6]]
        raise LLMSchemaError(contract.__name__, reason, problems, looks_like) from exc


def correction_note(contract: Any, error: LLMResponseError) -> str:
    """Appended to the user message for the one retry (wording in app.prompts.common.schema_correction)."""
    from app.prompts.common import schema_correction

    return schema_correction(getattr(contract, "__name__", "the requested"),
                             getattr(error, "problems", None) or [str(error)[:300]])


def extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise LLMResponseError("Model did not return JSON")
        try:
            value = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise LLMResponseError("Model returned malformed JSON") from exc
    if not isinstance(value, dict):
        raise LLMResponseError(f"Model returned a JSON {type(value).__name__}, not an object")
    return value
