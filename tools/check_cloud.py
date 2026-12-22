"""Check what TP-Link's cloud says about your SMART plugs, without Home Assistant.

Run it from the repository root, with aiohttp installed:

    python tools/check_cloud.py           # Kasa sign-in, e.g. for a Kasa EP25
    python tools/check_cloud.py --tapo    # Tapo sign-in

It asks for your TP-Link email and password (hidden, never stored), then tries
both routes to each SMART plug. The output has no password, token or full
device ID, so it can be shared to report a problem. Switching a plug to test it
is optional and asked about for each one.
"""
from __future__ import annotations

import asyncio
import getpass
import importlib
import platform
import re
import sys
import types
import uuid
from pathlib import Path

import aiohttp

# Load the client without the integration's __init__.py, which needs Home Assistant.
_PACKAGE = types.ModuleType("kasa_client")
_PACKAGE.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components" / "kasa_cloud")
]
sys.modules["kasa_client"] = _PACKAGE
cloud_api = importlib.import_module("kasa_client.cloud_api")
tapo_cloud = importlib.import_module("kasa_client.tapo_cloud")


def show(label: str, value: object) -> None:
    # Long identifiers are not needed to diagnose anything.
    print(f"  {label}: " + re.sub(r"[0-9A-Fa-f]{16,}", "<id>", str(value)))


async def attempt(label: str, action) -> None:
    """Print the result of ``action``, or why it failed."""
    try:
        result = await action
    except cloud_api.KasaCloudAuthError:
        raise
    except (cloud_api.KasaCloudError, tapo_cloud.IotCloudError) as err:
        show(label, f"FAILED - {err}")
    else:
        show(label, "OK" if result is None else result)


async def check_plug(plug) -> None:
    info = plug.device_info
    server = tapo_cloud.iot_server(info)
    print(f"\n{plug.model} ({plug.device_type}), id {str(plug.device_id)[:6]}...")
    show("firmware / hardware", f"{info.get('fwVer')} / {info.get('deviceHwVer')}")
    show("device list status", info.get("status"))
    show("IoT server", server or "unknown region")

    if server:
        iot = plug.client.iot

        async def shadow():
            on, version = await iot.read_shadow(server, plug.device_id)
            return f"{'on' if on else 'off'} (version {version})"

        async def listed():
            statuses = await iot._read_statuses(server)
            return statuses.get(plug.device_id, "not listed")

        await attempt("IoT state", shadow())
        await attempt("IoT list status (0 = offline)", listed())
        if plug.has_emeter:
            path = f"/v1/things/{plug.device_id}/usage"
            for method in ("get_energy_usage", "get_current_power"):
                await attempt(
                    f"IoT {method}",
                    iot._request("POST", server, path, body={"method": method}),
                )

    async def passthrough():
        data = await plug._read_passthrough_state()
        return "on" if data["device_on"] else "off"

    await attempt("passthrough state", passthrough())


async def offer_switch_test(plug) -> None:
    answer = input(
        f"  Switch '{plug.alias}' and then switch it back? Anything plugged in "
        "will lose or gain power briefly. [y/N] "
    )
    if answer.strip().lower() != "y":
        return
    try:
        await plug.update(include_emeter=False)
    except cloud_api.KasaCloudError as err:
        show("switch test", f"skipped, its state cannot be read - {err}")
        return
    switch, back = plug.turn_off, plug.turn_on
    if not plug.is_on:
        switch, back = back, switch
    try:
        await attempt("switch", switch())
        await asyncio.sleep(3)
    finally:
        await attempt("switch back", back())


async def main() -> int:
    account_type = "tapo" if "--tapo" in sys.argv[1:] else "kasa"
    email = input("TP-Link email: ").strip()
    password = getpass.getpass("TP-Link password (hidden): ")
    # The same "terminal" on every run, so TP-Link does not see a new one each time.
    terminal = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"kasa-check.{platform.node()}"))

    async with aiohttp.ClientSession() as session:
        client = cloud_api.KasaCloudClient(
            email,
            password,
            session,
            terminal_uuid=terminal,
            account_type=account_type,
        )
        try:
            records = await client.fetch_device_records()
            print(f"\n{len(records)} device(s) on this account:")
            for record in records:
                show(
                    str(record.get("deviceModel")),
                    f"{record.get('deviceType')}, status {record.get('status')}",
                )
            plugs = [
                device
                for device in await client.get_devices()
                if isinstance(device, cloud_api.SmartCloudPlug)
            ]
            for plug in plugs:
                await check_plug(plug)
                await offer_switch_test(plug)
            if not plugs:
                print(f"\nThe {account_type} sign-in lists no supported SMART plug.")
        except cloud_api.KasaCloudError as err:
            print(f"\nStopped: {err}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
