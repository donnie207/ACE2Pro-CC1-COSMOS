# ACE 2 Pro for CC1 — 2.9.1

Reliability and stability update for the Elegoo Centauri Carbon 1 and one Anycubic ACE 2 Pro under COSMOS 26.11.0 / native AFC 1.2.16.

- Improved adaptive loading, unloading, encoder evaluation and slip detection.
- Improved recovery from transport errors and ACE communication timeouts.
- Extended guided manual recovery during tool changes.
- Improved parking accuracy after supply calibration.
- Fixed runout handling without a replacement lane and incorrect runout temperature selection.
- Infinite Spool now avoids unnecessary full ejection; removal reminders are deferred until successful print completion.
- Reduced unnecessary warnings and print interruptions.

See the [changelog](CHANGELOG.md) for the complete list of changes.

## Installation and compatibility

The supported hardware and firmware baseline is unchanged. Read the [quick start](docs/QUICKSTART.md) and [installation guide](ACE_2_9_1_Final/README.md). Use the Git installation method and the fixed `v2.9.1` tag once published. Remove all filament before a first installation; install only when the printer is idle. Calibrate the filament paths before normal use. Do not bypass compatibility checks.

## Validation

144 offline tests passed on the final driver source in separate processes. Across the development versions, 24 of 25 hardware checks passed, including a three-colour print and runout with and without a replacement lane. The 180-change endurance test and physical verification of the full v2.9.1 installer are still pending. See [validation](docs/VALIDATION.md).

Provided as-is, without individual support, maintenance or future firmware compatibility commitments. See [software licensing and credits](ACE_2_9_1_Final/THIRD_PARTY.md) and [catalog data licensing](docs/CATALOG_LICENSE.md).
