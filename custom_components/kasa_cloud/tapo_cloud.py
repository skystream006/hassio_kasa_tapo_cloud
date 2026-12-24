"""TP-Link's IoT cloud, where SMART plugs such as the Tapo range are connected.

The legacy Kasa cloud lists these plugs but can report them offline and refuse
to relay commands to them. The IoT cloud is what the Tapo app uses: it keeps a
shadow of each plug, in which the app writes the ``desired`` state and the plug
writes back the ``reported`` state. It takes an ordinary cloud session token and
no request signing.
"""
from __future__ import annotations

import asyncio
import logging
import re
import ssl
from collections.abc import Awaitable, Callable
from time import monotonic

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

APP_NAME = "TP-Link_Tapo_Android"

# TP-Link's private root, "tp-link-CA" (valid to 2068). The IoT cloud's
# certificates chain to it and public certificate stores do not include it.
# SHA-256: 8b54f0364e840fb010d517324725f0d30245d35b45f9be4b6e50b84f03fdec19
TPLINK_ROOT_CA = """-----BEGIN CERTIFICATE-----
MIIDBzCCAe+gAwIBAgIQT5x0ma7QnINHCQvhnmzR9zANBgkqhkiG9w0BAQsFADAV
MRMwEQYDVQQDEwp0cC1saW5rLUNBMCAXDTE4MDExOTA4Mjc1MloYDzIwNjgwMTE5
MDgzNzUyWjAVMRMwEQYDVQQDEwp0cC1saW5rLUNBMIIBIjANBgkqhkiG9w0BAQEF
AAOCAQ8AMIIBCgKCAQEAuGG8n5zEUN1j5wuvUz4pAIMurhKHbpfUUu+b2acFHKS6
iU9hNJWvDyhXcihY5Wz6aq9m4D5SZcgW3k31YoNNtrztDjdg2qw7AaX85S99/G0B
VbIXktrhs34OW19WA/haDwut3dFhLem+gCRRKUXcmuqchZc84dY7JFVfhPcJci4m
sRjLCFNO0ho9OX+MZwfO4BLaeAqKVoAor6rf4BXVtO0xjYHDKO0fb3AWLLJ4EjGe
q6YieqPiYlPFEqRm5PrvBXTm0IuQogygyVpK4LHr/K207ZLyV33DxLLbsUgSEJVn
pZUv/WUujXjlIDgxIvyZZCYiXO3dle2/MEvpmZk6JQIDAQABo1EwTzALBgNVHQ8E
BAMCAYYwDwYDVR0TAQH/BAUwAwEB/zAdBgNVHQ4EFgQUxu2iBRTsef5iNnsADVhM
JDQWi6kwEAYJKwYBBAGCNxUBBAMCAQAwDQYJKoZIhvcNAQELBQADggEBAB52Majd
+wo3cb5BsTo63z2Psbbyl4ACMUaw68NxUMy61Oihx3mcLzLJqiIZcKePiHskLqLJ
F7QfT9TqjvizMjFJVgsLuVubUBXKBzqyN+3KKlQci0PO3mH+ObhyaE7BzV+qrS3P
dVTgsCWFv8DkgLTRudSWxL7VwVoedc7lRz5EroGgJ33nRGCR0ngcW919tLTARDQO
pULmzulcdWeZgG+0PLX0xjJQIjFEvbOxR1Z+gxMupBz0rWFokmWYrcga8eWiWzjQ
Ia3/ASBVJ69srV77trWlfLumkChbXk9i64NXBKnce0Jmll0Y9OC1nMPqrbQKnzcn
dSAA4fejD/qMQn0=
-----END CERTIFICATE-----
"""

REQUEST_TIMEOUT = 15
# The plug normally reports a new state within a second of being asked.
CONFIRM_ATTEMPTS = 10
CONFIRM_DELAY = 0.5
# How long one listing of which plugs are online is reused.
STATUS_TTL = 30
MAX_STATUS_PAGES = 10
# A token that keeps being refused must not turn every poll into a login.
RENEW_INTERVAL = 600

VERSION_CONFLICT = 11000

_REGION_CODE = re.compile(r"[a-z]{3}[0-9]")
_LEGACY_HOST = re.compile(r"(?:n-)?([a-z0-9]+)-wap(?:-gw)?\.tplinkcloud\.com")
_THING_ID = re.compile(r"[0-9A-Za-z_-]+")


class IotCloudError(Exception):
    """The IoT cloud could not be reached or would not do what was asked."""

    def __init__(self, message: str, code: object = None) -> None:
        super().__init__(message)
        self.code = code


