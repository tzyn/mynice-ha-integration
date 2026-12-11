"""Config flow for the Nice Garage (MyNice) integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .api import (
    NiceApiError,
    NiceAuthError,
    NiceCloud,
    NiceSessionError,
    async_check_reachable,
)
from .const import (
    CONF_DOORS,
    CONF_TOKEN,
    CONF_YIELD_INITIAL,
    CONF_YIELD_MAX,
    CONF_YIELD_RESET,
    DEFAULT_YIELD_INITIAL,
    DEFAULT_YIELD_MAX,
    DEFAULT_YIELD_RESET,
    DOMAIN,
    LOCAL_PORT,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Optional(CONF_HOST, default=""): str,
    }
)


class NoDoors(Exception):
    """Account has no garage doors."""


def _controllable(doors: list[dict]) -> list[dict]:
    return [d for d in doors if d.get("mac") and d.get("creds")]


def _norm_mac(mac: str | None) -> str:
    return (mac or "").replace(":", "").replace("-", "").lower()


async def _validate(hass, username: str, password: str) -> dict:
    """Log in and discover; return entry data or raise for the error type."""
    session = async_get_clientsession(hass)
    cloud = NiceCloud(session, username=username, password=password)
    await cloud.async_login()  # raises NiceAuthError on bad credentials
    doors = await cloud.async_discover()  # raises NiceApiError on network issues
    if not doors:
        raise NoDoors
    return {
        CONF_USERNAME: username,
        CONF_PASSWORD: password,
        CONF_TOKEN: cloud.token,
        CONF_DOORS: doors,
    }


async def _check_local(host: str, doors: list[dict]) -> None:
    """Check that the module's port is reachable. Deliberately opens no session:
    a second NHK session would kick Home Assistant's own live one."""
    await async_check_reachable(host, LOCAL_PORT)


def _local_error(err: Exception) -> str:
    if isinstance(err, NiceSessionError):
        return "local_rejected"
    return "cannot_connect_local"


class NiceGarageConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Nice Garage."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return NiceGarageOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            host = (user_input.get(CONF_HOST) or "").strip()
            await self.async_set_unique_id(username.lower())
            self._abort_if_unique_id_configured()
            try:
                data = await _validate(self.hass, username, user_input[CONF_PASSWORD])
                if host:
                    try:
                        await _check_local(host, data[CONF_DOORS])
                    except (NiceApiError, OSError, TimeoutError) as err:
                        errors["base"] = _local_error(err)
            except NiceAuthError:
                errors["base"] = "invalid_auth"
            except NoDoors:
                errors["base"] = "no_doors"
            except NiceApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error validating Nice account")
                errors["base"] = "unknown"
            else:
                if not errors:
                    if host:
                        data[CONF_HOST] = host
                    return self.async_create_entry(title=username, data=data)

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Learn the module's IP when it is seen on the network.

        Only fills in the IP of entries that already know this module's MAC and
        where the user never chose an IP (or cloud-only); it never creates an entry (a login is needed for that).
        """
        mac = _norm_mac(discovery_info.macaddress)
        for entry in self._async_current_entries():
            macs = {_norm_mac(d.get("mac")) for d in entry.data.get(CONF_DOORS, [])}
            # Fill the IP in only if the user never decided: an IP saved in the options,
            # even an empty one ("cloud only"), is the user's choice and is respected.
            undecided = CONF_HOST not in entry.options and not entry.data.get(CONF_HOST)
            if mac in macs and undecided:
                _LOGGER.info(
                    "Nice: found the module %s at %s via DHCP; using it for local control",
                    mac,
                    discovery_info.ip,
                )
                self.hass.config_entries.async_update_entry(
                    entry, options={**entry.options, CONF_HOST: discovery_info.ip}
                )
        return self.async_abort(reason="already_configured")

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when stored credentials stop working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        assert reauth_entry is not None

        if user_input is not None:
            username = reauth_entry.data[CONF_USERNAME]
            try:
                data = await _validate(self.hass, username, user_input[CONF_PASSWORD])
            except NiceAuthError:
                errors["base"] = "invalid_auth"
            except NoDoors:
                errors["base"] = "no_doors"
            except NiceApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error during reauth")
                errors["base"] = "unknown"
            else:
                # keep extras such as the local IP
                self.hass.config_entries.async_update_entry(
                    reauth_entry, data={**reauth_entry.data, **data}
                )
                await self.hass.config_entries.async_reload(reauth_entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={"username": reauth_entry.data[CONF_USERNAME]},
            errors=errors,
        )


_SECONDS = vol.All(vol.Coerce(int), vol.Range(min=5, max=3600))


class NiceGarageOptionsFlow(OptionsFlow):
    """Local IP of the Wi-Fi module and how long Home Assistant yields to the MyNice app."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.config_entry
        opts = entry.options
        current = {
            CONF_HOST: opts.get(CONF_HOST, entry.data.get(CONF_HOST, "")),
            CONF_YIELD_INITIAL: opts.get(CONF_YIELD_INITIAL, DEFAULT_YIELD_INITIAL),
            CONF_YIELD_MAX: opts.get(CONF_YIELD_MAX, DEFAULT_YIELD_MAX),
            CONF_YIELD_RESET: opts.get(CONF_YIELD_RESET, DEFAULT_YIELD_RESET),
        }
        if user_input is not None:
            host = (user_input.get(CONF_HOST) or "").strip()
            current = {**current, **user_input, CONF_HOST: host}
            if current[CONF_YIELD_MAX] < current[CONF_YIELD_INITIAL]:
                errors["base"] = "yield_range"
            if host and not errors:
                try:
                    await _check_local(host, entry.data.get(CONF_DOORS, []))
                except (NiceApiError, OSError, TimeoutError) as err:
                    errors["base"] = _local_error(err)
            if not errors:
                return self.async_create_entry(data=dict(current))
        schema = vol.Schema(
            {
                # Suggested value, not default: the frontend omits an emptied field,
                # and a default would silently put the old IP back.
                vol.Optional(CONF_HOST, description={"suggested_value": current[CONF_HOST]}): str,
                vol.Required(CONF_YIELD_INITIAL, default=current[CONF_YIELD_INITIAL]): _SECONDS,
                vol.Required(CONF_YIELD_MAX, default=current[CONF_YIELD_MAX]): _SECONDS,
                vol.Required(CONF_YIELD_RESET, default=current[CONF_YIELD_RESET]): _SECONDS,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
