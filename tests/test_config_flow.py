"""Config, reauth and options flows."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xiaomi_live_map.cloud import AuthError, CloudError, QrCode, Robot, Session
from custom_components.xiaomi_live_map.const import (
    CONF_ACTIVE_ENTITY,
    CONF_ROBOT,
    CONF_SESSION,
    CONF_VACUUM_ENTITY,
    CONF_WATCH_INTERVAL,
    DOMAIN,
)

from .conftest import ROBOT, SESSION, VACUUM, FakeMaps

SECOND = Robot(**{**ROBOT, "device_id": "2", "name": "Second"})


class FakeCloud:
    """Stands in for XiaomiCloud in the flow."""

    def __init__(self) -> None:
        self.session: Session | None = None
        self.new = Session.from_dict({**SESSION, "service_token": "new"})
        self.approved = asyncio.Event()
        self.login_error: Exception | None = None
        self.start_error: Exception | None = None
        self.robots = [Robot(**ROBOT), SECOND]

    async def start_qr_login(self) -> QrCode:
        if self.start_error:
            raise self.start_error
        return QrCode(b"PNG", "https://login", "https://poll")

    async def finish_qr_login(self, code: QrCode) -> Session:
        await self.approved.wait()
        if self.login_error:
            raise self.login_error
        self.session = self.new
        return self.new

    async def get_robots(self) -> list[Robot]:
        return self.robots


@pytest.fixture
async def cloud(vacuum: FakeMaps) -> Iterator[FakeCloud]:
    fake = FakeCloud()
    with patch("custom_components.xiaomi_live_map.config_flow.XiaomiCloud", return_value=fake):
        yield fake


async def _approve(hass: HomeAssistant, cloud: FakeCloud, result: Any) -> Any:
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["description_placeholders"] == {"qr_image": "data:image/png;base64,UE5H", "link": "https://login"}
    # The frontend asks again while it waits: the code must still be there.
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["description_placeholders"]["link"] == "https://login"
    cloud.approved.set()
    await hass.async_block_till_done()
    return await hass.config_entries.flow.async_configure(result["flow_id"])


async def _start(hass: HomeAssistant) -> Any:
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})


async def test_user_flow(hass: HomeAssistant, cloud: FakeCloud) -> None:
    result = await _approve(hass, cloud, await _start(hass))
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "robot")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ROBOT: ROBOT["device_id"], CONF_VACUUM_ENTITY: VACUUM}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Robot"
    assert result["data"] == {CONF_SESSION: cloud.new.as_dict(), CONF_ROBOT: ROBOT}
    assert result["options"] == {CONF_VACUUM_ENTITY: VACUUM}
    assert result["result"].unique_id == ROBOT["device_id"]
    await hass.async_block_till_done()

    # A robot that has a map is not offered again.
    cloud.approved.clear()
    cloud.robots = [Robot(**ROBOT)]
    result = await _approve(hass, cloud, await _start(hass))
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "already_configured")


async def test_no_robots(hass: HomeAssistant, cloud: FakeCloud) -> None:
    cloud.robots = []
    result = await _approve(hass, cloud, await _start(hass))
    assert result["reason"] == "no_robots"


async def test_no_qr_code(hass: HomeAssistant, cloud: FakeCloud) -> None:
    cloud.start_error = CloudError("down")
    assert (await _start(hass))["reason"] == "cannot_connect"


async def test_failed_login_offers_a_new_code(hass: HomeAssistant, cloud: FakeCloud) -> None:
    cloud.login_error = AuthError("refused")
    result = await _approve(hass, cloud, await _start(hass))
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "qr_failed")
    cloud.login_error = None
    cloud.approved.clear()
    result = await _approve(hass, cloud, await hass.config_entries.flow.async_configure(result["flow_id"], {}))
    assert result["step_id"] == "robot"


async def test_closing_the_dialog_stops_the_login(hass: HomeAssistant, cloud: FakeCloud) -> None:
    result = await _start(hass)
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert cloud.session is None


async def _reauth(hass: HomeAssistant, cloud: FakeCloud, entry: MockConfigEntry) -> Any:
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    return await _approve(hass, cloud, await hass.config_entries.flow.async_configure(result["flow_id"], {}))


async def test_reauth(hass: HomeAssistant, cloud: FakeCloud, live_entry: MockConfigEntry) -> None:
    result = await _reauth(hass, cloud, live_entry)
    assert result["reason"] == "reauth_successful"
    assert live_entry.data == {CONF_SESSION: cloud.new.as_dict(), CONF_ROBOT: ROBOT}
    await hass.async_block_till_done()


async def test_reauth_with_another_account(hass: HomeAssistant, cloud: FakeCloud, live_entry: MockConfigEntry) -> None:
    cloud.new = Session.from_dict({**SESSION, "user_id": "9"})
    assert (await _reauth(hass, cloud, live_entry))["reason"] == "wrong_account"
    assert live_entry.data[CONF_SESSION] == SESSION


async def test_login_after_migration(hass: HomeAssistant, cloud: FakeCloud) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, title="Second", version=2, unique_id=None, data={}, options={CONF_VACUUM_ENTITY: VACUUM}
    )
    entry.add_to_hass(hass)
    result = await _reauth(hass, cloud, entry)
    assert result["step_id"] == "robot"
    # The entry was named after its robot, so that one is preselected. Its entities are already set.
    assert [(str(k), k.default()) for k in result["data_schema"].schema] == [(CONF_ROBOT, "2")]
    cloud.robots = []
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ROBOT: ROBOT["device_id"]})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.unique_id == ROBOT["device_id"]
    assert entry.options == {CONF_VACUUM_ENTITY: VACUUM}
    assert entry.state is config_entries.ConfigEntryState.LOADED


async def test_options_flow(hass: HomeAssistant, live_entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(live_entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(live_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_ACTIVE_ENTITY: "binary_sensor.job", CONF_WATCH_INTERVAL: 5, "active_interval": 10, "idle_interval": 300},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    # The vacuum entity was cleared in the form, so it is gone.
    assert live_entry.options == {
        CONF_ACTIVE_ENTITY: "binary_sensor.job",
        CONF_WATCH_INTERVAL: 5,
        "active_interval": 10,
        "idle_interval": 300,
    }
    assert live_entry.runtime_data.opts[CONF_WATCH_INTERVAL] == 5
