"""Async client for the Nice/MyNice cloud + NHK device socket."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import re
import ssl
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Callable

import aiohttp

from .const import (
    BASE_URL,
    CLIENT_ID,
    CLIENT_SECRET,
    COMMON_HEADERS,
    ETX,
    PROXY_HOST,
    PROXY_PORT,
    SESSION_ERROR_CODES,
    STX,
    T4_ACTIONS,
)

_LOGGER = logging.getLogger(__name__)


class NiceAuthError(Exception):
    """Authentication failed (bad credentials / refresh rejected)."""


class NiceApiError(Exception):
    """A cloud or device request failed."""


class NiceSessionError(NiceApiError):
    """The device rejected our session or signature (NHK error 3/4).

    The only cure is a fresh CONNECT, so callers should reconnect (with backoff)
    instead of sending more requests on the same session.
    """

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def _cloud_client_error(err: aiohttp.ClientError) -> str:
    if isinstance(err, asyncio.TimeoutError):
        return "timeout"
    if isinstance(err, aiohttp.ContentTypeError):
        return "invalid response"
    return "network error"


def mask(value: str | None, keep: int = 4) -> str:
    """Mask a secret/identifier for logs: keep only the first few characters."""
    if not value:
        return "<empty>"
    return value[:keep] + "***" if len(value) > keep else "***"


# --------------------------------------------------------------------------- #
# small crypto / encoding helpers (mirror com.niceforyou.nhk.util.Algorithms)
# --------------------------------------------------------------------------- #
def _sha256(*parts: bytes) -> bytes:
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
    return h.digest()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _attr(xml: str, name: str) -> str | None:
    m = re.search(r"\b" + name + r'\s*=\s*"([^"]*)"', xml or "")
    return m.group(1) if m else None


def parse_error(xml: str) -> tuple[int, str] | None:
    """Return (code, info) when the frame is an NHK <Error> reply, else None."""
    m = re.search(r"<Error>\s*<Code>\s*(\d+)\s*</Code>", xml or "")
    if not m:
        return None
    return int(m.group(1)), (_tag(xml, "Info") or "").strip()


def parse_connect_response(xml: str) -> tuple[str, int] | None:
    """Extract (sc, session_id) from a CONNECT reply, or None if it is not one.

    The reply looks like::

        <Response id="1" ... type="CONNECT">
          <Authentication id="2" username="..." sc="7D157D8D">

    `Response id` merely echoes the id of our request; the session id is the id
    on the `Authentication` element. Taking the first `id=` in the frame (the
    echo) makes every signed request fail with "Sign or session error".
    Firmware that omits the id on `Authentication` falls back to the Response id.
    """
    m = re.search(r"<Authentication\b([^>]*)>", xml or "")
    if not m:
        return None
    sc = _attr(m.group(1), "sc")
    if sc is None:
        return None
    sid = _attr(m.group(1), "id")
    if sid is None:
        sid = _attr(re.sub(r"<Authentication\b.*", "", xml, flags=re.DOTALL), "id")
    if sid is None or not sid.isdigit():
        return None
    return sc, int(sid)


def raise_for_session_error(frame: str, where: str = "device") -> None:
    """Raise NiceSessionError if the frame says our session/signature is bad."""
    err = parse_error(frame)
    if err is not None and err[0] in SESSION_ERROR_CODES:
        raise NiceSessionError(
            f"{where} rejected the session: error {err[0]} ({err[1] or 'no info'})",
            err[0],
        )


def _tag(xml: str, name: str) -> str | None:
    m = re.search(r"<" + name + r">([^<]*)</" + name + r">", xml or "")
    return m.group(1) if m else None


def parse_door_statuses(xml: str) -> dict[str, str]:
    """Return {device_id: DoorStatus} for every Device block in a frame.

    Handles both single-device replies and (defensively) multi-device frames.
    Falls back to a bare DoorStatus with device id "1" if no Device id is found.
    """
    out: dict[str, str] = {}
    for dev_id, block in re.findall(
        r'<Device id="([^"]+)">(.*?)</Device>', xml or "", re.DOTALL
    ):
        ds = _tag(block, "DoorStatus")
        if ds:
            out[dev_id] = ds
    if not out:
        ds = _tag(xml, "DoorStatus")
        if ds:
            out["1"] = ds
    return out


def parse_obstructions(xml: str) -> dict[str, bool | None]:
    """Read obstruction values from status replies and change events."""
    if "Obstruct" not in xml:
        return {}
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        _LOGGER.warning("Nice: invalid XML in obstruction update")
        return {}
    if not (
        (root.tag == "Response" and root.get("type") == "STATUS")
        or (root.tag == "Event" and root.get("type") == "CHANGE")
    ):
        return {}
    result: dict[str, bool | None] = {}
    for device in root.findall(".//Device"):
        device_id = device.get("id")
        obstruct = device.find("./Properties/Obstruct")
        if device_id is None or obstruct is None:
            continue
        value = (obstruct.text or "").strip()
        if value not in ("0", "1"):
            _LOGGER.warning("Nice: invalid obstruction value for device %s", device_id)
            result[device_id] = None
        else:
            result[device_id] = value == "1"
    return result


def parse_t4_allowed(xml: str) -> dict[str, int]:
    """Read T4 masks for devices advertising a writable T4 action service."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as err:
        raise NiceApiError("invalid INFO response") from err
    result: dict[str, int] = {}
    for device in root.findall(".//Device"):
        device_id = device.get("id")
        allowed = device.find("./Properties/T4_allowed")
        service = device.find("./Services/T4Action")
        if (
            device_id is None
            or allowed is None
            or service is None
            or "w" not in service.get("perm", "").lower()
        ):
            continue
        value = allowed.get("values")
        if value is None or not re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]{1,64}", value):
            raise NiceApiError("invalid T4_allowed mask in INFO response")
        result[device_id] = int(value, 16)
    return result