def iot_server(record: dict) -> str | None:
    """Return the regional IoT cloud for a device list record, if known.

    Only a short region code is taken from the record, so a token can reach
    nothing but a TP-Link host.
    """
    parts = str(record.get("deviceRegion") or "").split("-")
    if len(parts) == 3:  # "us-east-1" -> "use1"
        code = parts[0] + parts[1][:1] + parts[2]
    else:
        try:
            host = URL(str(record.get("appServerUrl") or "")).host or ""
        except ValueError:
            host = ""
        match = _LEGACY_HOST.fullmatch(host)
        code = match[1] if match else ""
        code = {"eu": "euw1", "us": "use1"}.get(code, code)
    if not _REGION_CODE.fullmatch(code):
        return None
    return f"https://{code}-app-server.iot.i.tplinknbu.com"


def _build_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.load_verify_locations(cadata=TPLINK_ROOT_CA)
    return context


def _dicts(value: object) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _path_id(device_id: object) -> str:
    if not isinstance(device_id, str) or not _THING_ID.fullmatch(device_id):
        raise IotCloudError("the device ID cannot be used in a request")
    return device_id


def _find_reading(value: object, key: str, depth: int = 3) -> int | float | None:
    """Find a non-negative, finite reading in a wrapped usage reply."""
    if not isinstance(value, dict):
        return None
    reading = value.get(key)
    if type(reading) in (int, float) and 0 <= reading < float("inf"):
        return reading
    if key in value:
        _LOGGER.debug("Invalid energy reading for %s", key)
    if depth:
        for child in value.values():
            found = _find_reading(child, key, depth - 1)
            if found is not None:
                return found
    return None


def energy_readings(data: object) -> dict[str, int | float]:
    """Extract any valid SMART power (mW) and daily/monthly consumption (Wh)."""
    readings: dict[str, int | float] = {}
    for source, target in (
        ("current_power", "power_mw"),
        ("today_energy", "today_wh"),
        ("month_energy", "month_wh"),
    ):
        value = _find_reading(data, source)
        if value is not None:
            readings[target] = value
    return readings


def current_power_mw(data: object) -> int | None:
    """Convert a ``get_current_power`` reply, which is in watts, to mW."""
    watts = _find_reading(data, "current_power")
    if watts is not None and (power_mw := watts * 1000) < float("inf"):
        return round(power_mw)
    return None


