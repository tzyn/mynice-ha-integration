"""Manual reconnect controls for Nice accessories."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import NiceApiError
from .const import DOMAIN
from .coordinator import NiceHub


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one reconnect button per controllable accessory."""
    hub: NiceHub = hass.data[DOMAIN][entry.entry_id]
    macs = dict.fromkeys(
        door["mac"] for door in hub.doors if door.get("mac") and door.get("creds")
    )
    async_add_entities(NiceReconnectButton(hub, mac) for mac in macs)


class NiceReconnectButton(ButtonEntity):
    """Reconnect the shared account session."""

    _attr_has_entity_name = True
    _attr_translation_key = "reconnect"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:connection"

    def __init__(self, hub: NiceHub, mac: str) -> None:
        self._hub = hub
        self._attr_unique_id = f"{DOMAIN}_{mac}_reconnect"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mac)})

    async def async_press(self) -> None:
        """Request a reconnect without waiting for the result."""
        try:
            await self._hub.async_reconnect()
        except NiceApiError as err:
            raise HomeAssistantError(f"Reconnect failed: {err}") from err
