"""Load the integration modules without Home Assistant installed.

Home Assistant is replaced by minimal stubs, then ``const``, ``api``,
``coordinator`` and ``cover`` are imported as a throw-away package.
Usage:  from _loader import api, coordinator, const, cover, dispatch
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "mynice"
PACKAGE = "mynice_under_test"

_STUBS = (
    "homeassistant",
    "homeassistant.components",
    "homeassistant.components.binary_sensor",
    "homeassistant.components.button",
    "homeassistant.components.cover",
    "homeassistant.components.number",
    "homeassistant.components.select",
    "homeassistant.components.sensor",
    "homeassistant.config_entries",
    "homeassistant.const",
    "homeassistant.core",
    "homeassistant.exceptions",
    "homeassistant.helpers",
    "homeassistant.helpers.device_registry",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.entity",
    "homeassistant.helpers.entity_registry",
    "homeassistant.helpers.restore_state",
)

dispatch = MagicMock(name="async_dispatcher_send")


class HomeAssistantError(Exception):
    pass


class RestoreNumber:
    async def async_added_to_hass(self):
        pass


class RestoreEntity:
    async def async_added_to_hass(self):
        pass


def _install_stubs() -> None:
    mods = {name: ModuleType(name) for name in _STUBS}
    mods["homeassistant.components.binary_sensor"].BinarySensorEntity = type(
        "BinarySensorEntity", (), {}
    )
    mods["homeassistant.components.binary_sensor"].BinarySensorDeviceClass = type(
        "BinarySensorDeviceClass", (), {"PROBLEM": "problem"}
    )
    mods["homeassistant.components.button"].ButtonEntity = type("ButtonEntity", (), {})
    mods["homeassistant.components.number"].RestoreNumber = RestoreNumber
    mods["homeassistant.components.number"].NumberMode = type("NumberMode", (), {"BOX": "box"})
    mods["homeassistant.components.cover"].CoverEntity = type("CoverEntity", (), {})
    mods["homeassistant.components.cover"].CoverDeviceClass = type(
        "CoverDeviceClass", (), {"GATE": "gate", "GARAGE": "garage"}
    )
    mods["homeassistant.components.cover"].CoverEntityFeature = type(
        "CoverEntityFeature", (), {"OPEN": 1, "CLOSE": 2, "STOP": 4}
    )
    mods["homeassistant.components.sensor"].SensorEntity = type("SensorEntity", (), {})
    mods["homeassistant.components.sensor"].RestoreSensor = type("RestoreSensor", (RestoreEntity,), {})
    mods["homeassistant.components.select"].SelectEntity = type("SelectEntity", (), {})
    mods["homeassistant.components.sensor"].SensorDeviceClass = type(
        "SensorDeviceClass", (), {"ENUM": "enum", "TIMESTAMP": "timestamp", "DURATION": "duration"}
    )
    mods["homeassistant.config_entries"].ConfigEntry = MagicMock()
    mods["homeassistant.const"].Platform = MagicMock()
    mods["homeassistant.const"].UnitOfTime = type("UnitOfTime", (), {"SECONDS": "s"})
    mods["homeassistant.const"].PERCENTAGE = "%"
    mods["homeassistant.core"].HomeAssistant = MagicMock()
    mods["homeassistant.core"].callback = lambda function: function
    mods["homeassistant.exceptions"].HomeAssistantError = HomeAssistantError
    mods["homeassistant.helpers.device_registry"].DeviceInfo = dict
    mods["homeassistant.helpers.dispatcher"].async_dispatcher_send = dispatch
    mods["homeassistant.helpers.dispatcher"].async_dispatcher_connect = MagicMock()
    mods["homeassistant.helpers.entity_platform"].AddEntitiesCallback = MagicMock()
    mods["homeassistant.helpers.entity"].EntityCategory = type(
        "EntityCategory", (), {"DIAGNOSTIC": "diagnostic", "CONFIG": "config"}
    )
    mods["homeassistant.helpers.entity_registry"].async_get = MagicMock()
    mods["homeassistant.helpers.restore_state"].RestoreEntity = RestoreEntity
    mods["homeassistant.helpers.entity_registry"].async_entries_for_config_entry = MagicMock(
        return_value=[]
    )
    for name, mod in mods.items():
        sys.modules.setdefault(name, mod)


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"{PACKAGE}.{name}", COMPONENT / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    setattr(sys.modules[PACKAGE], name, module)
    return module


_install_stubs()
_package = ModuleType(PACKAGE)
_package.__path__ = [str(COMPONENT)]
sys.modules[PACKAGE] = _package

const = _load("const")
api = _load("api")
calibration = _load("calibration")
position = _load("position")
coordinator = _load("coordinator")
cover = _load("cover")
sensor = _load("sensor")
button = _load("button")
select = _load("select")
binary_sensor = _load("binary_sensor")
number = _load("number")
