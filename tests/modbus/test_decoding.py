import struct

import pytest

from telemetry_agent.modbus.decoding import DecodeError, ProfileError, decode, format_value, parse_read_entry


def spec(**entry):
    return parse_read_entry({"function_code": 3, "register": 0, **entry})


def test_int16_negative_with_scale():
    assert decode(spec(type="int16", scale=0.1), [0xFF9C]) == pytest.approx(-10.0)


def test_uint16_with_offset():
    assert decode(spec(type="uint16", scale=0.1, offset=-40), [652]) == pytest.approx(25.2)


def test_int32_word_orders():
    assert decode(spec(type="int32"), [0x0001, 0x0002]) == 0x00010002
    assert decode(spec(type="int32", word_order="little"), [0x0002, 0x0001]) == 0x00010002
    assert decode(spec(type="int32"), [0xFFFF, 0xFFFE]) == -2


def test_float32_big_and_little():
    high, low = struct.unpack(">HH", struct.pack(">f", 1830.5))
    assert decode(spec(type="float32"), [high, low]) == 1830.5
    assert decode(spec(type="float32", word_order="little"), [low, high]) == 1830.5


def test_nan_is_a_decode_error():
    with pytest.raises(DecodeError):
        decode(spec(type="float32"), [0x7FC0, 0x0000])


@pytest.mark.parametrize(
    "entry",
    [
        {"function_code": 6, "register": 0, "type": "int16"},
        {"function_code": 3, "register": -1, "type": "int16"},
        {"function_code": 3, "register": 0, "type": "int8"},
        {"function_code": 3, "register": 0, "type": "int16", "words": 2},
        {"function_code": 3, "register": 0, "type": "int32", "word_order": "middle"},
        {"function_code": 3, "register": 0, "type": "int16", "scale": 0},
        {"function_code": 3, "register": 0, "type": "int16", "scale": True},
        {"function_code": 3, "register": 65535, "type": "int32"},
    ],
)
def test_invalid_entries(entry):
    with pytest.raises(ProfileError):
        parse_read_entry(entry)


@pytest.mark.parametrize(
    ("value", "text"),
    [(24.1, "24.1"), (1830.5, "1830.5"), (0.1 + 0.2, "0.3"), (100.0, "100"), (-0.0, "0"), (1.23456789, "1.2346")],
)
def test_format_value(value, text):
    assert format_value(value) == text


def test_format_value_rejects_too_large():
    with pytest.raises(DecodeError):
        format_value(1e11)
