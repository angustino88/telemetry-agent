"""Shared fixtures: a fake backend and fake Modbus devices served in the background."""

from collections.abc import Callable, Iterator

import pytest

from tests.support.fake_backend import FakeBackend
from tests.support.fake_modbus import BackgroundDevice, FakeModbusDevice, float_words


@pytest.fixture
def backend() -> Iterator[FakeBackend]:
    """A running fake backend; ``backend.url`` is its base URL."""
    fake = FakeBackend()
    fake.url = fake.start()
    yield fake
    fake.stop()


@pytest.fixture
def modbus_server() -> Iterator[Callable[[FakeModbusDevice], int]]:
    """Serve fake devices in the background for the test; returns each one's port."""
    served: list[BackgroundDevice] = []

    def serve(device: FakeModbusDevice) -> int:
        served.append(BackgroundDevice(device).start())
        return served[-1].port

    yield serve
    for item in served:
        item.stop()


@pytest.fixture
def converter_port(modbus_server: Callable[[FakeModbusDevice], int]) -> int:
    """A converter with a meter at unit 1 (1830.5 W, float32) and a probe at unit 2 (24.1 °C, 55.2 %)."""
    return modbus_server(FakeModbusDevice({1: dict(enumerate(float_words(1830.5))), 2: {0: 241, 1: 552}}))
