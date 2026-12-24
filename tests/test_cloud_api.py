"""Tests for the TP-Link Kasa and Tapo Cloud client.

These cover the bugs found in the upstream audit. `cloud_api` deliberately
depends only on aiohttp + stdlib, so it is testable without Home Assistant.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import ssl
import sys
import types
from pathlib import Path

import aiohttp
import pytest
from yarl import URL

# Load the client without running custom_components/kasa_cloud/__init__.py,
# which requires Home Assistant. A stand-in parent package resolves its imports.
_PACKAGE = types.ModuleType("kasa_client")
_PACKAGE.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components" / "kasa_cloud")
]
sys.modules["kasa_client"] = _PACKAGE
cloud_api = importlib.import_module("kasa_client.cloud_api")
tapo_cloud = importlib.import_module("kasa_client.tapo_cloud")

BASE_URL = cloud_api.BASE_URL
KasaCloudAuthError = cloud_api.KasaCloudAuthError
KasaCloudClient = cloud_api.KasaCloudClient
KasaCloudConnectionError = cloud_api.KasaCloudConnectionError
KasaCloudDevice = cloud_api.KasaCloudDevice
KasaCloudError = cloud_api.KasaCloudError
KasaCloudLegacyApiError = cloud_api.KasaCloudLegacyApiError


# --------------------------------------------------------------------------
# Test doubles
# --------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, payload, status: int = 200, url: str = ""):
        self._payload = payload
        self.status = status
        self._url = url

    async def json(self, content_type=None):
        return self._payload

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=aiohttp.RequestInfo(
                    url=self._url, method="POST", headers=None, real_url=self._url
                ),
                history=(),
                status=self.status,
                message="Server Error",
            )

    async def __aenter__(self):
        # Yield to the event loop so gathered tasks genuinely interleave;
        # without this every "concurrent" call runs start-to-finish in turn.
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Records every request and replays canned responses.

    ``post`` is the legacy API and ``request`` is the IoT cloud.
    """

    def __init__(self, handler, iot=None):
        self._handler = handler
        self._iot = iot
        self.requests: list[dict] = []
        self.iot_requests: list[dict] = []

    def request(
        self, method, url, params=None, json=None, headers=None, ssl=None,
        allow_redirects=True, timeout=None,
    ):
        self.iot_requests.append(
            {"method": method, "url": url, "headers": headers, "ssl": ssl}
        )
        return self._iot(method, url, params, json)

    def post(self, url, json=None, headers=None, timeout=None, allow_redirects=True):
        url = str(url)
        self.requests.append(
            {
                "url": url,
                "json": json,
                "headers": headers or {},
                "allow_redirects": allow_redirects,
            }
        )
        return self._handler(url, json)

    @property
    def methods_called(self) -> list[str]:
        return [r["json"]["method"] for r in self.requests if r["json"]]

    def request_data(self, index: int) -> dict:
        """Decode the double-encoded requestData of the Nth request."""
        return json.loads(self.requests[index]["json"]["params"]["requestData"])


LOGIN_OK = {"error_code": 0, "result": {"token": "TOKEN-ABC123"}}


def sysinfo_response(sysinfo: dict) -> dict:
    return {
        "error_code": 0,
        "result": {"responseData": json.dumps({"system": {"get_sysinfo": sysinfo}})},
    }


def emeter_response(realtime: dict) -> dict:
    return {
        "error_code": 0,
        "result": {"responseData": json.dumps({"emeter": {"get_realtime": realtime}})},
    }


def serve_device_call(payload: dict, sysinfo: dict | None = None) -> dict:
    """Answer a passthrough by looking at what it actually asked for.

    An HS300 poll is a get_sysinfo followed by one emeter call per outlet, so
    fakes must dispatch on content rather than assume a fixed call sequence.
    """
    command = json.loads(payload["params"]["requestData"])
    if "emeter" in command:
        return emeter_response({})
    return sysinfo_response(sysinfo if sysinfo is not None else HS300_SYSINFO)


HS300_SYSINFO = {
    "alias": "UGllciBTdHJpcA==",  # "Pier Strip"
    "model": "HS300(US)",
    "children": [
        {"id": "CHILD0", "alias": "VG9hc3Rlcg==", "state": 0},  # "Toaster"
        {"id": "CHILD1", "alias": "Mount", "state": 1},
    ],
}


def hs300_device(client: KasaCloudClient) -> KasaCloudDevice:
    return KasaCloudDevice(
        {
            "deviceId": "DEV1",
            "alias": "UGllciBTdHJpcA==",
            "deviceType": "IOT.SMARTPLUGSWITCH",
            "deviceModel": "HS300(US)",
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
            "feature": "TIM:ENE",
            "status": 1,
        },
        client,
    )


class UnreachableIot:
    """An IoT cloud that never answers, leaving only the passthrough."""

    async def read_shadow(self, server, device_id):
        raise tapo_cloud.IotCloudError("cannot reach it")


def make_client(handler) -> tuple[KasaCloudClient, FakeSession]:
    session = FakeSession(handler)
    client = KasaCloudClient("user@example.com", "pw", session=session)
    client._iot = UnreachableIot()
    return client, session


# --------------------------------------------------------------------------
# Availability: failures must propagate, not be swallowed
# --------------------------------------------------------------------------

async def test_update_raises_when_cloud_reports_device_offline():
    """A failed poll must raise so the coordinator can mark entities unavailable."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": -20571, "msg": "Device is offline"}, url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)

    with pytest.raises(KasaCloudError):
        await device.update()


async def test_update_clears_cached_state_on_failure():
    """Stale sys_info must not survive a failed poll and be reported as live."""
    state = {"fail": False}

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        if state["fail"]:
            return FakeResponse({"error_code": -20571}, url=url)
        return FakeResponse(serve_device_call(payload), url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)

    await device.update()
    assert device.sys_info != {}

    state["fail"] = True
    with pytest.raises(KasaCloudError):
        await device.update()
    assert device.sys_info == {}


async def test_is_on_is_none_when_state_unknown():
    """Unknown must not be rendered as a confident 'off'."""
    client, _ = make_client(lambda url, payload: FakeResponse(LOGIN_OK, url=url))
    device = hs300_device(client)

    assert device.is_on is None


# --------------------------------------------------------------------------
# Commands must not fail silently
# --------------------------------------------------------------------------

async def test_turn_on_raises_when_command_rejected():
    """A rejected relay command must not report success."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": -20571, "msg": "Device is offline"}, url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)

    with pytest.raises(KasaCloudError):
        await device.turn_on()


# --------------------------------------------------------------------------
# No login storm: re-auth only on genuine auth failures
# --------------------------------------------------------------------------

