"""Tests for the manual reconnect button."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import HomeAssistantError, api, button, const, select  # noqa: E402


class ReconnectButtonTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_button_per_controllable_accessory(self):
        hub = MagicMock()
        hub.doors = [
            {"mac": "A", "automation_id": 1, "creds": {"user": "u"}},
            {"mac": "A", "automation_id": 1, "creds": {"user": "u"}},
            {"mac": "B", "automation_id": 2, "creds": {"user": "u"}},
            {"mac": "C", "automation_id": 3, "creds": None},
        ]
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await button.async_setup_entry(
            hass, MagicMock(entry_id="entry"), lambda entities: added.extend(entities)
        )
        self.assertEqual([entity._attr_unique_id for entity in added],
                         ["mynice_A_reconnect", "mynice_B_reconnect",
                          "mynice_1_execute_command", "mynice_2_execute_command",
                          "mynice_1_calibrate", "mynice_2_calibrate"])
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

    async def test_execute_button_availability_and_errors(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 42, "creds": {"user": "u"}}
        hub = MagicMock()
        hub.available_for.return_value = True
        hub.selected_command_for.return_value = None
        hub.async_execute_command = AsyncMock()
        entity = button.NiceExecuteButton(hub, door)
        self.assertFalse(entity.available)
        hub.selected_command_for.return_value = "partial_open_1"
        self.assertTrue(entity.available)
        await entity.async_press()
        hub.async_execute_command.assert_awaited_once_with(door)
        hub.available_for.return_value = False
        self.assertFalse(entity.available)
        hub.async_execute_command.side_effect = api.NiceApiError("device unavailable")
        with self.assertRaises(HomeAssistantError):
            await entity.async_press()

    async def test_select_setup_and_selection_does_not_execute(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 42, "creds": {"user": "u"}}
        hub = MagicMock()
        hub.doors = [door, door, {"mac": "B", "automation_id": 43, "creds": None}]
        hub.command_options_for.return_value = ["open", "close", "stop"]
        hub.selected_command_for.return_value = None
        hub.async_execute_command = AsyncMock()
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        added = []
        await select.async_setup_entry(
            hass, MagicMock(entry_id="entry"), lambda entities: added.extend(entities)
        )
        self.assertEqual(len(added), 2)
        entity = next(entity for entity in added if isinstance(entity, select.NiceCommandSelect))
        self.assertEqual(entity._attr_unique_id, "mynice_42_command")
        self.assertEqual(entity._attr_device_info["identifiers"], {(const.DOMAIN, "A")})
        self.assertEqual(entity.options, ["open", "close", "stop"])
        self.assertIsNone(entity.current_option)
        await entity.async_select_option("open")
        hub.select_command.assert_called_once_with(door, "open")
        hub.async_execute_command.assert_not_awaited()
        hub.select_command.side_effect = api.NiceApiError("unsupported")
        with self.assertRaises(HomeAssistantError):
            await entity.async_select_option("unsupported")

    async def test_entities_subscribe_to_changes(self):
        door = {"mac": "A", "automation_id": 42}
        hub = MagicMock()
        hub.entry.entry_id = "entry"
        for entity, signals in (
            (select.NiceCommandSelect(hub, door),
             [const.SIGNAL_T4.format("entry"), const.SIGNAL_COMMAND.format(42)]),
            (button.NiceExecuteButton(hub, door),
             [const.SIGNAL_T4.format("entry"), const.SIGNAL_AVAILABLE.format(42),
              const.SIGNAL_COMMAND.format(42)]),
        ):
            entity.hass = MagicMock()
            entity.async_on_remove = MagicMock()
            with patch.object(sys.modules[entity.__class__.__module__], "async_dispatcher_connect") as connect:
                await entity.async_added_to_hass()
            self.assertEqual([call.args[1] for call in connect.call_args_list], signals)
