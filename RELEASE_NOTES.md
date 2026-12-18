# ACE 2 Pro for CC1 — 2.9.2

NFC/RFID identification and reliability update for the Elegoo Centauri Carbon 1 and one Anycubic ACE 2 Pro under COSMOS 26.11.0 / native AFC 1.2.16.

- Automatic NFC/RFID identification during initial filament staging, including catalog product matching, manufacturer, colour and the catalog's Orca filament ID.
- Improved shared-reader handling: distinguish neighboring tag data, collect candidates throughout staging, briefly accelerate scans after read errors and, only when indicated, move and restore the neighboring spool.
- Improved handling of identical tags, empty neighboring lanes and spools without readable tags. Ambiguous or unavailable RFID data falls back to manual settings.
- Improved recovery from missed motor acknowledgements and RFID read timeouts.
- Added a 20 mm safety reserve to automatic initial filament staging without changing saved calibration.
- Allow bypass activation when the currently loaded lane is providing Feed Assist; the normal unload and clear-path checks still apply.

## Installation and compatibility

The supported hardware and firmware baseline is unchanged. Read the [quick start](docs/QUICKSTART.md), [installation guide](ACE_2_9_2_Final/README.md) and [RFID/NFC guide](docs/RFID.md). Install via Git using the fixed `v2.9.2` tag. Use the installer only with the printer completely idle; remove all filament before first installation. Existing supported installations retain their configuration and calibration. Do not bypass compatibility checks.

## Validation

337 offline driver tests passed in 11 independent processes. On one physical CC1, development testing included a successful 164-tool-change print, initial parking and RFID identification. The last hardware tests of the release driver (dev17) successfully identified a moving red Rapid PLA+ tag beside a stationary black tag, and two identically tagged black spools, with the neighbor moved and restored when required. The driver has no functional changes since those tests. Download of the public v2.9.2 tag and installation as an update from dev17 have been verified on the physical CC1. Independent first installation on another printer and post-update print testing are not yet verified. See [validation](docs/VALIDATION.md).

RFID is optional and cannot guarantee physical spool identity when tags share a reader. A tag-writing app and database are not included.

Provided as-is, with no individual support, maintenance or future firmware compatibility commitments. See [changelog](CHANGELOG.md), [software licensing and credits](ACE_2_9_2_Final/THIRD_PARTY.md) and [catalog data licensing](docs/CATALOG_LICENSE.md).