async def test_offline_device_does_not_trigger_relogin():
    """'Device offline' is not an auth problem and must not re-submit credentials."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": -20571}, url=url)

    client, session = make_client(handler)
    device = hs300_device(client)

    with pytest.raises(KasaCloudError):
        await device.update()

    assert session.methods_called.count("login") == 1


async def test_expired_token_triggers_exactly_one_relogin():
    state = {"expired": True}

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        if state["expired"]:
            state["expired"] = False
            return FakeResponse({"error_code": -20651}, url=url)
        return FakeResponse(serve_device_call(payload), url=url)

    client, session = make_client(handler)
    device = hs300_device(client)

    await device.update()

    assert session.methods_called.count("login") == 2


async def test_bad_credentials_raise_auth_error_and_do_not_retry():
    """Wrong password must surface as an auth error, not an infinite retry."""

    def handler(url, payload):
        return FakeResponse({"error_code": -20601, "msg": "Incorrect email or password"}, url=url)

    client, session = make_client(handler)

    with pytest.raises(KasaCloudAuthError):
        await client.login()

    assert session.methods_called.count("login") == 1


async def test_retired_api_is_distinguishable_from_a_bad_password():
    """-23003 is "App version is too old", not a wrong password.

    v1 returns it for a 2FA-enabled account, and would return it if TP-Link
    retires the legacy API. Reporting it as a credential failure sends the user
    hunting for a password problem that does not exist.
    """

    def handler(url, payload):
        return FakeResponse(
            {"error_code": -23003, "msg": "App version is too old"}, url=url
        )

    client, _ = make_client(handler)

    with pytest.raises(KasaCloudLegacyApiError) as excinfo:
        await client.login()

    # Still an auth error, so HA stops polling and prompts rather than looping.
    assert isinstance(excinfo.value, KasaCloudAuthError)
    message = str(excinfo.value).lower()
    assert "two-step" in message
    assert "legacy" in message
    assert "credential" not in message


async def test_plain_bad_password_is_not_reported_as_a_retired_api():
    def handler(url, payload):
        return FakeResponse({"error_code": -20601}, url=url)

    client, _ = make_client(handler)

    with pytest.raises(KasaCloudAuthError) as excinfo:
        await client.login()
    assert not isinstance(excinfo.value, KasaCloudLegacyApiError)


async def test_transport_failure_raises_connection_error():
    def handler(url, payload):
        return FakeResponse({}, status=503, url=url)

    client, _ = make_client(handler)

    with pytest.raises(KasaCloudConnectionError):
        await client.login()


# --------------------------------------------------------------------------
# Token hygiene
# --------------------------------------------------------------------------

async def test_token_absent_from_connection_error_message():
    """The session token must never reach a log line via an exception string."""
    state = {"logged_in": False}

    def handler(url, payload):
        if payload["method"] == "login":
            state["logged_in"] = True
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({}, status=500, url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)

    with pytest.raises(KasaCloudError) as excinfo:
        await device.update()

    assert state["logged_in"]
    assert "TOKEN-ABC123" not in str(excinfo.value)
    assert "TOKEN-ABC123" not in repr(excinfo.value)


async def test_token_sent_in_request_body_not_in_url():
    """The v1 API reads the token from `params.token`.

    It also accepts `?token=`, but that leaks it into every proxy log and into
    `ClientResponseError.__str__`. It does not accept an Authorization header,
    so sending one there authenticates nothing.
    """

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(serve_device_call(payload), url=url)

    client, session = make_client(handler)
    device = hs300_device(client)
    await device.update()

    passthrough = session.requests[-1]
    assert passthrough["json"]["params"]["token"] == "TOKEN-ABC123"
    assert "TOKEN-ABC123" not in passthrough["url"]
    assert "Authorization" not in passthrough["headers"]


async def test_login_request_does_not_carry_a_token():
    """Re-login must not present the stale token it is replacing."""
    state = {"expired": True}

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        if state["expired"]:
            state["expired"] = False
            return FakeResponse({"error_code": -20651}, url=url)
        return FakeResponse(serve_device_call(payload), url=url)

    client, session = make_client(handler)
    await hs300_device(client).update()

    logins = [r for r in session.requests if r["json"]["method"] == "login"]
    assert len(logins) == 2
    for login in logins:
        assert "token" not in login["json"]["params"]


async def test_redirects_are_refused():
    """A 307 replays the body — for `login`, the cleartext password."""

    def handler(url, payload):
        return FakeResponse({}, status=307, url=url)

    client, session = make_client(handler)

    with pytest.raises(KasaCloudConnectionError):
        await client.login()

    assert session.requests[0]["allow_redirects"] is False


# --------------------------------------------------------------------------
# appServerUrl is untrusted input
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "hostile_url",
    [
        "http://use1-wap.tplinkcloud.com",          # downgraded to cleartext
        "https://evil.example.com",                 # foreign host
        "https://tplinkcloud.com.evil.net",         # suffix confusion
        "https://wap.tplinkcloud.com@evil.com/x",   # userinfo masquerade
        "https://someone@use1-wap.tplinkcloud.com", # in-zone, but userinfo set
        "https://use1-wap.tplinkcloud.com:22",      # port smuggling
        "https://wap.tplinkcloud.com.",             # trailing dot
        "https://[::1]/",                           # loopback
    ],
)
async def test_untrusted_app_server_url_is_rejected(hostile_url):
    """A URL taken from a response body must not receive our token."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(sysinfo_response(HS300_SYSINFO), url=url)

    client, session = make_client(handler)
    info = hs300_device(client).device_info
    info["appServerUrl"] = hostile_url
    device = KasaCloudDevice(info, client)

    await device.update()

    for request in session.requests:
        assert hostile_url not in request["url"]
        assert request["url"].startswith(BASE_URL)


