"""Device-profile read maps: which registers hold a metric and how to turn them into metric units.

Mirrors the backend validator (Lab Mango ``validate_modbus_read_map``) so a map the server accepts decodes
the same way here: ``{function_code: 3|4, register, words, type, word_order: big|little, scale, offset}``.
Bytes within a register are always big-endian (Modbus); ``word_order`` orders the 16-bit words of 32-bit types.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any

REGISTER_TYPES = {"int16": 1, "uint16": 1, "int32": 2, "uint32": 2, "float32": 2}
_STRUCT = {"int16": ">h", "uint16": ">H", "int32": ">i", "uint32": ">I", "float32": ">f"}

# Backend wire limits (``TelemetryReadingSerializer.value``: DecimalField max_digits=14, decimal_places=4).
VALUE_QUANTUM = Decimal("0.0001")
VALUE_LIMIT = Decimal("1e10")


class ProfileError(ValueError):
    """A read map entry cannot be used."""


class DecodeError(ValueError):
    """Registers did not decode to a finite value that fits the wire format."""


@dataclass(frozen=True, slots=True)
class RegisterRead:
    function_code: int
    register: int
    type: str
    word_order: str = "big"
    scale: float = 1.0
    offset: float = 0.0

    @property
    def words(self) -> int:
        return REGISTER_TYPES[self.type]

    @property
    def request_key(self) -> tuple[int, int, int]:
        return (self.function_code, self.register, self.words)


def parse_read_entry(entry: Any) -> RegisterRead:
    if not isinstance(entry, dict):
        raise ProfileError("Read map entry must be an object.")
    function_code = entry.get("function_code")
    if function_code not in (3, 4):
        raise ProfileError("function_code must be 3 or 4.")
    register = entry.get("register")
    if not isinstance(register, int) or isinstance(register, bool) or not 0 <= register <= 65535:
        raise ProfileError("register must be an integer 0-65535.")
    register_type = entry.get("type")
    if register_type not in REGISTER_TYPES:
        raise ProfileError(f"type must be one of {sorted(REGISTER_TYPES)}.")
    if entry.get("words", REGISTER_TYPES[register_type]) != REGISTER_TYPES[register_type]:
        raise ProfileError(f"{register_type} uses {REGISTER_TYPES[register_type]} word(s).")
    if register + REGISTER_TYPES[register_type] > 65536:
        raise ProfileError("register range exceeds 65535.")
    word_order = entry.get("word_order", "big")
    if word_order not in ("big", "little"):
        raise ProfileError("word_order must be big or little.")
    numbers = {}
    for name, default in (("scale", 1), ("offset", 0)):
        value = entry.get(name, default)
        if not isinstance(value, int | float) or isinstance(value, bool) or not math.isfinite(value):
            raise ProfileError(f"{name} must be a number.")
        numbers[name] = float(value)
    if numbers["scale"] == 0:
        raise ProfileError("scale must not be zero.")
    return RegisterRead(function_code, register, register_type, word_order, numbers["scale"], numbers["offset"])


def decode(spec: RegisterRead, registers: list[int]) -> float:
    if len(registers) != spec.words:
        raise DecodeError(f"{spec.type} needs {spec.words} register(s), got {len(registers)}.")
    words = registers if spec.word_order == "big" else list(reversed(registers))
    raw_bytes = b"".join(struct.pack(">H", word & 0xFFFF) for word in words)
    (raw,) = struct.unpack(_STRUCT[spec.type], raw_bytes)
    value = float(raw) * spec.scale + spec.offset
    if not math.isfinite(value):
        raise DecodeError("Decoded value is not a finite number.")
    return value


def format_value(value: float) -> str:
    """Decimal text with at most 4 decimal places and no exponent, as the backend accepts."""
    try:
        quantized = Decimal(repr(value)).quantize(VALUE_QUANTUM, rounding=ROUND_HALF_EVEN)
    except InvalidOperation as error:
        raise DecodeError("Value cannot be represented.") from error
    if abs(quantized) >= VALUE_LIMIT:
        raise DecodeError("Value exceeds the wire format (10 integer digits).")
    text = format(quantized.normalize(), "f")
    return "0" if text in ("-0", "") else text
