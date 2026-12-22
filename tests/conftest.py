"""Fixtures: a configured robot whose map downloads are served from a synthetic map."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xiaomi_live_map.cloud import Robot
from custom_components.xiaomi_live_map.const import CONF_ROBOT, CONF_SESSION, CONF_VACUUM_ENTITY, DOMAIN

from .synthetic import DEVICE_ID, MODEL, encrypt, make_map

VACUUM = "vacuum.robot"
SESSION = {
    "user_id": "1000",
    "c_user_id": "c1000",
    "service_token": "SECRET-old",
    "ssecurity": "U0VDUkVULXNzZWN1cml0eQ==",
    "pass_token": "SECRET-pass",
    "client_id": "abcdef",
}
ROBOT = {"device_id": DEVICE_ID, "owner_id": "2000", "model": MODEL, "name": "Robot", "server": "cn"}


class FakeMaps:
    """Stands in for XiaomiCloud.get_map: serves whatever map the test sets."""

    def __init__(self) -> None:
        self.raw: bytes = encrypt(make_map(path_points=40))
        self.calls: list[str] = []
        self.error: Exception | None = None

    async def get_map(self, robot: Robot, map_name: str) -> bytes:
        assert robot == Robot(**ROBOT)
        self.calls.append(map_name)
        if self.error:
            raise self.error
        return self.raw

    def set_map(self, decoded: dict[str, Any]) -> None:
        self.raw = encrypt(decoded)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load integrations from custom_components."""


@pytest.fixture
def vacuum() -> Iterator[FakeMaps]:
    fake = FakeMaps()
    with patch("custom_components.xiaomi_live_map.manager.XiaomiCloud.get_map", side_effect=fake.get_map):
        yield fake


@pytest.fixture
def live_entry(hass: HomeAssistant, vacuum: FakeMaps) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Robot",
        version=2,
        unique_id=DEVICE_ID,
        data={CONF_SESSION: SESSION, CONF_ROBOT: ROBOT},
        options={CONF_VACUUM_ENTITY: VACUUM},
    )
    entry.add_to_hass(hass)
    return entry