async def test_regional_endpoint_is_rebuilt_not_passed_through():
    """Query and fragment from a response-supplied URL must not survive."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(serve_device_call(payload), url=url)

    client, session = make_client(handler)
    info = hs300_device(client).device_info
    info["appServerUrl"] = "https://use1-wap.tplinkcloud.com/api?spoof=1#frag"
    device = KasaCloudDevice(info, client)

    await device.update()

    url = session.requests[-1]["url"]
    assert url.startswith("https://use1-wap.tplinkcloud.com/api?termID=")
    assert "spoof" not in url
    assert "frag" not in url


async def test_device_error_code_is_not_mistaken_for_bad_credentials():
    """Only a login reply can tell us the password is wrong.

    Misclassifying a device-level code would stop polling the whole account and
    prompt the user to re-enter a password that was never wrong.
    """

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        # -20601 is a credential code, but the login that produced our token
        # already succeeded, so arriving here it cannot mean "wrong password".
        return FakeResponse({"error_code": -20601}, url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)

    with pytest.raises(KasaCloudError) as excinfo:
        await device.update()
    assert not isinstance(excinfo.value, KasaCloudAuthError)


async def test_legitimate_regional_endpoint_is_used():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(sysinfo_response(HS300_SYSINFO), url=url)

    client, session = make_client(handler)
    device = hs300_device(client)
    await device.update()

    assert session.requests[-1]["url"].startswith("https://use1-wap.tplinkcloud.com")


# --------------------------------------------------------------------------
# Base64 aliases (upstream issue #2)
# --------------------------------------------------------------------------

def test_base64_alias_is_decoded():
    client, _ = make_client(lambda url, payload: None)
    device = hs300_device(client)

    assert device.alias == "Pier Strip"


def test_plain_alias_is_left_alone():
    client, _ = make_client(lambda url, payload: None)
    info = hs300_device(client).device_info
    info["alias"] = "Observatory Pier"
    device = KasaCloudDevice(info, client)

    assert device.alias == "Observatory Pier"


# --------------------------------------------------------------------------
# HS300: child outlets must not freeze, and must report energy
# --------------------------------------------------------------------------

async def test_child_state_follows_latest_poll():
    """Regression: children were bound to the setup-time sys_info dict forever."""
    flipped = json.loads(json.dumps(HS300_SYSINFO))
    flipped["children"][0]["state"] = 1
    state = {"sysinfo": HS300_SYSINFO}

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(serve_device_call(payload, state["sysinfo"]), url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)

    await device.update()
    child = device.children[0]
    assert child.is_on is False

    state["sysinfo"] = flipped
    await device.update()
    assert child.is_on is True, "child state is stale after a fresh poll"


async def test_child_alias_is_decoded():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(sysinfo_response(HS300_SYSINFO), url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)
    await device.update()

    assert [c.alias for c in device.children] == ["Toaster", "Mount"]


async def test_child_command_includes_child_context():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(sysinfo_response(HS300_SYSINFO), url=url)

    client, session = make_client(handler)
    device = hs300_device(client)
    await device.update()

    await device.children[0].turn_on()

    sent = session.request_data(-1)
    assert sent["context"]["child_ids"] == ["CHILD0"]
    assert sent["system"]["set_relay_state"]["state"] == 1


def test_hs300_reports_emeter_by_model():
    """'HS300' matches none of the substrings the audit flagged."""
    client, _ = make_client(lambda url, payload: None)

    assert hs300_device(client).has_emeter is True


def test_emeter_detected_from_sysinfo_feature_flag():
    """A metered model we do not list must still be detected via `feature`.

    The flag lives in get_sysinfo, not in the cloud's device list, so this uses
    a model matching no prefix to actually exercise that branch.
    """
    client, _ = make_client(lambda url, payload: None)
    device = KasaCloudDevice(
        {"deviceId": "NEW1", "deviceModel": "KP999(US)", "deviceType": "IOT.SMARTPLUGSWITCH"},
        client,
    )
    assert device.has_emeter is False

    device.sys_info = {"relay_state": 1, "feature": "TIM:ENE"}
    assert device.has_emeter is True


def test_bulb_model_is_not_treated_as_emeter_device():
    """KL125 contains '125' but has no energy meter."""
    client, _ = make_client(lambda url, payload: None)
    device = KasaCloudDevice(
        {"deviceId": "B1", "deviceModel": "KL125(US)", "deviceType": "IOT.SMARTBULB", "feature": "TIM"},
        client,
    )

    assert device.has_emeter is False


async def test_child_emeter_is_fetched_per_outlet():
    """HS300 energy lives per child and needs a child_ids context."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        data = json.loads(payload["params"]["requestData"])
        if "emeter" in data:
            child = data["context"]["child_ids"][0]
            watts = {"CHILD0": 12.5, "CHILD1": 40.0}[child]
            return FakeResponse(emeter_response({"power_mw": int(watts * 1000)}), url=url)
        return FakeResponse(sysinfo_response(HS300_SYSINFO), url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)

    await device.update()

    assert device.children[0].emeter_realtime["power_mw"] == 12500
    assert device.children[1].emeter_realtime["power_mw"] == 40000


# --------------------------------------------------------------------------
# The device's own err_code, inside an otherwise successful envelope
# --------------------------------------------------------------------------

async def test_device_level_rejection_is_not_reported_as_success():
    """`error_code: 0` only means the *cloud* accepted the request."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(
            {
                "error_code": 0,
                "result": {
                    "responseData": json.dumps(
                        {"system": {"set_relay_state": {"err_code": -3, "err_msg": "invalid argument"}}}
                    )
                },
            },
            url=url,
        )

    client, _ = make_client(handler)
    device = hs300_device(client)

    with pytest.raises(KasaCloudError, match="err_code=-3"):
        await device.turn_on()


async def test_child_outlet_rejection_is_not_reported_as_success():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        command = json.loads(payload["params"]["requestData"])
        if "system" in command and "set_relay_state" in command["system"]:
            return FakeResponse(
                {
                    "error_code": 0,
                    "result": {
                        "responseData": json.dumps(
                            {"system": {"set_relay_state": {"err_code": -3}}}
                        )
                    },
                },
                url=url,
            )
        return FakeResponse(serve_device_call(payload), url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)
    await device.update()

    with pytest.raises(KasaCloudError):
        await device.children[0].turn_on()


# --------------------------------------------------------------------------
# Energy is secondary: a failed read must not discard good state
# --------------------------------------------------------------------------

async def test_failed_energy_read_keeps_device_state():
    """One flaky emeter call must not blank all six outlets."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        command = json.loads(payload["params"]["requestData"])
        if "emeter" in command:
            return FakeResponse({"error_code": -20571}, url=url)
        return FakeResponse(sysinfo_response(HS300_SYSINFO), url=url)

    client, _ = make_client(handler)
    device = hs300_device(client)

    await device.update()  # must not raise

    assert device.sys_info != {}
    assert device.children[0].is_on is False
    assert device.children[0].emeter_realtime == {}


async def test_energy_is_not_polled_when_not_requested():
    """State polls far more often than energy; 6 outlets = 6 extra calls."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(serve_device_call(payload), url=url)

    client, session = make_client(handler)
    device = hs300_device(client)

    await device.update(include_emeter=False)

    commands = [
        json.loads(r["json"]["params"]["requestData"])
        for r in session.requests
        if r["json"]["method"] == "passthrough"
    ]
    assert len(commands) == 1
    assert "emeter" not in commands[0]


async def test_energy_poll_costs_one_call_per_outlet():
    """Pins the cloud budget so it cannot regress silently."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(serve_device_call(payload), url=url)

    client, session = make_client(handler)
    await hs300_device(client).update(include_emeter=True)

    passthroughs = [r for r in session.requests if r["json"]["method"] == "passthrough"]
    assert len(passthroughs) == 3  # 1 sysinfo + 1 per child outlet


# --------------------------------------------------------------------------
# The login storm must be able to terminate
# --------------------------------------------------------------------------

