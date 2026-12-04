"""The Nice Garage (MyNice) integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import NiceApiError, NiceAuthError, NiceCloud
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
    PLATFORMS,
)
from .coordinator import NiceHub

_LOGGER = logging.getLogger(__name__)


def configured_host(entry: ConfigEntry) -> str | None:
    """Local module IP: options win over the value given at setup."""
    host = entry.options.get(CONF_HOST, entry.data.get(CONF_HOST))
    return (host or "").strip() or None


def configured_yield(entry: ConfigEntry) -> tuple[float, float, float]:
    """(initial, max, reset) seconds the hub stays away after an app takeover."""
    o = entry.options
    return (
        float(o.get(CONF_YIELD_INITIAL, DEFAULT_YIELD_INITIAL)),
        float(o.get(CONF_YIELD_MAX, DEFAULT_YIELD_MAX)),
        float(o.get(CONF_YIELD_RESET, DEFAULT_YIELD_RESET)),
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Nice Garage from a config entry."""
    session = async_get_clientsession(hass)

    def _save_token(token: dict) -> None:
        # Persist the refreshed token into the entry (HA-native credential cache).
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TOKEN: token}
        )

    def _save_doors(doors: list[dict]) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DOORS: doors}
        )

    cloud = NiceCloud(
        session,
        username=entry.data.get(CONF_USERNAME),
        password=entry.data.get(CONF_PASSWORD),
        token=entry.data.get(CONF_TOKEN),
        on_token=_save_token,
    )

    # Cached discovery lets the integration start (and run purely locally) while
    # the Nice cloud is unreachable. The first run after an update has no cache
    # yet and needs the cloud once.
    doors = entry.data.get(CONF_DOORS)
    if not doors:
        try:
            doors = await cloud.async_discover()
        except NiceAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except NiceApiError as err:
            raise ConfigEntryNotReady(str(err)) from err
        _save_doors(doors)

    y_initial, y_max, y_reset = configured_yield(entry)
    hub = NiceHub(
        hass,
        entry,
        cloud,
        doors,
        host=configured_host(entry),
        on_doors=_save_doors,
        yield_initial=y_initial,
        yield_max=y_max,
        yield_reset=y_reset,
    )
    await hub.async_start()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = hub
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload only when an option changed (token/door cache updates also fire this)."""
    hub: NiceHub | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if hub is None:
        return
    y = configured_yield(entry)
    if hub.options_signature != (configured_host(entry), y[0], max(y[1], y[0]), y[2]):
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    hub: NiceHub | None = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if hub is not None:
        await hub.async_stop()
    return unload_ok
