"""Generate JSON Schema and read/write the same typed contracts."""

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import TypeVar

from pydantic import TypeAdapter

from .cdfg import CDFG
from .device import Device
from .hyperblock import Hyperblocks
from .schedule import Schedule

T = TypeVar("T")
CONTRACTS = {"cdfg": CDFG, "device": Device, "hyperblock": Hyperblocks, "schedule": Schedule}


@lru_cache
def adapter(cls: type[T]) -> TypeAdapter[T]:
    return TypeAdapter(cls)


def serialize(data: object) -> bytes:
    codec = adapter(type(data))
    obj = codec.dump_python(data, mode="json", warnings="error")
    content = (json.dumps(obj, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    codec.validate_json(content, strict=True)
    return content


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(path: Path, cls: type[T]) -> T:
    return adapter(cls).validate_json(path.read_bytes(), strict=True)


def schema(cls: type) -> dict:
    result = adapter(cls).json_schema()

    def tighten(node):
        if isinstance(node, list):
            for child in node:
                tighten(child)
        if isinstance(node, dict):
            if "patternProperties" in node:
                node["additionalProperties"] = False
            for child in node.values():
                tighten(child)

    tighten(result)
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **result}


if __name__ == "__main__":
    for name, cls in CONTRACTS.items():
        Path(f"schemas/{name}.schema.json").write_text(json.dumps(schema(cls), indent=2) + "\n")