async def test_persistently_refused_token_becomes_an_auth_error():
    """If a *fresh* token is refused, retrying can only hammer the endpoint.

    Escalating to an auth error is what lets Home Assistant stop polling and
    ask for reauthentication instead of looping forever.
    """

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": -20651}, url=url)

    client, session = make_client(handler)
    device = hs300_device(client)

    with pytest.raises(KasaCloudAuthError):
        await device.update()

    # Two logins at most: the initial one and a single refresh attempt.
    assert session.methods_called.count("login") == 2


async def test_repeated_login_failures_stop_rather_than_retry_forever():
    def handler(url, payload):
        return FakeResponse({"error_code": -20004, "msg": "rate limited"}, url=url)

    client, session = make_client(handler)

    for _ in range(6):
        with pytest.raises(KasaCloudError):
            await client.login()

    # Capped, not one attempt per call.
    assert session.methods_called.count("login") == 3


def plain_plugs(client: KasaCloudClient, count: int = 3) -> list[KasaCloudDevice]:
    return [
        KasaCloudDevice(
            {
                "deviceId": f"PLUG{index}",
                "deviceType": "IOT.SMARTPLUGSWITCH",
                "deviceModel": "HS103(US)",
            },
            client,
        )
        for index in range(count)
    ]


async def test_cold_start_with_many_devices_logs_in_once():
    """N devices starting together must not fire N simultaneous logins."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(sysinfo_response({"relay_state": 1}), url=url)

    client, session = make_client(handler)
    devices = plain_plugs(client)

    await asyncio.gather(*(device.update() for device in devices))

    assert session.methods_called.count("login") == 1


async def test_shared_token_expiry_causes_a_single_relogin():
    """A token expiry is global, so one refresh must serve every device.

    Without a lock and a token generation, each device would notice
    independently and start its own login with the same credentials.
    """
    server = {"valid": "TOKEN-ABC123", "issued": 0}

    def handler(url, payload):
        if payload["method"] == "login":
            server["issued"] += 1
            server["valid"] = f"FRESH-{server['issued']}"
            return FakeResponse(
                {"error_code": 0, "result": {"token": server["valid"]}}, url=url
            )
        if payload["params"].get("token") != server["valid"]:
            return FakeResponse({"error_code": -20651}, url=url)
        return FakeResponse(sysinfo_response({"relay_state": 1}), url=url)

    client, session = make_client(handler)
    # Start from a token the server no longer accepts.
    client._token = "STALE"
    client._token_generation = 1
    devices = plain_plugs(client)

    await asyncio.gather(*(device.update() for device in devices))

    assert session.methods_called.count("login") == 1
    assert all(device.is_on is True for device in devices)


# --------------------------------------------------------------------------
# The account holds more than this integration can drive
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("device_type", "supported"),
    [
        ("IOT.SMARTPLUGSWITCH", True),   # plugs, wall switches, strips, dimmers
        ("IOT.SMARTBULB", True),
        ("SMART.TAPOPLUG", False),       # Tapo: different protocol entirely
        ("SMART.TAPOBULB", False),
        ("SMART.IPCAMERA", False),       # e.g. a Tapo C325WB
        ("IOT.IPCAMERA", False),         # Kasa camera: no relay to control
        ("SMART.KASAPLUG", False),       # newer Kasa hardware on the SMART stack
        ("", False),
    ],
)
def test_only_controllable_device_types_are_supported(device_type, supported):
    """getDeviceList returns the whole account, cameras and Tapo included.

    Anything this code cannot actually control must not become a device: it
    would be permanently unavailable and would still cost a cloud call on
    every poll.
    """
    client, _ = make_client(lambda url, payload: None)
    device = KasaCloudDevice({"deviceId": "X", "deviceType": device_type}, client)

    assert device.is_supported is supported


async def test_unsupported_devices_are_dropped_from_get_devices():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(
            {
                "error_code": 0,
                "result": {
                    "deviceList": [
                        {"deviceId": "STRIP", "deviceType": "IOT.SMARTPLUGSWITCH"},
                        {"deviceId": "CAM", "deviceType": "SMART.IPCAMERA"},
                        {"deviceId": "TAPO", "deviceType": "SMART.TAPOPLUG"},
                    ]
                },
            },
            url=url,
        )

    client, _ = make_client(handler)

    devices = await client.get_devices()

    assert [device.device_id for device in devices] == ["STRIP"]


# --------------------------------------------------------------------------
# Sign-ins select the account; the device type determines its commands
# --------------------------------------------------------------------------

TapoCloudDevice = cloud_api.TapoCloudDevice
KasaEP25CloudDevice = cloud_api.KasaEP25CloudDevice

MIXED_DEVICE_LIST = {
    "error_code": 0,
    "result": {
        "deviceList": [
            {"deviceId": "STRIP", "deviceType": "IOT.SMARTPLUGSWITCH"},
            {
                "deviceId": "EP25-LEGACY",
                "deviceType": "IOT.SMARTPLUGSWITCH",
                "deviceModel": "EP25(US)",
            },
            {
                "deviceId": "EP25-SMART",
                "deviceType": "SMART.KASAPLUG",
                "deviceModel": "EP25(US)",
                "appServerUrl": "https://use1-wap.tplinkcloud.com",
                "status": 1,
            },
            {
                "deviceId": "OTHER-SMART",
                "deviceType": "SMART.KASAPLUG",
                "deviceModel": "KP125M",
            },
            {
                "deviceId": "TAPO",
                "deviceType": "SMART.TAPOPLUG",
                "deviceModel": "P100",
                "appServerUrl": "https://use1-wap.tplinkcloud.com",
                "status": 1,
            },
            {"deviceId": "BULB", "deviceType": "SMART.TAPOBULB"},
            {"deviceId": "CAM", "deviceType": "SMART.IPCAMERA"},
        ]
    },
}


def smart_response(result: dict | None = None, error_code: int = 0) -> dict:
    reply = {"error_code": error_code}
    if result is not None:
        reply["result"] = result
    return {"error_code": 0, "result": {"responseData": json.dumps(reply)}}


def make_tapo_client(handler) -> tuple[KasaCloudClient, FakeSession]:
    session = FakeSession(handler)
    client = KasaCloudClient(
        "user@example.com", "pw", session=session, account_type="tapo"
    )
    client._iot = UnreachableIot()
    return client, session


@pytest.mark.parametrize(
    ("account_type", "app_type", "device_ids"),
    [
        ("kasa", "Kasa_Android", ["STRIP", "EP25-LEGACY", "EP25-SMART"]),
        ("tapo", "Tapo_Android", ["TAPO"]),
    ],
)
async def test_each_sign_in_uses_its_app_and_keeps_only_its_devices(
    account_type, app_type, device_ids
):
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(MIXED_DEVICE_LIST, url=url)

    session = FakeSession(handler)
    client = KasaCloudClient(
        "user@example.com", "pw", session=session, account_type=account_type
    )

    devices = await client.get_devices()

    assert session.requests[0]["json"]["params"]["appType"] == app_type
    assert [device.device_id for device in devices] == device_ids


def test_unknown_account_type_is_refused():
    with pytest.raises(ValueError):
        KasaCloudClient("user@example.com", "pw", session=None, account_type="hue")


async def test_tapo_plug_is_polled_and_switched_with_tapo_commands():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        if payload["method"] == "getDeviceList":
            return FakeResponse(MIXED_DEVICE_LIST, url=url)
        command = json.loads(payload["params"]["requestData"])
        if command["method"] == "get_device_info":
            return FakeResponse(
                smart_response(
                    {
                        "device_on": True,
                        "nickname": "S2l0Y2hlbg==",  # "Kitchen"
                        "fw_ver": "1.2.3",
                        "rssi": -50,
                    }
                ),
                url=url,
            )
        return FakeResponse(smart_response(), url=url)

    client, session = make_tapo_client(handler)
    (plug,) = await client.get_devices()

    await plug.update()
    await plug.turn_off()

    assert isinstance(plug, TapoCloudDevice)
    assert plug.is_on is True
    assert plug.alias == "Kitchen"
    assert plug.hw_info["sw_ver"] == "1.2.3"
    assert plug.rssi == -50
    assert not (plug.is_bulb or plug.has_children or plug.has_emeter)
    assert plug.led_status is None

    passthroughs = [r for r in session.requests if r["json"]["method"] == "passthrough"]
    assert [json.loads(r["json"]["params"]["requestData"]) for r in passthroughs] == [
        {"method": "get_device_info"},
        {"method": "set_device_info", "params": {"device_on": False}},
    ]
    assert all(
        r["url"].startswith("https://use1-wap-gw.tplinkcloud.com/?") for r in passthroughs
    )


@pytest.mark.parametrize(
    ("model", "metered"),
    [
        ("P115", True),
        ("P115(US)", True),
        ("p115(eu)", True),
        ("P100", False),
        ("P115M", False),
        ("P1150", False),
        ("", False),
    ],
)
def test_tapo_energy_monitoring_is_limited_to_p115(model, metered):
    client, _ = make_tapo_client(lambda url, payload: None)
    plug = TapoCloudDevice({"deviceId": "TAPO", "deviceModel": model}, client)
    assert plug.has_emeter is metered


async def test_p115_energy_over_passthrough_resets_and_clears_failed_reads(caplog):
    replies = iter(
        [
            smart_response(
                {"current_power": 26219, "today_energy": 1234, "month_energy": 45678}
            ),
            smart_response({"current_power": 0, "today_energy": 0, "month_energy": 0}),
            smart_response(error_code=-1008),
        ]
    )

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        command = json.loads(payload["params"]["requestData"])
        if command["method"] == "get_device_info":
            return FakeResponse(smart_response({"device_on": True}), url=url)
        assert command["method"] == "get_energy_usage"
        return FakeResponse(next(replies), url=url)

    client, session = make_tapo_client(handler)
    plug = TapoCloudDevice(
        {
            "deviceId": "TAPO",
            "deviceModel": "P115(US)",
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
        client,
    )

    await plug.update()
    assert plug.emeter_realtime == {
        "power_mw": 26219, "today_wh": 1234, "month_wh": 45678
    }
    await plug.update(include_emeter=False)
    assert plug.emeter_realtime["today_wh"] == 1234
    await plug.update()
    assert plug.emeter_realtime == {"power_mw": 0, "today_wh": 0, "month_wh": 0}
    with caplog.at_level("DEBUG", logger=cloud_api.__name__):
        await plug.update()
    assert plug.emeter_realtime == {}
    assert plug.is_on is True
    assert "Energy read failed" in caplog.text
    methods = [
        json.loads(request["json"]["params"]["requestData"])["method"]
        for request in session.requests
        if request["json"]["method"] == "passthrough"
    ]
    assert methods.count("get_device_info") == 4
    assert methods.count("get_energy_usage") == 3


async def test_p115_passthrough_reads_power_from_get_current_power():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        method = json.loads(payload["params"]["requestData"])["method"]
        replies = {
            "get_device_info": {"device_on": True},
            "get_energy_usage": {"today_energy": 55, "month_energy": 2500},
            "get_current_power": {"current_power": 7},
        }
        return FakeResponse(smart_response(replies[method]), url=url)

    client, _ = make_tapo_client(handler)
    plug = TapoCloudDevice({"deviceId": "TAPO", "deviceModel": "P115"}, client)

    await plug.update()

    assert plug.emeter_realtime == {"power_mw": 7000, "today_wh": 55, "month_wh": 2500}


async def test_p115_energy_auth_failure_is_not_swallowed():
    logins = 0

    def handler(url, payload):
        nonlocal logins
        if payload["method"] == "login":
            logins += 1
            return FakeResponse(LOGIN_OK if logins == 1 else {"error_code": -20601}, url=url)
        command = json.loads(payload["params"]["requestData"])
        if command["method"] == "get_device_info":
            return FakeResponse(smart_response({"device_on": True}), url=url)
        assert command["method"] == "get_energy_usage"
        return FakeResponse({"error_code": -20651}, url=url)

    client, _ = make_tapo_client(handler)
    plug = TapoCloudDevice({"deviceId": "TAPO", "deviceModel": "P115"}, client)
    plug._emeter_realtime = {"today_wh": 123}

    with pytest.raises(KasaCloudAuthError):
        await plug.update()
    assert plug.emeter_realtime == {}
    assert logins == 2


async def test_tapo_device_rejection_raises_and_clears_state():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(smart_response(error_code=-1008), url=url)

    client, _ = make_tapo_client(handler)
    plug = TapoCloudDevice({"deviceId": "TAPO", "deviceType": "SMART.TAPOPLUG"}, client)
    plug.sys_info = {"device_on": True}

    with pytest.raises(KasaCloudError, match="-1008"):
        await plug.update()
    assert plug.sys_info == {}
    assert plug.is_on is None

    with pytest.raises(KasaCloudError, match="-1008"):
        await plug.turn_on()


async def test_tapo_does_not_treat_a_kasa_reply_as_a_successful_write():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(sysinfo_response({"relay_state": 1}), url=url)

    client, _ = make_tapo_client(handler)
    plug = TapoCloudDevice({"deviceId": "TAPO"}, client)

    with pytest.raises(KasaCloudError, match="SMART device status"):
        await plug.turn_on()


async def test_tapo_rejects_a_state_reply_without_a_boolean_on_off_value():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(smart_response({"device_on": "false"}), url=url)

    client, _ = make_tapo_client(handler)
    plug = TapoCloudDevice({"deviceId": "TAPO"}, client)
    plug.sys_info = {"device_on": True}

    with pytest.raises(KasaCloudError, match="no valid on/off state"):
        await plug.update()
    assert plug.is_on is None


async def test_smart_ep25_uses_kasa_sign_in_and_smart_switch_and_energy_commands():
    state = False

    def handler(url, payload):
        nonlocal state
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        if payload["method"] == "getDeviceList":
            return FakeResponse(MIXED_DEVICE_LIST, url=url)
        assert payload["params"]["deviceId"] == "EP25-SMART"
        assert url.startswith("https://use1-wap-gw.tplinkcloud.com/?")
        command = json.loads(payload["params"]["requestData"])
        if command["method"] == "get_device_info":
            return FakeResponse(smart_response({"device_on": state}), url=url)
        if command["method"] == "get_energy_usage":
            return FakeResponse(
                smart_response(
                    {"current_power": 26219, "today_energy": 3, "month_energy": 1250}
                ),
                url=url,
            )
        assert command["method"] == "set_device_info"
        state = command["params"]["device_on"]
        return FakeResponse(smart_response(), url=url)

    client, session = make_client(handler)
    _, legacy, plug = await client.get_devices()

    await plug.update()
    assert plug.is_on is False
    assert plug.emeter_realtime == {"power_mw": 26219, "today_wh": 3, "month_wh": 1250}
    await plug.turn_on()
    await plug.update(include_emeter=False)
    assert plug.is_on is True
    await plug.turn_off()
    await plug.update(include_emeter=False)
    assert plug.is_on is False

    assert legacy.has_emeter
    assert session.requests[0]["json"]["params"]["appType"] == "Kasa_Android"
    methods = [session.request_data(i)["method"] for i in range(2, len(session.requests))]
    assert methods == [
        "get_device_info",
        "get_energy_usage",
        "set_device_info",
        "get_device_info",
        "set_device_info",
        "get_device_info",
    ]


async def test_smart_ep25_clears_failed_energy_readings_without_losing_switch_state():
    energy_replies = iter(
        [
            smart_response({"current_power": 0, "today_energy": 0, "month_energy": 250}),
            smart_response({}),
        ]
    )

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        if payload["method"] == "getDeviceList":
            return FakeResponse(MIXED_DEVICE_LIST, url=url)
        command = json.loads(payload["params"]["requestData"])
        if command["method"] == "get_device_info":
            return FakeResponse(smart_response({"device_on": True}), url=url)
        if command["method"] == "get_current_power":
            return FakeResponse(smart_response({}), url=url)
        assert command["method"] == "get_energy_usage"
        return FakeResponse(next(energy_replies), url=url)

    client, _ = make_client(handler)
    _, _, plug = await client.get_devices()
    await plug.update()
    assert plug.emeter_realtime == {"power_mw": 0, "today_wh": 0, "month_wh": 250}

    await plug.update()
    assert plug.is_on is True
    assert plug.emeter_realtime == {}


async def test_smart_plug_falls_back_to_app_server_and_remembers_it():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        if "-gw." in url:
            return FakeResponse({"error_code": -20571, "msg": "Device is offline"}, url=url)
        return FakeResponse(smart_response({"device_on": True}), url=url)

    client, session = make_client(handler)
    plug = KasaEP25CloudDevice(
        {
            "deviceId": "EP25-SMART",
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
            "status": 0,
        },
        client,
    )

    await plug.update(include_emeter=False)
    await plug.update(include_emeter=False)

    hosts = [URL(r["url"]).host for r in session.requests[1:]]
    assert hosts == [
        "use1-wap-gw.tplinkcloud.com",
        "use1-wap.tplinkcloud.com",
        "use1-wap.tplinkcloud.com",
    ]
    # The listed status says offline, but the device answered.
    assert plug.is_connected is True


async def test_smart_plug_reports_offline_when_every_route_refuses():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": -20571, "msg": "Device is offline"}, url=url)

    client, session = make_client(handler)
    plug = KasaEP25CloudDevice({"deviceId": "EP25-SMART", "status": 1}, client)
    plug.sys_info = {"device_on": True}

    with pytest.raises(KasaCloudError, match="-20571"):
        await plug.update()

    assert [URL(r["url"]).host for r in session.requests[1:]] == [
        "wap-gw.tplinkcloud.com",
        "wap.tplinkcloud.com",
    ]
    assert plug.is_connected is False


async def test_smart_plug_does_not_resend_after_a_device_level_rejection():
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(smart_response(error_code=-1008), url=url)

    client, session = make_client(handler)
    plug = KasaEP25CloudDevice({"deviceId": "EP25-SMART"}, client)

    with pytest.raises(KasaCloudError, match="-1008"):
        await plug.turn_on()
    assert len(session.requests) == 2


# --------------------------------------------------------------------------
# SMART plugs through the IoT cloud
# --------------------------------------------------------------------------

TPLINK_ROOT_SHA256 = "8b54f0364e840fb010d517324725f0d30245d35b45f9be4b6e50b84f03fdec19"


class FakeIot:
    """The IoT cloud's view of a plug: its shadow, status and power draw."""

    def __init__(self, *, status=1, obeys=True, usage=None, moves=0):
        self.on = False
        self.version = 7
        self.status = status
        self.obeys = obeys
        self.usage = usage or {
            "get_energy_usage": {"energy_usage": {"current_power": 12345}}
        }
        self.moves = moves  # reads after which someone else changes the shadow
        self.writes: list[dict] = []

    def __call__(self, method, url, params, body):
        path = URL(url).path
        if path == "/v1/things":
            return FakeResponse(
                {
                    "data": [
                        {"thingName": name, "status": self.status}
                        for name in ("PLUG", "EP25-SMART")
                    ]
                }
            )
        if path == "/v1/things/shadows":
            shadow = {
                "thingName": params["thingNames"],
                "version": self.version,
                "state": {"reported": {"on": self.on}},
            }
            if self.moves:
                self.moves -= 1
                self.version += 1
            return FakeResponse({"shadows": [shadow]})
        if path.endswith("/usage"):
            return FakeResponse(
                self.usage.get(body["method"], {"code": -40210, "message": "unsupported"})
            )
        assert method == "PATCH"
        self.writes.append(body)
        if body["version"] != self.version + 1:
            return FakeResponse({"code": 11000, "message": "conflict"}, status=409)
        self.version = body["version"]
        if self.obeys:
            self.on = body["state"]["desired"]["on"]
        return FakeResponse({"version": self.version})


