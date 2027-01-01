# Changelog

## 2.0.3

- The map no longer stays on "HTTP 426" when Xiaomi drops the session: the integration now renews it.
- Removing the integration also deletes the saved last clean.

## 2.0.2

- Drives without cleaning, such as trips to the station to wash the mop, are no longer drawn. This also applies to the
  saved last clean.
- Long straight rows are drawn. Rows over 1.5 m were left out before.

## 2.0.1

- Map requests that stall are repeated after 5 s, which shortens pauses of the live map when the Xiaomi cloud is slow.

## 2.0.0

- Own Xiaomi login with a QR code. Xiaomi Cloud Map Extractor is no longer needed.
- Sessions that Xiaomi drops early are renewed without a new login. Home Assistant asks for one only when Xiaomi refuses
  the renewal.
- Failed updates are retried after 15 s, then more slowly, up to every 5 minutes.
- **After updating:** log in to Xiaomi once when Home Assistant asks. Settings, cards and the last clean are kept.
- Needs Home Assistant 2025.8 or newer.

## 1.0.1

- Brand icon shipped with the integration (shown in Home Assistant 2026.3 and newer).

## 1.0.0

First public release.

- UI setup that picks a robot from Xiaomi Cloud Map Extractor, with optional vacuum, job and map-name entities and
  adjustable update intervals.
- Live map streamed over the websocket API: a full snapshot on subscribe, then only new path points.
- Card served by the integration and listed in the card picker, with a visual editor.
- Vacuum line and mop band, rooms, carpets, virtual walls, restricted zones, dock and robot.
- The last clean is kept after docking and survives restarts.
- Room picking in the card, or through `input_boolean` helpers, and a two-tap **▶ Clean** button that runs a script
  with the selected room ids.
- Clear errors for unsupported models, extractor versions and expired sessions, and diagnostics without coordinates.
