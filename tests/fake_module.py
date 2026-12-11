"""In-process stand-in for the Nice Wi-Fi module / cloud proxy (plain TCP, no TLS).

It re-implements the *device side* of the NHK protocol independently of the
integration code, with the behaviour measured on the real module:

* CONNECT reply: ``Response id`` merely echoes the request id, the session id
  is on ``<Authentication id=...>``;
* every signed request must carry the session id in the low byte of its id and
  a valid ``<Sign>``, otherwise the module answers error 3;
* a session idle for longer than ``idle_timeout`` is dropped: the next request
  gets error 4.

NEVER talks to real hardware, so CHANGE requests are safe in tests.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time

STX, ETX = b"\x02", b"\x03"


def _sha(*parts: bytes) -> bytes:
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
    return h.digest()


class FakeModule:
    def __init__(
        self,
        mac: str = "00:0B:6C:00:00:01",
        user: str = "tester",
        password_hex: str = "ab" * 32,
        session_id: int = 2,
        door_status: str = "closed",
        idle_timeout: float | None = None,
        always_error: int | None = None,
        t4_mask: str | None = None,
    ) -> None:
        self.mac, self.user, self.password_hex = mac, user, password_hex
        self.session_id = session_id
        self.door_status = door_status
        self.obstruction: str | None = "0"
        self.idle_timeout = idle_timeout
        self.always_error = always_error  # answer every signed request with this error
        self.t4_mask = t4_mask
        self.requests: list[tuple[str, str]] = []  # (type, detail)
        self.changes: list[str] = []
        self.connects = 0
        self._writers: list[asyncio.StreamWriter] = []
        self._server: asyncio.AbstractServer | None = None
        self.port = 0

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        for w in list(self._writers):
            w.close()
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    # ---- wire helpers --------------------------------------------------- #
    @staticmethod
    def _frame(xml: str) -> bytes:
        return STX + xml.replace("\n", "\r\n").encode() + ETX

    def _error(self, req_id: str, rtype: str, code: int) -> bytes:
        return self._frame(
            f'<Response  id="{req_id}" source="{self.mac}" target="android_app_x" '
            f'protocolType="NHK" protocolVersion="1.0" type="{rtype}">\n'
            f"<Error><Code>{code}</Code>\n<Info>Sign or session error</Info>\n</Error>\n</Response>"
        )

    def _status(self, req_id: str) -> bytes:
        obstruction = (
            f"<Obstruct>{self.obstruction}</Obstruct>" if self.obstruction is not None else ""
        )
        return self._frame(
            f'<Response  id="{req_id}" source="{self.mac}" target="android_app_x" '
            'protocolType="NHK" protocolVersion="1.0" type="STATUS">\n'
            "<Interface>\n<Settings>\n<Name>Gate</Name>\n<Location>0, 0</Location>\n</Settings>\n</Interface>\n"
            f'<Devices>\n<Device id="1">\n<Properties>\n<DoorStatus>{self.door_status}</DoorStatus>\n'
            f"{obstruction}\n</Properties>\n</Device>\n</Devices>\n</Response>"
        )

    def _event(self, status: str) -> bytes:
        obstruction = (
            f"<Obstruct>{self.obstruction}</Obstruct>" if self.obstruction is not None else ""
        )
        return self._frame(
            f'<Event id="63" source="{self.mac}" target="android_app_x" protocolType="NHK" '
            'protocolVersion="1.0" type="CHANGE">\n<Timestamp>2026-12-04T15:25:15</Timestamp>\n'
            f'<Devices>\n<Device id="1">\n<Properties>\n<DoorStatus>{status}</DoorStatus>\n'
            f"{obstruction}\n</Properties>\n</Device>\n</Devices>\n</Event>"
        )

    def _info(self, req_id: str) -> bytes:
        allowed = f'<T4_allowed values="{self.t4_mask}"/>' if self.t4_mask is not None else ""
        return self._frame(
            f'<Response id="{req_id}" source="{self.mac}" type="INFO">'
            f'<Devices><Device id="1"><Services><T4Action perm="w"/></Services>'
            f'<Properties>{allowed}</Properties>'
            "</Device></Devices></Response>"
        )

    async def push(self, status: str) -> None:
        """Simulate the gate moving (e.g. someone used the remote)."""
        self.door_status = status
        for w in list(self._writers):
            w.write(self._event(status))
            await w.drain()

    async def push_obstruction(self, value: str) -> None:
        self.obstruction = value
        event = self._frame(
            f'<Event source="{self.mac}" type="CHANGE"><Devices><Device id="1">'
            f"<Properties><Obstruct>{value}</Obstruct></Properties>"
            "</Device></Devices></Event>"
        )
        for writer in list(self._writers):
            writer.write(event)
            await writer.drain()

    # ---- server loop ---------------------------------------------------- #
    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._writers.append(writer)
        buf = b""
        spw: bytes | None = None
        last = time.monotonic()
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    return
                buf += chunk
                while ETX in buf:
                    raw, buf = buf.split(ETX, 1)
                    xml = raw.lstrip(STX).decode()
                    now = time.monotonic()
                    idle = now - last
                    last = now
                    rid = re.search(r'\bid="(\d+)"', xml).group(1)
                    rtype = re.search(r'type="(\w+)"', xml).group(1)
                    if rtype == "CONNECT":
                        self.connects += 1
                        self.requests.append(("CONNECT", ""))
                        cc = re.search(r'cc="([0-9A-Fa-f]+)"', xml).group(1)
                        sc = "%08X" % (0x10000000 + self.connects)
                        spw = _sha(
                            bytes.fromhex(self.password_hex),
                            bytes.fromhex(sc)[::-1],
                            bytes.fromhex(cc)[::-1],
                        )
                        writer.write(
                            self._frame(
                                f'<Response  id="{rid}" source="{self.mac}" target="android_app_x" '
                                'protocolType="NHK" protocolVersion="1.0" type="CONNECT">\n'
                                f'<Authentication id="{self.session_id}" username="{self.user}" sc="{sc}">\n'
                                "</Authentication>\n</Response>"
                            )
                        )
                        await writer.drain()
                        continue
                    self.requests.append((rtype, ""))
                    if self.always_error is not None:
                        writer.write(self._error(rid, rtype, self.always_error))
                    elif self.idle_timeout is not None and idle > self.idle_timeout:
                        writer.write(self._error(rid, rtype, 4))
                    elif spw is None or (int(rid) & 0xFF) != self.session_id:
                        writer.write(self._error(rid, rtype, 3))
                    else:
                        i = xml.index("<Sign>")
                        prefix = xml[:i]
                        sign = re.search(r"<Sign>([^<]*)</Sign>", xml).group(1)
                        expected = base64.b64encode(_sha(_sha(prefix.encode()), spw)).decode()
                        if sign != expected:
                            writer.write(self._error(rid, rtype, 3))
                        elif rtype == "STATUS":
                            writer.write(self._status(rid))
                        elif rtype == "INFO":
                            writer.write(self._info(rid))
                        elif rtype == "CHANGE":
                            match = re.search(r"<DoorAction>(\w+)</DoorAction>", xml)
                            if match:
                                action = match.group(1)
                            else:
                                match = re.search(r"<T4Action>(\w+)</T4Action>", xml)
                                action = "t4:" + match.group(1)
                            self.changes.append(action)
                            writer.write(self._status(rid))
                    await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            return
        finally:
            if writer in self._writers:
                self._writers.remove(writer)
            writer.close()

    def creds(self, controller: str = "android_app_x") -> dict:
        return {"user": self.user, "password": self.password_hex, "controller": controller}
