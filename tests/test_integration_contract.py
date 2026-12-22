"""Contract tests against the installed Home Assistant.

The unit tests in test_cloud_api.py cover protocol logic in isolation. These
verify the parts that only real Home Assistant can confirm: that every module
imports, that the manifest is well formed, and that we are not relying on APIs
Home Assistant has removed.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
COMPONENT = REPO / "custom_components" / "kasa_cloud"
sys.path.insert(0, str(REPO / "custom_components"))

MODULES = [
    "kasa_cloud",
    "kasa_cloud.cloud_api",
    "kasa_cloud.tapo_cloud",
    "kasa_cloud.const",
    "kasa_cloud.coordinator",
    "kasa_cloud.entity",
    "kasa_cloud.config_flow",
    "kasa_cloud.binary_sensor",
    "kasa_cloud.button",
    "kasa_cloud.light",
    "kasa_cloud.sensor",
    "kasa_cloud.switch",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name):
    assert importlib.import_module(name) is not None


def test_declared_platforms_all_have_a_module():
    package = importlib.import_module("kasa_cloud")
    for platform in package.PLATFORMS:
        assert (COMPONENT / f"{platform.value}.py").is_file()


def test_every_platform_module_is_declared():
    """Derived from HA's own Platform enum, so a new module cannot slip past."""
    from homeassistant.const import Platform

    package = importlib.import_module("kasa_cloud")
    declared = {platform.value for platform in package.PLATFORMS}
    platform_names = {platform.value for platform in Platform}
    on_disk = {p.stem for p in COMPONENT.glob("*.py") if p.stem in platform_names}
    assert on_disk == declared


# --------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------

@pytest.fixture
def manifest() -> dict:
    return json.loads((COMPONENT / "manifest.json").read_text())


def test_manifest_domain_matches_directory(manifest):
    assert manifest["domain"] == COMPONENT.name


def test_iot_class_reflects_that_this_is_a_cloud_integration(manifest):
    assert manifest["iot_class"] == "cloud_polling"


def _imported_top_level_modules() -> set[str]:
    import ast

    imported: set[str] = set()
    for path in COMPONENT.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
    return imported


def test_no_unused_requirements_are_declared(manifest):
    """Upstream declared python-kasa but never imported it."""
    imported = _imported_top_level_modules()

    # Non-vacuous with an empty list: this talks to the cloud with raw aiohttp,
    # so python-kasa (module `kasa`) must be neither imported nor declared.
    assert "kasa" not in imported
    assert manifest["requirements"] == []

    for requirement in manifest["requirements"]:
        package = requirement.split(">")[0].split("=")[0].replace("-", "_")
        assert package in imported, f"{requirement} is declared but never imported"


def test_codeowners_are_github_handles(manifest):
    assert manifest["codeowners"]
    for owner in manifest["codeowners"]:
        assert owner.startswith("@"), f"{owner!r} is not a GitHub handle"


def test_config_flow_is_declared(manifest):
    assert manifest["config_flow"] is True


# --------------------------------------------------------------------------
# Translations: HA reads translations/en.json, never strings.json
# --------------------------------------------------------------------------

@pytest.fixture
def translations() -> dict:
    return json.loads((COMPONENT / "translations" / "en.json").read_text())


def test_runtime_translations_exist_and_match_strings(translations):
    assert translations == json.loads((COMPONENT / "strings.json").read_text())


def test_every_config_flow_step_is_translated(translations):
    config_flow = importlib.import_module("kasa_cloud.config_flow")
    steps = translations["config"]["step"]
    for step in ("user", "kasa", "tapo", "reauth_confirm"):
        assert step in steps, f"missing translation for step {step}"
        assert hasattr(config_flow.KasaCloudConfigFlow, f"async_step_{step}")


@pytest.mark.parametrize(
    ("account_type", "unique_id"),
    [("kasa", "user@example.com"), ("tapo", "tapo:user@example.com")],
)
async def test_each_sign_in_is_stored_with_its_account_type(account_type, unique_id):
    """Kasa keeps its old unique ID; the same email can also add a Tapo entry."""
    from unittest.mock import AsyncMock, MagicMock

    config_flow = importlib.import_module("kasa_cloud.config_flow")
    flow = config_flow.KasaCloudConfigFlow()
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = MagicMock()
    flow._async_check_credentials = AsyncMock(return_value=None)
    flow.async_create_entry = MagicMock(side_effect=lambda **kwargs: kwargs)

    step = getattr(flow, f"async_step_{account_type}")
    result = await step({"username": " User@Example.com", "password": "pw"})

    flow.async_set_unique_id.assert_awaited_once_with(unique_id)
    flow._async_check_credentials.assert_awaited_once_with(
        " User@Example.com", "pw", account_type
    )
    assert result["data"]["account_type"] == account_type


