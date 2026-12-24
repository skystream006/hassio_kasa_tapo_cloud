# Changes in the Kasa and Tapo Cloud fork

This lists only changes introduced in `skystream006/hassio_kasa_tapo_cloud`
since it forked `dgivens/hassio_kasa_cloud` at
[`4371443`](https://github.com/dgivens/hassio_kasa_cloud/commit/43714437daac4180c648367e60a6f3c738a14f70).
For inherited legacy Kasa fixes, see the
[parent fork's audit and changelog](https://github.com/dgivens/hassio_kasa_cloud/blob/43714437daac4180c648367e60a6f3c738a14f70/CHANGES.md).

## Device and account support

- **Separate Kasa and Tapo sign-ins.** Add a Tapo account for on/off control
  of `SMART.TAPOPLUG` devices. Tapo setup checks that at least one supported
  plug responds. Existing Kasa entries remain compatible.
- **SMART Kasa EP25.** Add on/off and energy readings for the `SMART.KASAPLUG`
  variant via **Kasa account**. The legacy EP25 keeps its existing Kasa path.

## SMART cloud routing and energy

- Read and switch SMART plugs through TP-Link's regional IoT cloud. For the
  SMART EP25, the Kasa entry also signs in as the Tapo app for this connection.
  Keep the regional gateway and listed app server as passthrough fallbacks.
  SMART reachability reflects whether the last state poll reached the plug,
  not the legacy device list's status.
- **Tapo P115 and SMART Kasa EP25:** expose live power in W and daily and
  monthly energy in kWh when the cloud reports them. When `get_energy_usage`
  omits current power, as current firmware often does, both plugs read it
  from `get_current_power` over either cloud route. Missing energy readings
  do not disable switch control.
  These cloud readings remain experimental and unverified on physical hardware.

## Branding and diagnostics

- Rename the integration **TP-Link Kasa and Tapo Cloud** in Home Assistant and
  HACS, update the repository links, and add transparent Tapo icons and a
  combined Kasa–Tapo icon. The integration ID remains `kasa_cloud`.
- Add [a command-line diagnostic](tools/check_cloud.py) for comparing SMART
  cloud routes, with an optional switch test, and automated tests for discovery,
  routing, and energy readings.
