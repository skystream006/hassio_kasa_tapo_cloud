# TP-Link Kasa and Tapo Cloud for Home Assistant

[![Validate](https://github.com/skystream006/hassio_kasa_tapo_cloud/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/skystream006/hassio_kasa_tapo_cloud/actions/workflows/validate.yml)
[![License](https://img.shields.io/github/license/skystream006/hassio_kasa_tapo_cloud)](LICENSE)

Control TP-Link **Kasa** devices, and experimentally **Tapo** plugs, through
TP-Link's cloud API, for devices Home Assistant cannot reach on the local
network — for example a plug or power strip at a remote site on someone else's
network.

If your devices *are* reachable locally, use the built-in
[TP-Link Smart Home integration](https://www.home-assistant.io/integrations/tplink/)
instead. It is officially maintained, talks to devices locally, and does not
need your account password. This integration exists only for the remote case.

This project forks [dgivens/hassio_kasa_cloud](https://github.com/dgivens/hassio_kasa_cloud),
which added security and correctness fixes to
[onoffautomations/hassio_kasa_cloud](https://github.com/onoffautomations/hassio_kasa_cloud).

## What this fork adds

- **Separate Kasa and Tapo sign-ins.** Add both accounts with the same TP-Link
  email if you have devices from both brands. Experimental Tapo support covers
  on/off control for plugs, not bulbs, strips, hubs, or cameras.
- **SMART Kasa EP25 support.** Add this variant through **Kasa account**, not
  **Tapo account**. Existing Kasa entries and legacy EP25 support are unchanged.
- **Energy monitoring for the Tapo P115 and SMART Kasa EP25.** Both report live
  power in watts and daily and monthly energy in kWh when the cloud supplies
  those readings. If the energy reply omits live power, the integration requests
  it separately. These readings have not been verified on physical hardware.
- **SMART cloud connectivity and diagnostics.** SMART plugs use TP-Link's
  regional IoT cloud with passthrough fallbacks. The
  [cloud diagnostic](tools/check_cloud.py) can check discovery and connectivity
  outside Home Assistant.
- **Combined Kasa and Tapo branding.** The Home Assistant and HACS name and icon
  have changed, but the integration ID remains `kasa_cloud`.

See [CHANGES.md](CHANGES.md) for the full list of changes from the parent fork.

## Read this before installing

- **Your TP-Link account password is stored in Home Assistant** in
  `.storage/core.config_entries`, in cleartext, and is included in every
  Home Assistant backup. That is how all HA cloud integrations work, but the
  Kasa cloud API takes the account password directly — there is no scoped
  token — so a compromise of your HA host or a backup exposes the whole
  TP-Link account.
- **Two-step verification is not supported.** The legacy cloud API this uses
  has no programmatic path for it; login fails with "App version is too old".
- **This uses TP-Link's legacy ("v1") cloud API, which TP-Link has
  deprecated.** It works today — verified, and its TLS certificate is renewed
  into late 2026 — but current Kasa app clients use a newer signed API. Expect
  this to stop working eventually, with no warning. SMART plugs additionally
  use TP-Link's IoT cloud (see [Known limitations](#known-limitations)).
  [docs/v2-migration.md](docs/v2-migration.md) records what a migration would
  involve, why it is not worth doing pre-emptively, and a one-line command to
  check whether the endpoint is still answering.
- **Nothing here is officially supported by TP-Link**, and the API is
  undocumented and rate-limited. Devices poll every 60 seconds by default.
  Lowering that risks your account being throttled or temporarily blocked.

## How the parent fork was produced

The audit of the original upstream code and the parent fork's rewrite used
[Claude](https://claude.com/claude-code) (Anthropic), directed and reviewed by
the repository owner. Commits carry `Co-Authored-By: Claude` trailers.

Specifically, that means:

- The upstream code was reviewed for security, correctness and protocol
  conformance, and the findings were checked against public reverse-engineering
  of the TP-Link cloud API rather than taken on trust. The
  [parent fork's audit](https://github.com/dgivens/hassio_kasa_cloud/blob/43714437daac4180c648367e60a6f3c738a14f70/CHANGES.md)
  documents those fixes.
- The rewrite was reviewed again afterwards by separate agents. That pass caught
  a real regression — the session token had been moved to an `Authorization`
  header the API does not read, which would have broken every request — so the
  process was not merely self-confirming, but it also demonstrates that the
  first pass shipped a serious mistake.
- The parent fork added 90 automated tests where upstream had none. Each was
  verified to fail when the bug it covers is reintroduced (23 mutations, all
  caught), so the suite is known to detect regressions rather than merely passing.

What that does **not** amount to:

- No independent human security audit. If you are installing this, read
  `custom_components/kasa_cloud/cloud_api.py` and `tapo_cloud.py` yourself —
  they are the files that handle your credentials and session tokens.
- The tests exercise a fake cloud, not TP-Link's. They prove internal
  consistency, not that the protocol assumptions are correct. The protocol is
  undocumented and reverse-engineered.
- Real-hardware testing covers one HS300 power strip on one account. Bulbs,
  dimmers, wall switches and single plugs are implemented but unverified against
  physical devices.

## Installation

### HACS (custom repository)

1. HACS → Integrations → ⋮ → Custom repositories
2. Add `https://github.com/skystream006/hassio_kasa_tapo_cloud`, category **Integration**
3. Install, then restart Home Assistant

Installs are made from the repository source, so what runs is what you can read
here. (Upstream shipped a release ZIP, meaning the installed bytes were a
separate artifact from the reviewed source.)

### Manual

```bash
git clone https://github.com/skystream006/hassio_kasa_tapo_cloud
rsync -a hassio_kasa_tapo_cloud/custom_components/kasa_cloud/ \
  /path/to/homeassistant/config/custom_components/kasa_cloud/
```

Copy only `custom_components/kasa_cloud` — the rest of the repository is tests,
CI and brand assets that Home Assistant has no use for. Restart Home Assistant
afterwards.

## Setup

Settings → Devices & Services → Add Integration → **TP-Link Kasa and Tapo Cloud**, then
choose **Kasa account** or **Tapo account** and enter your TP-Link email and
password. Devices are discovered automatically.

Kasa and Tapo devices speak different protocols, so each sign-in only adds the
devices that match it. To control both, add the integration twice: once with
the Kasa sign-in and once with the Tapo sign-in. The same TP-Link email can be
used for both. If the password later changes, Home Assistant will
prompt you to re-authenticate rather than silently failing.

## What you get

| Platform | Entities |
|---|---|
| `switch` | One per plug or wall switch; one per outlet on a power strip. Status LED toggle where the device reports one. |
| `sensor` | Energy monitoring (power, voltage, current, total) on legacy metered Kasa hardware — per outlet on an HS300. Tapo P115 and SMART Kasa EP25: power, today's energy, and this month's energy. Wi-Fi signal strength (disabled by default). |
| `binary_sensor` | Cloud reachability; overheat state where the device reports it. |
| `button` | Reboot (disabled by default — on a strip it power-cycles every outlet). |
| `light` | Bulbs and wall dimmers: on/off, brightness, colour temperature, colour. |

Entities are created for capabilities a device reports or that its model is
known to support. Sensors show an unknown value when a reading is missing.

### Power strips

An HS300 or KP303 appears as the strip itself plus one device per outlet, each
nested under the strip (visible as "Connected devices" on the strip's page).
Each outlet has its own switch, and on the HS300 its own energy sensors; the
strip holds the LED toggle, cloud-connection sensor and reboot button.

This mirrors how Home Assistant's built-in `tplink` integration models the
HS300, and it is what lets you assign each outlet to a different Area — useful
when one outlet powers a mount and another a camera. The trade-off is more
entries in the device list.

There is deliberately no synthetic "all outlets" switch: the hardware has no
master relay, so such an entity cannot report a truthful state when outlets
differ. To switch everything at once, target the outlet switches from a script
or a group.

### Tapo P115 and SMART Kasa EP25 energy monitoring

Add the P115 through **Tapo account** and the EP25 through **Kasa account**.
Both expose current power in W and energy used today and this month in kWh
when the cloud reports those fields. The **Current consumption** sensor shows
live power, not accumulated energy. If the energy reply omits current power,
the integration requests it separately with `get_current_power`. Energy readings
refresh every five minutes, separately from on/off state. The daily and monthly
energy sensors support Home Assistant's Energy dashboard; choose just one per
plug to avoid double-counting. Daily and monthly counters reset according to the
plug's clock, and Home Assistant treats a decrease as a new meter cycle.

If an energy read fails, its readings become unknown without disabling the
plug's switch. Missing fields are not replaced with zero. Voltage, current,
and lifetime consumption are not exposed for either SMART plug.
Reload the integration after updating to create the new sensors.

## Known limitations

- **Tapo support is experimental and limited to plugs.** A Tapo sign-in adds
  Tapo plugs (`SMART.TAPOPLUG`) with on/off. It has not been verified against a
  physical Tapo plug. Setup requires a valid state reply from at least one plug
  through the cloud; a successful sign-in alone is not enough. Tapo bulbs,
  strips, hubs and cameras are not supported. Energy monitoring is implemented
  for the P115 only and remains unverified on physical hardware.
- Add the **Kasa EP25** via **Kasa account**. The legacy EP25
  (`IOT.SMARTPLUGSWITCH`) uses the existing switch and energy sensors. The
  SMART EP25 (`SMART.KASAPLUG`) has experimental on/off, live power, and
  daily/monthly consumption support; its cloud readings have not been verified
  on hardware. Other `SMART.KASAPLUG` models are not supported.
- **SMART plugs (Tapo and the SMART EP25) use TP-Link's IoT cloud.** The Kasa
  cloud can report them offline and refuse to relay commands to them, so they
  are read and switched through `<region>-app-server.iot.i.tplinknbu.com`,
  which the Tapo app uses. For this, a Kasa sign-in also signs in as the Tapo
  app with the same email and password. The IoT cloud's certificates come from
  TP-Link's own certificate authority, which the integration trusts for this
  connection only, with certificate and host name checks on. If the IoT cloud
  cannot serve a plug, the integration falls back to the passthrough on
  TP-Link's regional `-wap-gw` gateway, then on the listed app server. Signal
  strength, overheat state and reboot are only available through that
  passthrough.
- A SMART plug's **Cloud connection** sensor reflects whether the last poll
  reached it; a plug that loses power can take a minute or so to show as
  disconnected. To see why one is unavailable, enable debug logging for
  `custom_components.kasa_cloud` and look for `SMART state read` lines.
- Cloud polling means state changes made outside Home Assistant take up to
  60 seconds to appear. There is no push.
- Energy readings on a strip cost one cloud call per outlet per poll.
- If the cloud cannot be reached, entities go **unavailable** rather than
  showing their last known value. This is deliberate: a stale "off" on a
  remote outlet is worse than an honest "unknown".

## Development

```bash
python -m venv .venv
.venv/bin/pip install pytest pytest-asyncio homeassistant
.venv/bin/pytest
```

To see what TP-Link's cloud says about your SMART plugs without Home
Assistant, run `python tools/check_cloud.py` from an environment with
`aiohttp`, such as the one above. Add `--tapo` for a Tapo sign-in. It asks for
your password with a hidden prompt, prints no password, token or full device
ID, and switches a plug only if you agree.

## License

Contributions in this fork are licensed under [Apache-2.0](LICENSE), matching
Home Assistant core.

The upstream repository this forks carries **no license**, so the upstream
author retains all rights to whatever of their work remains. [NOTICE](NOTICE)
records that in full, along with a reproducible measurement of how much does:
300 of 1,858 lines are byte-identical to upstream, and of those, 41% are blank
lines and the rest are almost entirely imports, decorators and method signatures
that Home Assistant's API dictates. Essentially none of upstream's original
expression survives, but the position is stated plainly rather than papered over.

## Disclaimer

Not affiliated with or endorsed by TP-Link. Use at your own risk.