def _ssl_context() -> ssl.SSLContext:
    """Trust-all context mirroring the app's X509 manager (device cert is loose)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # The module's TLS stack is old. With OpenSSL 3.x (current Home Assistant)
    # the default settings fail against it, measured on the real module:
    #  * a TLS 1.3 ClientHello is silently ignored -> connect timeout,
    #  * it lacks RFC 5746 secure renegotiation -> needs OP_LEGACY_SERVER_CONNECT,
    #  * 1024-bit DH + SHA1 signature -> "dh key too small" unless SECLEVEL=0.
    # This context only talks to the user's own module / the Nice proxy and does
    # not verify certificates anyway (the app does the same).
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:  # pragma: no cover - OpenSSL without SECLEVEL support
        pass
    return ctx


# --------------------------------------------------------------------------- #
# Cloud REST layer: OAuth2 login/refresh with in-memory token + persist hook
# --------------------------------------------------------------------------- #
class NiceCloud:
    """OAuth2 + discovery against the MyNice cloud.

    `on_token` (optional) is called with the token dict whenever it changes, so
    the caller can persist it (Home Assistant stores it in the config entry).
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        username: str | None = None,
        password: str | None = None,
        token: dict | None = None,
        on_token: Callable[[dict], None] | None = None,
    ) -> None:
        self._session = session
        self.username = username
        self.password = password
        self._token = dict(token) if token else None
        self._on_token = on_token
        self.on_diagnostics: Callable[[], None] | None = None
        self.last_success: datetime | None = None
        self.last_error_at: datetime | None = None
        self.last_error: str | None = None

    def _record_cloud_result(self, error: str | None = None) -> None:
        now = datetime.now(timezone.utc)
        if error is None:
            self.last_success = now
        else:
            self.last_error_at = now
            self.last_error = error
        if self.on_diagnostics is not None:
            self.on_diagnostics()

    @property
    def token(self) -> dict | None:
        return self._token

    def _basic(self) -> str:
        return "Basic " + _b64(f"{CLIENT_ID}:{CLIENT_SECRET}".encode())

    def _store_token(self, tok: dict) -> None:
        tok = dict(tok)
        tok["_expires_at"] = time.time() + int(tok.get("expires_in", 3600))
        self._token = tok
        if self._on_token:
            self._on_token(tok)
        if self.on_diagnostics is not None:
            self.on_diagnostics()

    async def _token_request(self, params: dict[str, str]) -> dict:
        try:
            async with self._session.post(
                BASE_URL + "oauth/token",
                params=params,
                headers={
                    **COMMON_HEADERS,
                    "Authorization": self._basic(),
                    "Content-Type": "application/json",
                },
                timeout=aiohttp.ClientTimeout(total=30),
            ) as r:
                body = await r.text()
                if r.status != 200:
                    self._record_cloud_result(f"authentication failed (HTTP {r.status})")
                    raise NiceAuthError(f"token request failed ({r.status}): {body[:200]}")
                result = json.loads(body)
                self._record_cloud_result()
                return result
        except json.JSONDecodeError:
            self._record_cloud_result("invalid response")
            raise
        except aiohttp.ClientError as err:
            self._record_cloud_result(_cloud_client_error(err))
            raise NiceApiError(f"network error during auth: {err}") from err
        except asyncio.TimeoutError:
            self._record_cloud_result("timeout")
            raise

    async def async_login(self) -> None:
        """Full password grant. Requires username/password to be set."""
        if not self.username or not self.password:
            self._record_cloud_result("credentials unavailable")
            raise NiceAuthError("no credentials available for password login")
        _LOGGER.debug("Nice: password login")
        tok = await self._token_request(
            {
                "grant_type": "password",
                "username": self.username,
                "password": self.password,
            }
        )
        if not tok.get("access_token"):
            self._record_cloud_result("authentication response missing access token")
            raise NiceAuthError("login response missing access_token")
        self._store_token(tok)

    async def async_refresh(self) -> bool:
        if not self._token or not self._token.get("refresh_token"):
            return False
        _LOGGER.debug("Nice: refreshing token")
        try:
            tok = await self._token_request(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": self._token["refresh_token"],
                }
            )
        except NiceAuthError:
            return False
        if not tok.get("access_token"):
            self._record_cloud_result("authentication response missing access token")
            return False
        # refresh responses sometimes omit refresh_token; keep the old one
        tok.setdefault("refresh_token", self._token.get("refresh_token"))
        self._store_token(tok)
        return True

    async def async_ensure_token(self) -> None:
        """Authenticate only when there is no valid cached token."""
        t = self._token
        if t and t.get("access_token") and t.get("_expires_at", 0) > time.time() + 60:
            return
        if await self.async_refresh():
            return
        await self.async_login()

    async def _auth_headers(self) -> dict[str, str]:
        await self.async_ensure_token()
        tt = self._token.get("token_type", "Bearer")
        return {
            **COMMON_HEADERS,
            "Authorization": f"{tt} {self._token['access_token']}",
            "Content-Type": "application/json",
        }

    async def _request(self, method: str, path: str, **kw: Any) -> Any:
        for attempt in (1, 2):
            headers = await self._auth_headers()
            try:
                async with self._session.request(
                    method,
                    BASE_URL + path,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=30),
                    **kw,
                ) as r:
                    if r.status == 401 and attempt == 1:
                        self._record_cloud_result("authentication failed (HTTP 401)")
                        if self._token:
                            self._token["_expires_at"] = 0
                            if self.on_diagnostics is not None:
                                self.on_diagnostics()
                        continue
                    if r.status == 401:
                        self._record_cloud_result("authentication failed (HTTP 401)")
                        raise NiceAuthError(f"{path} rejected renewed credentials")
                    if r.status != 200:
                        text = await r.text()
                        self._record_cloud_result(f"request failed (HTTP {r.status})")
                        raise NiceApiError(f"{path} failed ({r.status}): {text[:200]}")
                    result = await r.json()
                    self._record_cloud_result()
                    return result
            except json.JSONDecodeError:
                self._record_cloud_result("invalid response")
                raise
            except aiohttp.ClientError as err:
                self._record_cloud_result(_cloud_client_error(err))
                raise NiceApiError(f"network error on {path}: {err}") from err
            except asyncio.TimeoutError:
                self._record_cloud_result("timeout")
                raise
        raise NiceApiError(f"{path} failed after re-auth")

    async def async_discover(self) -> list[dict]:
        """Return a list of door dicts incl. per-accessory socket credentials."""
        me = (await self._request("GET", "api/v1/users/data-act/me"))["data"]
        sd = await self._request("POST", "api/v1/user/smartdeviceList")

        creds: dict[str, dict] = {}
        for dev in sd.get("smartDevices", []):
            for ac in dev.get("accessoryCredentials", []) or []:
                creds[ac["accessoryMacAddress"]] = {
                    "user": ac["accessoryUser"],
                    "password": ac["accessoryPassword"],
                    "controller": ac["controllerID"],
                }

        doors: list[dict] = []
        for home in me.get("homes", []):
            for amb in home.get("ambients", []):
                for a in amb.get("automations", []):
                    mac = a.get("accessoryMacAddress")
                    doors.append(
                        {
                            "automation_id": a.get("id"),
                            "device_id": str(a.get("deviceId") or "1"),
                            "name": a.get("automationName"),
                            "type": a.get("automationType"),
                            "model": a.get("automationModel"),
                            "mac": mac,
                            "online": a.get("statusAutomationNetwork"),
                            "creds": creds.get(mac),
                        }
                    )
        return doors


