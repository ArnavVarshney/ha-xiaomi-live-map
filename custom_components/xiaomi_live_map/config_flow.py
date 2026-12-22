"""UI setup: log in to Xiaomi with a QR code, pick the robot, plus optional helper entities."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from dataclasses import asdict
import logging
from typing import Any

from aiohttp import ClientSession
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_create_clientsession
import voluptuous as vol

from .cloud import CloudError, QrCode, Robot, Session, XiaomiCloud
from .const import (
    CONF_ACTIVE_ENTITY,
    CONF_ACTIVE_INTERVAL,
    CONF_IDLE_INTERVAL,
    CONF_MAP_NAME_ENTITY,
    CONF_ROBOT,
    CONF_SESSION,
    CONF_VACUUM_ENTITY,
    CONF_WATCH_INTERVAL,
    DEFAULT_ACTIVE_INTERVAL,
    DEFAULT_IDLE_INTERVAL,
    DEFAULT_WATCH_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

ENTITY_FIELDS = {
    CONF_VACUUM_ENTITY: selector.EntitySelector(selector.EntitySelectorConfig(domain="vacuum")),
    CONF_ACTIVE_ENTITY: selector.EntitySelector(
        selector.EntitySelectorConfig(domain=["binary_sensor", "input_boolean"])
    ),
    CONF_MAP_NAME_ENTITY: selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
}


def _seconds(minimum: int, maximum: int) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum, max=maximum, step=1, unit_of_measurement="s", mode=selector.NumberSelectorMode.BOX
        )
    )


def _entities_schema(current: Mapping[str, Any]) -> dict:
    return {
        vol.Optional(key, description={"suggested_value": current.get(key)}): sel for key, sel in ENTITY_FIELDS.items()
    }


class LiveMapConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._http: ClientSession | None = None
        self._cloud: XiaomiCloud | None = None
        self._code: QrCode | None = None
        self._login: asyncio.Task[Session] | None = None
        self._robots: dict[str, Robot] = {}

    @callback
    def async_remove(self) -> None:
        """The flow ended or its dialog was closed."""
        if self._login:
            self._login.cancel()
        if self._http:
            self._http.detach()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_qr()

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_qr()

    async def async_step_qr(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the QR code until the login is approved."""
        if self._login is None:
            if self._http is None:
                self._http = async_create_clientsession(self.hass, auto_cleanup=False)
            self._cloud = XiaomiCloud(self._http)
            try:
                self._code = await self._cloud.start_qr_login()
            except CloudError as err:
                _LOGGER.debug("No QR code: %s", err)
                return self.async_abort(reason="cannot_connect")
            self._login = self.hass.async_create_task(self._cloud.finish_qr_login(self._code), "Xiaomi QR login")
        assert self._code
        if self._login.done():
            return self.async_show_progress_done(next_step_id="qr_failed" if self._login.exception() else "logged_in")
        return self.async_show_progress(
            step_id="qr",
            progress_action="wait_for_login",
            description_placeholders={
                "qr_image": f"data:image/png;base64,{base64.b64encode(self._code.image).decode()}",
                "link": self._code.link,
            },
            progress_task=self._login,
        )

    async def async_step_qr_failed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Offer a new QR code."""
        if user_input is None:
            return self.async_show_form(step_id="qr_failed")
        self._login = None
        return await self.async_step_qr()

    async def async_step_logged_in(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Store the new login of a known robot, or find the robots of the account."""
        assert self._cloud
        assert self._cloud.session
        entry = self._get_reauth_entry() if self.source == SOURCE_REAUTH else None
        if entry and (session := entry.data.get(CONF_SESSION)):
            if session["user_id"] != self._cloud.session.user_id:
                return self.async_abort(reason="wrong_account")
            return self.async_update_reload_and_abort(entry, data_updates={CONF_SESSION: self._cloud.session.as_dict()})

        # A new entry, or one from version 1 that has no login yet: the robot is not known.
        try:
            robots = await self._cloud.get_robots()
        except CloudError as err:
            _LOGGER.debug("Could not list the robots: %s", err)
            return self.async_abort(reason="cannot_connect")
        if not robots:
            return self.async_abort(reason="no_robots")
        configured = {e.unique_id for e in self._async_current_entries()}
        self._robots = {r.device_id: r for r in robots if r.device_id not in configured}
        if not self._robots:
            return self.async_abort(reason="already_configured")
        return await self.async_step_robot()

    async def async_step_robot(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._cloud
        assert self._cloud.session
        entry = self._get_reauth_entry() if self.source == SOURCE_REAUTH else None
        if user_input is not None:
            robot = self._robots[user_input[CONF_ROBOT]]
            data = {CONF_SESSION: self._cloud.session.as_dict(), CONF_ROBOT: asdict(robot)}
            await self.async_set_unique_id(robot.device_id, raise_on_progress=False)
            if entry:
                return self.async_update_reload_and_abort(entry, unique_id=robot.device_id, data=data)
            self._abort_if_unique_id_configured()
            options = {k: v for k, v in user_input.items() if k != CONF_ROBOT and v}
            return self.async_create_entry(title=robot.name, data=data, options=options)

        choices = [
            selector.SelectOptionDict(value=k, label=f"{r.name} ({r.model}, {r.server})")
            for k, r in self._robots.items()
        ]
        # A version 1 entry was named after its robot.
        default = next((k for k, r in self._robots.items() if entry and r.name == entry.title), choices[0]["value"])
        schema: dict = {
            vol.Required(CONF_ROBOT, default=default): selector.SelectSelector(
                selector.SelectSelectorConfig(options=choices, mode=selector.SelectSelectorMode.DROPDOWN)
            )
        }
        if entry is None:
            schema |= _entities_schema({})
        return self.async_show_form(step_id="robot", data_schema=vol.Schema(schema))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> LiveMapOptionsFlow:
        return LiveMapOptionsFlow()


class LiveMapOptionsFlow(OptionsFlowWithReload):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={k: v for k, v in user_input.items() if v not in (None, "")})
        current = self.config_entry.options
        schema = vol.Schema(
            {
                **_entities_schema(current),
                vol.Required(
                    CONF_WATCH_INTERVAL, default=current.get(CONF_WATCH_INTERVAL, DEFAULT_WATCH_INTERVAL)
                ): _seconds(1, 60),
                vol.Required(
                    CONF_ACTIVE_INTERVAL, default=current.get(CONF_ACTIVE_INTERVAL, DEFAULT_ACTIVE_INTERVAL)
                ): _seconds(1, 300),
                vol.Required(
                    CONF_IDLE_INTERVAL, default=current.get(CONF_IDLE_INTERVAL, DEFAULT_IDLE_INTERVAL)
                ): _seconds(30, 3600),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