@pytest.mark.parametrize(
    ("data", "account_type"),
    [({}, "kasa"), ({"account_type": "tapo"}, "tapo")],
)
async def test_reauth_signs_in_as_the_entry_account_type(data, account_type):
    from unittest.mock import AsyncMock, MagicMock

    config_flow = importlib.import_module("kasa_cloud.config_flow")
    flow = config_flow.KasaCloudConfigFlow()
    entry = MagicMock(data={"username": "user@example.com", "password": "old", **data})
    flow._get_reauth_entry = MagicMock(return_value=entry)
    flow._async_check_credentials = AsyncMock(return_value=None)
    flow.async_update_reload_and_abort = MagicMock()

    await flow.async_step_reauth_confirm({"password": "new"})

    flow._async_check_credentials.assert_awaited_once_with(
        "user@example.com", "new", account_type, verify_device=False
    )


@pytest.mark.parametrize("second_plug_online", [False, True])
async def test_tapo_setup_requires_a_readable_plug(monkeypatch, second_plug_online):
    from unittest.mock import AsyncMock, MagicMock

    config_flow = importlib.import_module("kasa_cloud.config_flow")
    offline = config_flow.KasaCloudError("Device is offline")
    first = MagicMock(device_id="first", update=AsyncMock(side_effect=offline))
    second = MagicMock(
        device_id="second",
        update=AsyncMock(side_effect=None if second_plug_online else offline),
    )
    client = MagicMock(get_devices=AsyncMock(return_value=[first, second]))
    monkeypatch.setattr(config_flow, "KasaCloudClient", MagicMock(return_value=client))
    monkeypatch.setattr(config_flow, "async_get_clientsession", MagicMock())
    flow = config_flow.KasaCloudConfigFlow()
    flow.hass = MagicMock()

    error = await flow._async_check_credentials("user@example.com", "pw", "tapo")

    assert error == (None if second_plug_online else "tapo_unreachable")
    first.update.assert_awaited_once_with(include_emeter=False)
    second.update.assert_awaited_once_with(include_emeter=False)


def test_every_error_key_used_by_the_flow_is_translated(translations):
    source = (COMPONENT / "config_flow.py").read_text()
    declared = set(translations["config"]["error"])
    for key in ("cannot_connect", "invalid_auth", "no_devices_found", "tapo_unreachable", "unknown"):
        assert f'"{key}"' in source, f"{key} unused by config_flow"
        assert key in declared, f"{key} has no translation"


def test_sensor_translation_keys_are_all_defined(translations):
    sensor = importlib.import_module("kasa_cloud.sensor")
    defined = set(translations["entity"]["sensor"])
    used = {
        description.translation_key
        for description in sensor.EMETER_SENSORS + sensor.DIAGNOSTIC_SENSORS
        if description.translation_key
    }
    assert used <= defined, f"untranslated sensor keys: {used - defined}"


async def test_smart_ep25_exposes_watts_without_unsupported_emeter_sensors():
    from types import SimpleNamespace
    from unittest.mock import Mock

    cloud = importlib.import_module("kasa_cloud.cloud_api")
    sensor = importlib.import_module("kasa_cloud.sensor")
    client = cloud.KasaCloudClient("user@example.com", "pw", Mock())
    plug = cloud.KasaEP25CloudDevice(
        {"deviceId": "ep25", "deviceModel": "EP25", "deviceType": "SMART.KASAPLUG"},
        client,
    )
    plug.sys_info = {"device_on": True, "rssi": -45}
    plug._emeter_realtime = {"power_mw": 26219}
    coordinator = SimpleNamespace(data={"ep25": plug})
    entities = []

    await sensor.async_setup_entry(
        None, SimpleNamespace(runtime_data=coordinator), entities.extend
    )

    assert {entity.entity_description.key: entity.native_value for entity in entities} == {
        "power": 26.2,
        "rssi": -45,
    }


