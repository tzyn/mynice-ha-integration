"""Tests for the manual reconnect button."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).parent))
from _loader import HomeAssistantError, api, button, const  # noqa: E402


class ReconnectButtonTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_button_per_controllable_accessory(self):
        hub = MagicMock()
        hub.doors = [
            {"mac": "A", "creds": {"user": "u"}},
            {"mac": "A", "creds": {"user": "u"}},
            {"mac": "B", "creds": {"user": "u"}},
            {"mac": "C", "creds": None},
        ]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await button.async_setup_entry(
            hass, MagicMock(entry_id="entry"), lambda entities: added.extend(entities)
        )
        self.assertEqual([entity._attr_unique_id for entity in added],
                         ["mynice_A_reconnect", "mynice_B_reconnect"])
        self.assertEqual(added[0]._attr_device_info["identifiers"], {(const.DOMAIN, "A")})
        self.assertEqual(added[0]._attr_entity_category, "diagnostic")

    async def test_button_requests_reconnect_and_reports_failure(self):
        hub = MagicMock()
        hub.async_reconnect = AsyncMock()
        entity = button.NiceReconnectButton(hub, "A")
        await entity.async_press()
        hub.async_reconnect.assert_awaited_once()
        hub.async_reconnect.side_effect = api.NiceApiError("integration is stopping")
        with self.assertRaises(HomeAssistantError):
            await entity.async_press()
