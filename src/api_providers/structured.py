"""Strict, local validation of completed model output, plus a dependency-free JSON helper."""
import json
import math
import re
from dataclasses import dataclass
from typing import Any
from .types import AIError

_FENCE = re.compile(r"\A```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t]*\Z", re.DOTALL | re.IGNORECASE)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _constant(value):
    raise ValueError("nonfinite number")


def _float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite number")
    return number


@dataclass(frozen=True)
class OutputPolicy:
    mode: str = "disabled"
    schema: Any = None
    allow_fences: bool = False

    def validator(self):
        if self.mode not in ("disabled", "json", "schema") or type(self.allow_fences) is not bool:
            raise AIError("Invalid structured output policy.", "configuration")
        if self.mode != "schema":
            if self.schema is not None:
                raise AIError("A schema requires schema validation mode.", "configuration")
            return None
        if not isinstance(self.schema, (dict, bool)):
            raise AIError("Supply a JSON Schema object or boolean.", "configuration")
        from jsonschema import Draft202012Validator
        from referencing import Registry
        from jsonschema.exceptions import SchemaError
        try:
            Draft202012Validator.check_schema(self.schema)
            # A registry without a retrieval callback prevents remote reference fetching.
            return Draft202012Validator(self.schema, registry=Registry())
        except (SchemaError, ValueError, TypeError, RecursionError) as exc:
            raise AIError("Invalid JSON Schema.", "configuration") from exc

    def parse(self, text):
        validator = self.validator()
        if self.mode == "disabled":
            return None
        if not isinstance(text, str):
            raise AIError("Structured response must be text.", "output_validation")
        try:
            source = text.strip()
            if self.allow_fences:
                match = _FENCE.fullmatch(source)
                if match:
                    source = match.group(1)
            value = json.loads(source, object_pairs_hook=_pairs,
                               parse_constant=_constant, parse_float=_float)
        except (ValueError, RecursionError, OverflowError) as exc:
            raise AIError("Response is not strict JSON.", "output_validation") from exc
        if validator is not None:
            try:
                invalid = next(validator.iter_errors(value), None)
            except Exception as exc:
                raise AIError("JSON Schema could not be evaluated; external references are not fetched.", "output_validation") from exc
            if invalid is not None:
                raise AIError("Response does not satisfy the configured JSON Schema.", "output_validation")
        return value


def parse_json_response(response, *, required=(), expected_type=dict):
    """Parse a response object or raw text; enforce top-level type and required keys.

    This is deliberately not JSON Schema validation. Hosts needing schema
    validation can install a separate validator.
    """
    text = response.text if hasattr(response, "text") else response
    if not isinstance(text, str):
        raise AIError("Structured response must be text.", "validation")
    try:
        value = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise AIError("Model response is not valid JSON.", "validation") from exc
    if not isinstance(value, expected_type):
        raise AIError("Model response has an unexpected JSON type.", "validation")
    if required:
        if not isinstance(value, dict):
            raise AIError("Required keys need a JSON object.", "validation")
        missing = [key for key in required if key not in value]
        if missing:
            raise AIError("Model response is missing required keys: " + ", ".join(missing), "validation")
    return value
