"""Tests for the MyNice cover controls."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "mynice"
PACKAGE = "_mynice_cover_tests"
package = ModuleType(PACKAGE)
package.__path__ = [str(COMPONENT)]
sys.modules[PACKAGE] = package

modules = {
    name: ModuleType(name)
    for name in (
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.cover",
        "homeassistant.config_entries",
        "homeassistant.const",
        "homeassistant.core",
        "homeassistant.exceptions",
        "homeassistant.helpers",
        "homeassistant.helpers.device_registry",
        "homeassistant.helpers.dispatcher",
        "homeassistant.helpers.entity_platform",
        f"{PACKAGE}.coordinator",
    )
}
modules["homeassistant.components.cover"].CoverEntity = type("CoverEntity", (), {})
modules["homeassistant.components.cover"].CoverDeviceClass = MagicMock()
modules["homeassistant.components.cover"].CoverEntityFeature = type(
    "CoverEntityFeature", (), {"OPEN": 1, "CLOSE": 2, "STOP": 4}
)
modules["homeassistant.config_entries"].ConfigEntry = MagicMock()
modules["homeassistant.const"].Platform = MagicMock()
modules["homeassistant.core"].HomeAssistant = MagicMock()
modules["homeassistant.core"].callback = lambda function: function
modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})
modules["homeassistant.helpers.device_registry"].DeviceInfo = dict
modules["homeassistant.helpers.dispatcher"].async_dispatcher_connect = MagicMock()
modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = MagicMock()
modules[f"{PACKAGE}.coordinator"].NiceHub = MagicMock()

with patch.dict(sys.modules, modules):
    spec = importlib.util.spec_from_file_location(
        f"{PACKAGE}.cover", COMPONENT / "cover.py"
    )
    cover = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cover
    spec.loader.exec_module(cover)


class CoverControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.door = {"mac": "gate-mac", "automation_id": 10}
        self.hub = MagicMock()
        self.hub.async_door_action = AsyncMock()
        self.hub.available_for.return_value = True
        self.hub.state_for.return_value = "open"
        self.entity = cover.NiceGarageCover(self.hub, self.door)

    async def test_open_can_be_requested_when_reported_open(self):
        self.assertTrue(self.entity._attr_assumed_state)
        self.assertFalse(self.entity.is_closed)

        await self.entity.async_open_cover()

        self.hub.async_door_action.assert_awaited_once_with(self.door, "open")

    async def test_closed_state_and_availability_are_preserved(self):
        self.entity._status = "closed"
        self.assertTrue(self.entity.is_closed)
        self.assertTrue(self.entity.available)
        self.hub.available_for.return_value = False
        self.assertFalse(self.entity.available)


if __name__ == "__main__":
    unittest.main()
