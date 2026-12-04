"""Regression tests for cloud authentication recovery.

The device reconnection tests that used to live here are in test_hub.py;
they were rewritten for the hub that tries the local module first.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import time
from types import ModuleType
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "mynice"
PACKAGE = "_mynice_session_tests"
package = ModuleType(PACKAGE)
package.__path__ = [str(COMPONENT)]
sys.modules[PACKAGE] = package


def load_module(name):
    spec = importlib.util.spec_from_file_location(
        f"{PACKAGE}.{name}", COMPONENT / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ha_modules = {
    name: ModuleType(name)
    for name in (
        "homeassistant",
        "homeassistant.const",
        "homeassistant.config_entries",
        "homeassistant.core",
        "homeassistant.helpers",
        "homeassistant.helpers.dispatcher",
    )
}
ha_modules["homeassistant.const"].Platform = MagicMock()
ha_modules["homeassistant.config_entries"].ConfigEntry = MagicMock()
ha_modules["homeassistant.core"].HomeAssistant = MagicMock()
ha_modules["homeassistant.helpers.dispatcher"].async_dispatcher_send = MagicMock()
with patch.dict(sys.modules, ha_modules):
    api = load_module("api")
    coordinator = load_module("coordinator")


def response(status, payload):
    result = MagicMock()
    result.status = status
    result.json = AsyncMock(return_value=payload)
    result.text = AsyncMock(return_value="rejected")
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=result)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


class CloudRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = MagicMock()
        self.save_token = MagicMock()
        self.cloud = api.NiceCloud(
            self.session,
            username="user",
            password="password",
            token={
                "access_token": "old-access",
                "refresh_token": "old-refresh",
                "_expires_at": time.time() + 3600,
            },
            on_token=self.save_token,
        )

    async def test_unauthorized_refreshes_and_retries_with_new_token(self):
        self.session.request.side_effect = [
            response(401, {}), response(200, {"data": "ok"})
        ]
        self.cloud._token_request = AsyncMock(return_value={
            "access_token": "new-access", "expires_in": 3600
        })

        result = await self.cloud._request("GET", "resource")

        self.assertEqual(result, {"data": "ok"})
        self.cloud._token_request.assert_awaited_once_with({
            "grant_type": "refresh_token", "refresh_token": "old-refresh"
        })
        self.assertEqual(self.cloud.token["refresh_token"], "old-refresh")
        self.assertEqual(
            self.session.request.call_args.kwargs["headers"]["Authorization"],
            "Bearer new-access",
        )
        self.save_token.assert_called_once_with(self.cloud.token)

    async def test_expired_token_refreshes_without_password_login(self):
        self.cloud.token["_expires_at"] = 0
        self.cloud._token_request = AsyncMock(return_value={
            "access_token": "new-access", "refresh_token": "new-refresh"
        })

        await self.cloud.async_ensure_token()

        self.cloud._token_request.assert_awaited_once_with({
            "grant_type": "refresh_token", "refresh_token": "old-refresh"
        })
        self.assertEqual(self.cloud.token["refresh_token"], "new-refresh")

    async def test_rejected_refresh_falls_back_to_password(self):
        self.session.request.side_effect = [response(401, {}), response(200, {})]
        self.cloud._token_request = AsyncMock(side_effect=[
            api.NiceAuthError("refresh rejected"),
            {"access_token": "login-access", "refresh_token": "login-refresh"},
        ])

        await self.cloud._request("GET", "resource")

        self.assertEqual(self.cloud._token_request.await_count, 2)
        self.assertEqual(self.cloud._token_request.call_args.args[0], {
            "grant_type": "password", "username": "user", "password": "password"
        })
        self.assertEqual(self.cloud.token["access_token"], "login-access")

    async def test_repeated_unauthorized_is_bounded_auth_failure(self):
        self.session.request.side_effect = [response(401, {}), response(401, {})]
        self.cloud._token_request = AsyncMock(return_value={
            "access_token": "new-access"
        })

        with self.assertRaises(api.NiceAuthError):
            await self.cloud._request("GET", "resource")

        self.assertEqual(self.session.request.call_count, 2)


if __name__ == "__main__":
    unittest.main()