# Brand assets

These are **not** part of the integration. Home Assistant does not read brand
images from a custom component — it fetches them from a CDN keyed on the
integration domain:

```
https://brands.home-assistant.io/kasa_cloud/icon.png
```

Until that path exists, Home Assistant shows "icon not available". There is no
local override: a custom integration's `icons.json` sets *entity and service*
icons, not the brand logo.

## Making the icon appear

The combined Kasa–Tapo icon mirrors the layout of
[home-assistant/brands](https://github.com/home-assistant/brands), so its PNGs
can be copied straight in:

```
custom_integrations/kasa_cloud/icon.png      256x256
custom_integrations/kasa_cloud/icon@2x.png   512x512
```

To submit: fork `home-assistant/brands`, copy `custom_integrations/kasa_cloud/`
into the same path there, and open a pull request. Once merged, the CDN serves
it and the icon appears after a browser cache refresh.

Only those two PNGs belong in a brands submission. `kasa-mark.svg` is the source
for the Kasa half. The standalone Tapo icons are in `tapo/` at the same two
sizes; they are not a separate Home Assistant integration.

## Regenerating

Render `kasa-mark.svg` to 256x256 and 512x512 (for example, with
`rsvg-convert`). Keep Kasa unchanged in the upper-left triangle. In the
lower-right triangle, fit the matching standalone Tapo PNG's gradient to
Kasa's outer silhouette so the roof and base line up. In Kasa's 24x24
viewBox, continue the inner roof edge along `y = x - 4.69` into the doorway
and set the two inner walls at `x = 8.15` and `x = 16.1` for balanced feet.
Draw an antialiased white divider with a navy outline from the top-right to
the bottom-left (3px white over 7px navy at 256x256, doubled at 512x512).
Keep the two PNGs in `custom_components/kasa_cloud/brand/` identical to the
submission copies.

## Requirements these files satisfy

- PNG only, square 1:1, transparent background, trimmed of empty space
- `icon.png` exactly 256x256, `icon@2x.png` exactly 512x512
- Lossless, optimized
- No Home Assistant branding (the one rule the brands repo enforces strictly,
  since HA branding would imply this is an official integration)

No dark-theme variant is needed: the negative space is transparent rather than
white.

## Provenance

The SVG is the Kasa Smart mark from [Simple Icons](https://simpleicons.org/),
which publishes its icon set under CC0, filled with Kasa's `#4ACBD6`. That
colour was verified to match the dominant colour of the vendor's own
`kasasmart.com/assets/images/logo-mark.png` exactly.

The mark itself remains TP-Link's trademark, reproduced to identify which
service this integration talks to — the same convention Home Assistant's own
`tplink` integration follows. CC0 covers Simple Icons' reproduction, not the
trademark.

The Tapo mark comes from a supplied 130x130 app icon. Its white tile was
removed, and the blue mark was cropped and resampled to both output sizes.
The Tapo mark is also a TP-Link trademark.