# --------------------------------------------------------------------------- #
# NHK device socket: one TLS socket multiplexed across accessories.
# --------------------------------------------------------------------------- #
class NhkSession:
    """Per-accessory NHK session state + byte-exact message building."""

    def __init__(self, mac: str, user: str, password: str, controller: str) -> None:
        self.mac = mac
        self.user = user
        self.password = password
        self.controller = controller
        self.session_id: int | None = None
        self.session_pw: bytes | None = None
        self._counter = 1

    # ---- framing & signing (mirror NHKParseMessage / NHKConnection) -------
    def next_id(self, with_session: bool = True) -> int:
        c = self._counter
        self._counter += 1
        if with_session and self.session_id is not None:
            return (self.session_id & 0xFF) | (c << 8)
        return c

    def frame(self, xml: str, signed: bool) -> bytes:
        xml = xml.replace("\n", "\r\n")  # device expects CRLF
        if signed:
            i = xml.index("<Sign>")
            prefix = xml[:i]
            sign = _b64(_sha256(_sha256(prefix.encode()), self.session_pw))
            xml = prefix + "<Sign>" + sign + "</Sign>" + xml[i + len("<Sign></Sign>"):]
        return bytes([STX]) + xml.encode() + bytes([ETX])

    def header(self, rtype: str, with_session: bool = True) -> str:
        # attributes are alphabetically ordered exactly like SimpleXML's output
        return (
            f'<Request gw="" id="{self.next_id(with_session)}" '
            f'protocolType="NHK" protocolVersion="1.0" '
            f'source="{self.controller}" target="{self.mac}" type="{rtype}">'
        )

    def build_connect(self) -> tuple[str, bytes]:
        """Return (cc, frame) for the unsigned CONNECT handshake."""
        cc = "%08X" % random.getrandbits(32)
        xml = (
            self.header("CONNECT", with_session=False)
            + f'\n   <Authentication cc="{cc}" username="{self.user}"/>\n</Request>'
        )
        return cc, self.frame(xml, signed=False)

    def derive(self, sc: str, cc: str, session_id: int) -> None:
        """Derive the session key from the CONNECT challenge response."""
        self.session_id = session_id
        # sessionPassword = sha256( pwd || reverse(sc) || reverse(cc) )
        self.session_pw = _sha256(
            bytes.fromhex(self.password),
            bytes.fromhex(sc)[::-1],
            bytes.fromhex(cc)[::-1],
        )

    def build_status(self) -> bytes:
        xml = self.header("STATUS") + "\n   <Sign></Sign>\n</Request>"
        return self.frame(xml, signed=True)

    def build_info(self) -> bytes:
        return self.frame(self.header("INFO") + "\n   <Sign></Sign>\n</Request>", signed=True)

    def build_t4_change(self, device_id: str, action: int) -> bytes:
        if not device_id.isascii() or not device_id.isdigit():
            raise NiceApiError("invalid device ID")
        if action not in T4_ACTIONS.values():
            raise NiceApiError("unsupported T4 command")
        code = _b64(f"{action:03x}".encode("ascii"))
        body = (
            f'\n   <Devices>\n      <Device id="{device_id}">\n'
            f"         <Services>\n            <T4Action>{code}</T4Action>\n"
            "         </Services>\n      </Device>\n   </Devices>"
        )
        return self.frame(self.header("CHANGE") + body + "\n   <Sign></Sign>\n</Request>", signed=True)

    def build_change(self, action: str) -> bytes:
        if action not in ("open", "close", "stop"):
            raise ValueError(action)
        body = (
            '\n   <Devices>\n      <Devices>\n         <Device id="1">\n'
            "            <Services>\n               <DoorAction>"
            + action
            + "</DoorAction>\n            </Services>\n         </Device>\n"
            "      </Devices>\n   </Devices>"
        )
        xml = self.header("CHANGE") + body + "\n   <Sign></Sign>\n</Request>"
        return self.frame(xml, signed=True)