def iot_plug(iot, device=TapoCloudDevice):
    """A plug whose passthrough refuses it, as the Kasa cloud does."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": -20571, "msg": "Device is offline"}, url=url)

    session = FakeSession(handler, iot)
    client = KasaCloudClient(
        "user@example.com", "pw", session=session, account_type="tapo"
    )
    return device({"deviceId": "PLUG", "deviceRegion": "us-east-1"}, client), session


async def test_smart_plug_is_read_and_switched_through_the_iot_cloud():
    iot = FakeIot(
        usage={
            "get_energy_usage": {
                "energy_usage": {
                    "current_power": 12345,
                    "today_energy": 0,
                    "month_energy": 1234,
                }
            }
        }
    )

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        assert payload["method"] == "getDeviceList"
        return FakeResponse(MIXED_DEVICE_LIST, url=url)

    session = FakeSession(handler, iot)
    client = KasaCloudClient("user@example.com", "pw", session=session)
    _, _, plug = await client.get_devices()

    await plug.update()
    assert (plug.is_on, plug.is_connected) == (False, True)
    assert plug.emeter_realtime == {"power_mw": 12345, "today_wh": 0, "month_wh": 1234}
    await plug.turn_on()
    await plug.update(include_emeter=False)
    assert plug.is_on is True
    assert iot.writes == [{"version": 8, "state": {"desired": {"on": True}}}]

    logins = [
        r["json"]["params"] for r in session.requests if r["json"]["method"] == "login"
    ]
    assert [p["appType"] for p in logins] == ["Kasa_Android", "Tapo_Android"]
    assert logins[0]["terminalUUID"] != logins[1]["terminalUUID"]
    request = session.iot_requests[0]
    assert URL(request["url"]).host == "use1-app-server.iot.i.tplinknbu.com"
    assert request["headers"]["Authorization"] == "ut|TOKEN-ABC123"
    assert request["headers"]["app-cid"].endswith(logins[1]["terminalUUID"])
    context = request["ssl"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert TPLINK_ROOT_SHA256 in [
        hashlib.sha256(der).hexdigest()
        for der in context.get_ca_certs(binary_form=True)
    ]


async def test_unconfirmed_iot_switch_fails_without_being_resent(monkeypatch):
    monkeypatch.setattr(tapo_cloud, "CONFIRM_DELAY", 0)
    iot = FakeIot(obeys=False)
    plug, session = iot_plug(iot)

    with pytest.raises(KasaCloudError, match="did not confirm"):
        await plug.turn_on()
    assert len(iot.writes) == 1
    assert "passthrough" not in session.methods_called


async def test_iot_switch_retries_once_when_the_shadow_has_moved_on():
    iot = FakeIot(moves=1)
    plug, _ = iot_plug(iot)

    await plug.turn_on()

    assert [write["version"] for write in iot.writes] == [8, 9]
    assert iot.on is True


async def test_plug_the_iot_cloud_lists_as_offline_is_unavailable():
    plug, _ = iot_plug(FakeIot(status=0))

    with pytest.raises(KasaCloudError, match="the plug is offline.*-20571"):
        await plug.update()
    assert plug.is_connected is False


@pytest.mark.parametrize("device", [TapoCloudDevice, KasaEP25CloudDevice])
@pytest.mark.parametrize(
    ("energy", "power", "expected"),
    [
        ({}, {"current_power": 12}, {"power_mw": 12000}),
        (
            {"today_energy": 55, "month_energy": 2500},
            {"current_power": 0},
            {"power_mw": 0, "today_wh": 55, "month_wh": 2500},
        ),
        (
            {"today_energy": 55, "month_energy": 2500},
            {"code": 123, "message": "Unavailable"},
            {"today_wh": 55, "month_wh": 2500},
        ),
    ],
)
async def test_smart_iot_power_fallback_preserves_energy_totals(
    device, energy, power, expected
):
    usage = {"get_energy_usage": energy, "get_current_power": power}
    plug, session = iot_plug(FakeIot(usage=usage), device=device)
    plug.device_info["deviceModel"] = "P115" if device is TapoCloudDevice else "EP25"

    await plug.update()

    assert plug.emeter_realtime == expected
    assert plug.is_connected
    assert sum(request["url"].endswith("/usage") for request in session.iot_requests) == 2


@pytest.mark.parametrize("wrapped", [False, True])
async def test_p115_energy_is_read_through_the_iot_cloud(wrapped):
    readings = {"current_power": 26219, "today_energy": 1234, "month_energy": 45678}
    data = (
        {"result": {"get_energy_usage": {"energy_usage": readings}}}
        if wrapped else readings
    )
    iot = FakeIot(usage={"get_energy_usage": data})
    plug, session = iot_plug(iot)
    plug.device_info["deviceModel"] = "P115(EU)"

    await plug.update()

    assert plug.emeter_realtime == {
        "power_mw": 26219, "today_wh": 1234, "month_wh": 45678
    }
    await plug.update(include_emeter=False)
    assert sum(request["url"].endswith("/usage") for request in session.iot_requests) == 1
    assert "passthrough" not in session.methods_called


@pytest.mark.parametrize("bad_reading", [None, True, -1, "12", float("nan"), float("inf")])
async def test_p115_invalid_or_missing_fields_do_not_become_zero(bad_reading):
    readings = {
        "current_power": bad_reading, "today_energy": 0, "month_energy": bad_reading
    }
    iot = FakeIot(usage={"get_energy_usage": {"energy_usage": readings}})
    plug, _ = iot_plug(iot)
    plug.device_info["deviceModel"] = "P115"
    plug._emeter_realtime = {"power_mw": 26219, "today_wh": 1234, "month_wh": 45678}

    await plug.update()

    assert plug.emeter_realtime == {"today_wh": 0}
    assert plug.is_on is False


@pytest.mark.parametrize("reply", [{}, {"code": 123, "message": "Unavailable"}])
async def test_p115_iot_energy_failure_keeps_switch_state_but_not_old_readings(reply, caplog):
    iot = FakeIot(usage={"get_energy_usage": reply})
    plug, _ = iot_plug(iot)
    plug.device_info["deviceModel"] = "P115"
    plug._emeter_realtime = {"today_wh": 1234}

    with caplog.at_level("DEBUG", logger=cloud_api.__name__):
        await plug.update()

    assert plug.emeter_realtime == {}
    assert plug.is_on is False
    assert plug.is_connected is True
    assert "Energy read failed" in caplog.text


async def test_refused_iot_token_is_renewed_once_not_on_every_poll():
    def refuse(method, url, params, body):
        return FakeResponse({"code": 10000, "message": "invalid token"}, status=401)

    plug, session = iot_plug(refuse)

    for _ in range(3):
        with pytest.raises(KasaCloudError, match="HTTP 401"):
            await plug.update()
    assert session.methods_called.count("login") == 2


async def test_refused_tapo_sign_in_does_not_reauthenticate_a_kasa_account():
    def handler(url, payload):
        if payload["method"] == "login":
            if payload["params"]["appType"] == "Tapo_Android":
                return FakeResponse({"error_code": -20601}, url=url)
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": -20571, "msg": "Device is offline"}, url=url)

    session = FakeSession(handler, FakeIot())
    client = KasaCloudClient("user@example.com", "pw", session=session)
    plug = KasaEP25CloudDevice(
        {"deviceId": "PLUG", "deviceRegion": "us-east-1"}, client
    )

    with pytest.raises(KasaCloudError, match="Tapo sign-in failed") as caught:
        await plug.update()
    assert not isinstance(caught.value, KasaCloudAuthError)
    assert session.iot_requests == []


@pytest.mark.parametrize(
    ("record", "server"),
    [
        ({"deviceRegion": "eu-west-1"}, "https://euw1-app-server.iot.i.tplinknbu.com"),
        (
            {"appServerUrl": "https://use1-wap.tplinkcloud.com"},
            "https://use1-app-server.iot.i.tplinknbu.com",
        ),
        (
            {"appServerUrl": "https://eu-wap.tplinkcloud.com"},
            "https://euw1-app-server.iot.i.tplinknbu.com",
        ),
        ({"appServerUrl": "https://use1-wap.tplinkcloud.com.evil.example"}, None),
        ({"deviceRegion": "evil.example/-east-1"}, None),
        ({}, None),
    ],
)
def test_token_only_goes_to_a_regional_tplink_iot_host(record, server):
    assert tapo_cloud.iot_server(record) == server


# --------------------------------------------------------------------------
# Robustness against partial cloud payloads
# --------------------------------------------------------------------------

def test_missing_device_type_and_model_do_not_raise():
    """A partial record for one device must not take down a whole platform."""
    client, _ = make_client(lambda url, payload: None)
    device = KasaCloudDevice({"deviceId": "X1"}, client)

    assert device.is_plug is False
    assert device.is_bulb is False
    assert device.is_dimmable is False
    assert device.has_emeter is False
    assert device.model == ""


# --------------------------------------------------------------------------
# Session lifecycle
# --------------------------------------------------------------------------

def bulb_device(client: KasaCloudClient) -> KasaCloudDevice:
    device = KasaCloudDevice(
        {
            "deviceId": "BULB1",
            "alias": "Dome Light",
            "deviceType": "IOT.SMARTBULB",
            "deviceModel": "KL130(US)",
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
        client,
    )
    device.sys_info = {
        "light_state": {"on_off": 1, "brightness": 50, "hue": 120, "saturation": 80, "color_temp": 0}
    }
    return device


def dimmer_device(client: KasaCloudClient) -> KasaCloudDevice:
    device = KasaCloudDevice(
        {
            "deviceId": "DIM1",
            "deviceType": "IOT.SMARTPLUGSWITCH",
            "deviceModel": "ES20M(US)",
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
        client,
    )
    device.sys_info = {"relay_state": 1, "brightness": 40}
    return device


# --------------------------------------------------------------------------
# Brightness must be scaled exactly once
# --------------------------------------------------------------------------

async def test_full_brightness_reaches_device_as_one_hundred_percent():
    """Regression: 0-255 was scaled to percent twice, capping output at 39%."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": 0, "result": {}}, url=url)

    client, session = make_client(handler)
    await bulb_device(client).set_brightness(255)

    sent = session.request_data(-1)
    lighting = sent["smartlife.iot.smartbulb.lightingservice"]["transition_light_state"]
    assert lighting["brightness"] == 100