@pytest.mark.parametrize(
    ("model", "device_type", "expected"),
    [
        (
            "P115(US)",
            "SMART.TAPOPLUG",
            {"power": 26.2, "today_energy": 1.234, "month_energy": 45.678},
        ),
        ("P100", "SMART.TAPOPLUG", {}),
        (
            "HS110",
            "IOT.SMARTPLUGSWITCH",
            {"power": 26.2, "voltage": 120.5, "current": 0.218, "total_energy": 56.789},
        ),
    ],
)
async def test_plugs_expose_only_their_supported_energy_sensors(model, device_type, expected):
    from types import SimpleNamespace
    from unittest.mock import Mock

    cloud = importlib.import_module("kasa_cloud.cloud_api")
    sensor = importlib.import_module("kasa_cloud.sensor")
    client = cloud.KasaCloudClient("user@example.com", "pw", Mock())
    device_class = (
        cloud.TapoCloudDevice
        if device_type == "SMART.TAPOPLUG" else cloud.KasaCloudDevice
    )
    plug = device_class(
        {"deviceId": "plug", "deviceModel": model, "deviceType": device_type}, client
    )
    plug.sys_info = {"device_on": True, "relay_state": 1, "rssi": -45}
    plug._emeter_realtime = {
        "power_mw": 26219, "today_wh": 1234, "month_wh": 45678,
        "voltage_mv": 120500, "current_ma": 218, "total_wh": 56789,
    }
    coordinator = SimpleNamespace(data={"plug": plug})
    entities = []

    await sensor.async_setup_entry(
        None, SimpleNamespace(runtime_data=coordinator), entities.extend
    )
    assert {entity.entity_description.key: entity.native_value for entity in entities} == {
        **expected, "rssi": -45
    }

    if model == "P115(US)":
        from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
        from homeassistant.const import UnitOfEnergy

        energy_entities = [
            entity for entity in entities
            if entity.entity_description.key in ("today_energy", "month_energy")
        ]
        for entity in energy_entities:
            description = entity.entity_description
            assert description.device_class == SensorDeviceClass.ENERGY
            assert description.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
            assert description.state_class == SensorStateClass.TOTAL_INCREASING
        plug._emeter_realtime = {"today_wh": 0, "month_wh": 0}
        assert [entity.native_value for entity in energy_entities] == [0, 0]
        plug._emeter_realtime = {}
        assert [entity.native_value for entity in energy_entities] == [None, None]


# --------------------------------------------------------------------------
# Removed / deprecated Home Assistant APIs
# --------------------------------------------------------------------------

def test_installed_ha_has_removed_the_mired_light_api():
    """Documents the 2026.3 removal against whatever core is installed."""
    from homeassistant.components.light import LightEntity

    if hasattr(LightEntity, "color_temp"):
        pytest.skip("this Home Assistant predates the 2026.3 light cleanup")
    assert not hasattr(LightEntity, "min_mireds")


def test_light_does_not_use_the_mired_api_removed_in_ha_2026_3():
    source = (COMPONENT / "light.py").read_text()
    assert "color_temp_kelvin" in source

    # Look for the removed identifiers themselves, not the word "mired",
    # which legitimately appears in a comment explaining this very change.
    for removed in (
        "color_temperature_kelvin_to_mired",
        "color_temperature_mired_to_kelvin",
        "_attr_color_temp ",
        "min_mireds",
        "max_mireds",
        "def color_temp(",
        "ATTR_COLOR_TEMP,",
    ):
        assert removed not in source, f"uses removed light API: {removed}"


def test_no_module_creates_its_own_aiohttp_session():
    """HA owns the shared session; a per-request session leaks connections."""
    for path in COMPONENT.glob("*.py"):
        assert "aiohttp.ClientSession(" not in path.read_text(), path.name


def test_write_platforms_limit_parallel_cloud_calls():
    for name in ("switch", "light", "button"):
        module = importlib.import_module(f"kasa_cloud.{name}")
        assert getattr(module, "PARALLEL_UPDATES", None) == 1, name


def test_no_broad_handler_silently_swallows_errors():
    """The audited failure mode was 'turn every error into a plausible lie'.

    Parsed rather than string-matched, so reindenting cannot defeat it.
    """
    import ast

    for path in COMPONENT.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            where = f"{path.name}:{node.lineno}"

            assert node.type is not None, f"bare except at {where}"

            broad = isinstance(node.type, ast.Name) and node.type.id in (
                "Exception",
                "BaseException",
            )
            if not broad:
                continue

            # A catch-all is acceptable only if it reports or re-raises.
            reports = any(
                isinstance(child, ast.Raise)
                or (isinstance(child, ast.Attribute) and child.attr.startswith(
                    ("debug", "info", "warning", "error", "exception")
                ))
                for child in ast.walk(node)
            )
            assert reports, f"broad handler at {where} neither logs nor re-raises"