class NhkClient:
    """One TLS socket to the device (local) or the cloud proxy, shared by all
    accessory sessions on that socket."""

    def __init__(self, host: str = PROXY_HOST, port: int = PROXY_PORT) -> None:
        self.host = host
        self.port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._buf = bytearray()
        self._wlock = asyncio.Lock()  # serialize concurrent writers
        self.sessions: dict[str, NhkSession] = {}

    @property
    def connected(self) -> bool:
        return self._writer is not None

    def has_session(self, mac: str) -> bool:
        return mac in self.sessions

    async def open(self) -> None:
        """Open the shared TLS socket (no sessions yet)."""
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, ssl=_ssl_context()),
            timeout=15,
        )
        self._buf.clear()
        self.sessions.clear()

    async def close(self) -> None:
        w = self._writer
        self._reader = self._writer = None
        self.sessions.clear()
        if w is not None:
            try:
                w.close()
                # A TLS close waits for the peer's close_notify; the module may
                # never answer, so bound the wait and then drop the transport.
                await asyncio.wait_for(w.wait_closed(), timeout=3)
            except (OSError, asyncio.TimeoutError, asyncio.CancelledError):
                pass
            finally:
                w.transport.abort()

    async def read_frame(self, timeout: float = 10.0) -> str | None:
        """Read one STX..ETX frame from the shared stream, or None on timeout."""
        if self._reader is None:
            raise NiceApiError("socket not open")
        try:
            while True:
                if STX in self._buf:
                    start = self._buf.index(STX)
                    end = self._buf.find(ETX, start)
                    if end != -1:
                        frame = bytes(self._buf[start + 1 : end])
                        del self._buf[: end + 1]
                        return frame.decode("utf-8", "replace")
                    if start > 0:
                        del self._buf[:start]
                chunk = await asyncio.wait_for(self._reader.read(4096), timeout)
                if not chunk:
                    raise NiceApiError("device socket closed")
                self._buf.extend(chunk)
        except asyncio.TimeoutError:
            return None

    async def _write(self, data: bytes) -> None:
        if self._writer is None:
            raise NiceApiError("socket not open")
        async with self._wlock:
            self._writer.write(data)
            await self._writer.drain()

    async def add_session(
        self,
        mac: str,
        user: str,
        password: str,
        controller: str,
        timeout: float = 15.0,
    ) -> NhkSession:
        """CONNECT a new accessory session over the shared socket."""
        sess = NhkSession(mac, user, password, controller)
        cc, frame = sess.build_connect()
        await self._write(frame)
        # The CONNECT reply is the only frame carrying an `sc` challenge; any
        # interleaved pushed events from other sessions are skipped (state is
        # re-primed via STATUS afterwards).
        for _ in range(8):
            resp = await self.read_frame(timeout)
            if resp is None:
                raise NiceApiError(f"NHK CONNECT timeout for {mac}")
            parsed = parse_connect_response(resp)
            if parsed is not None:
                sc, session_id = parsed
                sess.derive(sc, cc, session_id)
                self.sessions[mac] = sess
                _LOGGER.debug(
                    "NHK session up for %s via %s (session id %s)",
                    mac, self.host, sess.session_id,
                )
                return sess
            err = parse_error(resp)
            if err is not None and 'type="CONNECT"' in resp:
                raise NiceSessionError(
                    f"CONNECT rejected for {mac}: error {err[0]} ({err[1]})", err[0]
                )
        raise NiceApiError(f"no NHK CONNECT reply for {mac}")

    def route(self, frame: str) -> str | None:
        """Return the MAC of the session this frame belongs to, or None."""
        for mac in self.sessions:
            if mac in frame:
                return mac
        return None

    async def send_status(self, mac: str) -> None:
        sess = self.sessions.get(mac)
        if sess is None:
            raise NiceApiError(f"no session for {mac}")
        await self._write(sess.build_status())

    async def send_info(self, mac: str) -> None:
        sess = self.sessions.get(mac)
        if sess is None:
            raise NiceApiError(f"no session for {mac}")
        await self._write(sess.build_info())

    async def send_t4_change(self, mac: str, device_id: str, action: int) -> None:
        sess = self.sessions.get(mac)
        if sess is None:
            raise NiceApiError(f"no session for {mac}")
        await self._write(sess.build_t4_change(device_id, action))

    async def send_change(self, mac: str, action: str) -> None:
        sess = self.sessions.get(mac)
        if sess is None:
            raise NiceApiError(f"no session for {mac}")
        await self._write(sess.build_change(action))