def test_brightness_property_uses_home_assistant_scale():
    client, _ = make_client(lambda url, payload: None)

    assert bulb_device(client).brightness == 128


def test_brightness_is_unknown_when_device_does_not_report_it():
    client, _ = make_client(lambda url, payload: None)

    assert hs300_device(client).brightness is None


async def test_dimmer_does_not_receive_bulb_commands():
    """A wall dimmer has no lightingservice; sending one is a silent no-op."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse({"error_code": 0, "result": {}}, url=url)

    client, session = make_client(handler)
    await dimmer_device(client).set_brightness(255)

    commands = [
        r["json"]["params"]["requestData"]
        for r in session.requests
        if r["json"]["method"] == "passthrough"
    ]
    assert any("smartlife.iot.dimmer" in c for c in commands)
    assert not any("smartbulb" in c for c in commands)


# --------------------------------------------------------------------------
# Colour
# --------------------------------------------------------------------------

def test_hsv_reads_light_state():
    client, _ = make_client(lambda url, payload: None)

    assert bulb_device(client).hsv == (120, 80, 50)


def test_hsv_is_none_for_a_plug():
    """light.py called .hsv unconditionally; the attribute did not exist."""
    client, _ = make_client(lambda url, payload: None)

    assert hs300_device(client).hsv is None


def test_color_temp_is_none_when_device_reports_zero():
    client, _ = make_client(lambda url, payload: None)

    assert bulb_device(client).color_temp is None


# --------------------------------------------------------------------------
# "Unknown" must not be dressed up as a real reading
# --------------------------------------------------------------------------

def test_led_status_is_unknown_when_not_reported():
    client, _ = make_client(lambda url, payload: None)

    assert hs300_device(client).led_status is None


def test_overheated_is_unknown_when_not_reported():
    """Upstream reported a confident 'OK' on devices with no thermal sensor."""
    client, _ = make_client(lambda url, payload: None)

    assert hs300_device(client).overheated is None


def test_connectivity_is_unknown_when_cloud_omits_status():
    client, _ = make_client(lambda url, payload: None)
    device = KasaCloudDevice({"deviceId": "X"}, client)

    assert device.is_connected is None


# --------------------------------------------------------------------------
# Single-outlet emeter
# --------------------------------------------------------------------------

@pytest.mark.parametrize("model", ["KP115(US)", "EP25(US)"])
async def test_single_outlet_emeter_is_fetched_without_child_context(model):
    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        command = json.loads(payload["params"]["requestData"])
        if "emeter" in command:
            assert "context" not in command
            return FakeResponse(emeter_response({"power_mw": 7300}), url=url)
        return FakeResponse(sysinfo_response({"relay_state": 1, "model": model}), url=url)

    client, _ = make_client(handler)
    device = KasaCloudDevice(
        {
            "deviceId": "PLUG",
            "deviceType": "IOT.SMARTPLUGSWITCH",
            "deviceModel": model,
            "appServerUrl": "https://use1-wap.tplinkcloud.com",
        },
        client,
    )

    await device.update()

    assert device.is_on is True
    assert device.emeter_realtime["power_mw"] == 7300


async def test_client_logs_in_once_across_many_polls():
    """HA owns the shared session, and a valid token is reused, not re-fetched."""

    def handler(url, payload):
        if payload["method"] == "login":
            return FakeResponse(LOGIN_OK, url=url)
        return FakeResponse(serve_device_call(payload), url=url)

    client, session = make_client(handler)
    device = hs300_device(client)

    await device.update()
    await device.update()
    await device.update()

    assert session.methods_called.count("login") == 1