class TapoIotCloud:
    """Read and switch SMART plugs through the IoT cloud."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token_for: Callable[[str | None], Awaitable[str]],
        terminal_uuid: str,
    ) -> None:
        """``token_for(stale)`` returns a token, replacing ``stale`` if current."""
        self._session = session
        self._token_for = token_for
        self._terminal_uuid = terminal_uuid
        self._ssl: ssl.SSLContext | None = None
        self._renew_lock = asyncio.Lock()
        self._renewed_at = float("-inf")
        self._status_lock = asyncio.Lock()
        self._statuses: dict[str, tuple[float, dict]] = {}

    async def _send(
        self,
        method: str,
        url: str,
        token: str,
        params: dict | None,
        body: dict | None,
    ) -> tuple[int, object]:
        if self._ssl is None:
            # Reads the system certificate store, so keep it off the event loop.
            self._ssl = await asyncio.get_running_loop().run_in_executor(
                None, _build_ssl_context
            )
        try:
            async with self._session.request(
                method,
                url,
                params=params,
                json=body,
                headers={
                    "Authorization": f"ut|{token}",
                    "app-cid": f"app:{APP_NAME}:{self._terminal_uuid}",
                },
                ssl=self._ssl,
                # A redirect would replay the token somewhere never checked.
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as response:
                try:
                    data = await response.json(content_type=None)
                except ValueError:
                    data = None
                return response.status, data
        except (aiohttp.ClientError, TimeoutError) as err:
            raise IotCloudError(f"cannot reach it ({type(err).__name__})") from None

    async def _renew(self, refused: str) -> str | None:
        """Return a token to retry with after ``refused`` was turned away."""
        async with self._renew_lock:
            current = await self._token_for(None)
            if current != refused:
                return current
            if monotonic() - self._renewed_at < RENEW_INTERVAL:
                return None
            self._renewed_at = monotonic()
            return await self._token_for(refused)

    async def _request(
        self,
        method: str,
        server: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
    ) -> dict:
        token = await self._token_for(None)
        status, data = await self._send(method, server + path, token, params, body)
        if status == 401:
            token = await self._renew(token)
            if token is not None:
                status, data = await self._send(
                    method, server + path, token, params, body
                )

        reply = data if isinstance(data, dict) else {}
        code = reply.get("code", reply.get("error_code"))
        if status != 200 or code not in (None, 0):
            message = reply.get("message") or reply.get("msg")
            detail = f": {message}" if isinstance(message, str) else ""
            raise IotCloudError(f"HTTP {status}, code {code}{detail}", code)
        return reply

    async def read_shadow(self, server: str, device_id: str) -> tuple[bool, int]:
        """Return the state the plug last reported and the shadow's version."""
        data = await self._request(
            "GET", server, "/v1/things/shadows", params={"thingNames": device_id}
        )
        for shadow in _dicts(data.get("shadows")):
            if shadow.get("thingName", device_id) != device_id:
                continue
            state = shadow.get("state")
            reported = state.get("reported") if isinstance(state, dict) else None
            reported = reported if isinstance(reported, dict) else {}
            version = shadow.get("version")
            if isinstance(reported.get("on"), bool) and type(version) is int:
                return reported["on"], version
            raise IotCloudError(
                "it did not report whether the plug is on "
                f"(reported fields: {', '.join(sorted(reported)) or 'none'})"
            )
        raise IotCloudError("it does not know this plug")

    async def is_offline(self, server: str, device_id: str) -> bool:
        """Whether the plug has lost its connection.

        The shadow keeps the last reported state, so only the thing list can
        tell. A plug the list does not mention is not assumed to be offline.
        """
        async with self._status_lock:
            read_at, statuses = self._statuses.get(server, (float("-inf"), {}))
            if monotonic() - read_at >= STATUS_TTL:
                try:
                    statuses = await self._read_statuses(server)
                except IotCloudError as err:
                    _LOGGER.debug("Could not check which plugs are online: %s", err)
                    statuses = {}
                self._statuses[server] = (monotonic(), statuses)
        return statuses.get(device_id) == 0

    async def _read_statuses(self, server: str) -> dict:
        statuses: dict = {}
        for page in range(MAX_STATUS_PAGES):
            data = await self._request(
                "GET", server, "/v1/things", params={"page": page}
            )
            things = _dicts(data.get("data"))
            seen = len(statuses)
            statuses.update(
                (thing["thingName"], thing.get("status"))
                for thing in things
                if isinstance(thing.get("thingName"), str)
            )
            total = data.get("total")
            if len(statuses) == seen or type(total) is not int or len(statuses) >= total:
                break
        return statuses

    async def set_power(
        self, server: str, device_id: str, on: bool, version: int
    ) -> None:
        """Ask the plug to switch, and wait until it reports that it has.

        ``version`` is the one just returned by ``read_shadow``.
        """
        path = f"/v1/things/{_path_id(device_id)}/shadows"
        desired = {"desired": {"on": on}}
        try:
            await self._request(
                "PATCH", server, path, body={"version": version + 1, "state": desired}
            )
        except IotCloudError as err:
            if err.code != VERSION_CONFLICT:
                raise
            # The shadow changed since it was read, so nothing was written.
            _, version = await self.read_shadow(server, device_id)
            await self._request(
                "PATCH", server, path, body={"version": version + 1, "state": desired}
            )

        for attempt in range(CONFIRM_ATTEMPTS):
            if attempt:
                await asyncio.sleep(CONFIRM_DELAY)
            reported, _ = await self.read_shadow(server, device_id)
            if reported is on:
                return
        raise IotCloudError("the plug did not confirm the change")

    async def energy_usage(self, server: str, device_id: str) -> dict[str, int | float]:
        """Read power and daily/monthly consumption from a metered SMART plug.

        Current firmware often leaves ``current_power`` out of
        ``get_energy_usage``, so live power then comes from ``get_current_power``.
        """
        path = f"/v1/things/{_path_id(device_id)}/usage"
        data = await self._request(
            "POST", server, path, body={"method": "get_energy_usage"}
        )
        readings = energy_readings(data)
        if "power_mw" not in readings:
            try:
                power_mw = current_power_mw(
                    await self._request(
                        "POST", server, path, body={"method": "get_current_power"}
                    )
                )
            except IotCloudError as err:
                if not readings:
                    raise
                _LOGGER.debug("Fallback power read failed for %s: %s", device_id, err)
            else:
                if power_mw is not None:
                    readings["power_mw"] = power_mw
                elif not readings:
                    raise IotCloudError("it returned no valid power reading")
        if not readings:
            raise IotCloudError("it returned no valid energy readings")
        return readings