async def async_probe_local(
    host: str, mac: str, creds: dict, port: int = 443, timeout: float = 10.0
) -> str:
    """Read-only check of a local module: CONNECT + one STATUS, return DoorStatus.

    Never sends a CHANGE. Raises NiceApiError / NiceSessionError / OSError on
    failure so config-flow code can show a precise error.
    """
    client = NhkClient(host, port)
    try:
        await client.open()
        await client.add_session(
            mac, creds["user"], creds["password"], creds["controller"], timeout=timeout
        )
        await client.send_status(mac)
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            frame = await client.read_frame(timeout=left)
            if not frame:
                continue
            raise_for_session_error(frame, f"module {host}")
            statuses = parse_door_statuses(frame)
            if statuses:
                return next(iter(statuses.values()))
        raise NiceApiError(f"no STATUS reply from module {host}")
    finally:
        await client.close()


async def async_check_reachable(host: str, port: int = 443, timeout: float = 5.0) -> None:
    """Plain TCP reachability check of the module. Opens NO NHK session.

    Used by the config/options flow: a CONNECT there would be a second session with
    the same identity and kick Home Assistant's own live session out of the module.
    """
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout
        )
    except (OSError, asyncio.TimeoutError) as err:
        raise NiceApiError(f"cannot reach {host}:{port}: {err or type(err).__name__}") from err
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 2)
    except (OSError, asyncio.TimeoutError):
        pass
