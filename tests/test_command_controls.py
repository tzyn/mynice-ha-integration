"""Tests for capability-based command entities."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent))
from _loader import COMPONENT, HomeAssistantError, api, button, const, select  # noqa: E402


class CommandControlTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_selection_and_execution(self):
        door = {"mac": "A", "device_id": "1", "automation_id": 42, "creds": {"user": "u"}}
        hub = MagicMock()
        hub.doors = [door, door, {"mac": "B", "automation_id": 43, "creds": None}]
        hub.command_options_for.return_value = ["open", "close", "stop"]
        hub.selected_command_for.return_value = None
        hub.available_for.return_value = True
        hub.async_execute_command = AsyncMock()
        hass = MagicMock()
        hass.data = {const.DOMAIN: {"entry": hub}}
        selectors, buttons = [], []
        await select.async_setup_entry(hass, MagicMock(entry_id="entry"), selectors.extend)
        await button.async_setup_entry(hass, MagicMock(entry_id="entry"), buttons.extend)
        self.assertEqual(len(selectors), 1)
        self.assertEqual(len(buttons), 1)
        selector, execute = selectors[0], buttons[0]
        self.assertEqual(selector._attr_unique_id, "mynice_42_command")
        self.assertEqual(execute._attr_unique_id, "mynice_42_execute_command")
        self.assertEqual(selector._attr_device_info["identifiers"], {(const.DOMAIN, "A")})
        self.assertEqual(selector.options, ["open", "close", "stop"])
        self.assertIsNone(selector.current_option)
        self.assertFalse(execute.available)
        await selector.async_select_option("open")
        hub.select_command.assert_called_once_with(door, "open")
        hub.async_execute_command.assert_not_awaited()
        hub.selected_command_for.return_value = "open"
        self.assertTrue(execute.available)
        await execute.async_press()
        hub.async_execute_command.assert_awaited_once_with(door)
        hub.available_for.return_value = False
        self.assertFalse(execute.available)
        hub.select_command.side_effect = api.NiceApiError("unsupported")
        with self.assertRaises(HomeAssistantError):
            await selector.async_select_option("unsupported")
        hub.async_execute_command.side_effect = api.NiceApiError("unavailable")
        with self.assertRaises(HomeAssistantError):
            await execute.async_press()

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

    def test_command_translations_cover_every_option(self):
        for path in (COMPONENT / "strings.json", COMPONENT / "translations/en.json",
                     COMPONENT / "translations/sk.json"):
            translations = json.loads(path.read_text())["entity"]
            self.assertEqual(set(translations["select"]["command"]["state"]),
                             set(const.DOOR_ACTIONS) | set(const.T4_ACTIONS))
            self.assertIn("name", translations["button"]["execute_command"])
