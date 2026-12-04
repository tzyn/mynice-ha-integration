"""Tests for the MyNice cover entity (unique_id, device class, commands)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).parent))
from _loader import HomeAssistantError, api, cover  # noqa: E402


class CoverControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.door = {"mac": "gate-mac", "automation_id": 12345, "name": "Brana"}
        self.hub = MagicMock()
        self.hub.async_door_action = AsyncMock()
        self.hub.available_for.return_value = True
        self.hub.state_for.return_value = "open"
        self.entity = cover.NiceGarageCover(self.hub, self.door)

    def test_unique_id_is_unchanged_so_aliases_area_and_voice_survive(self):
        self.assertEqual(self.entity._attr_unique_id, "mynice_12345")

    def test_it_is_a_gate(self):
        self.assertEqual(self.entity._attr_device_class, "gate")

    async def test_open_can_be_requested_when_reported_open(self):
        self.assertTrue(self.entity._attr_assumed_state)
        self.assertFalse(self.entity.is_closed)
        await self.entity.async_open_cover()
        self.hub.async_door_action.assert_awaited_once_with(self.door, "open")

    async def test_close_and_stop(self):
        await self.entity.async_close_cover()
        await self.entity.async_stop_cover()
        self.assertEqual(
            [c.args[1] for c in self.hub.async_door_action.await_args_list], ["close", "stop"]
        )

    async def test_command_failure_becomes_a_home_assistant_error(self):
        self.hub.async_door_action.side_effect = api.NiceApiError("not connected")
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_open_cover()

    def test_state_mapping_and_availability(self):
        self.entity._status = "closed"
        self.assertTrue(self.entity.is_closed)
        self.entity._status = "opening"
        self.assertTrue(self.entity.is_opening)
        self.assertFalse(self.entity.is_closing)
        self.entity._status = "closing"
        self.assertTrue(self.entity.is_closing)
        self.entity._status = None
        self.assertIsNone(self.entity.is_closed)
        self.hub.available_for.return_value = False
        self.assertFalse(self.entity.available)


if __name__ == "__main__":
    unittest.main()
