# Changelog

## v2.9.2 — 2026-12-18

- Automatic NFC/RFID identification during initial filament staging, including catalog product matching, manufacturer, colour and the catalog's Orca filament ID.
- Improved shared-reader handling: distinguish neighboring tag data, collect candidates throughout staging, briefly accelerate scans after read errors and, only when indicated, move and restore the neighboring spool.
- Improved handling of identical tags, empty neighboring lanes and spools without readable tags. Ambiguous or unavailable RFID data falls back to manual settings.
- Improved recovery from missed motor acknowledgements and RFID read timeouts.
- Added a 20 mm safety reserve to automatic initial filament staging without changing saved calibration.
- Allow bypass activation when the currently loaded lane is providing Feed Assist; the normal unload and clear-path checks still apply.

### Compatibility

Unchanged supported COSMOS 26.11.0 / native AFC 1.2.16 / Fluidd 1.38.1 / supported CC1 Mainsail 2.19.0 baseline. Existing supported settings and calibration retained. No ACE firmware or native AFC file changes.

### Validation

337 offline driver tests passed in 11 independent processes. On one physical CC1, development testing included a successful 164-tool-change print, initial parking and RFID identification. The last hardware tests of the release driver (dev17) successfully identified a moving red Rapid PLA+ tag beside a stationary black tag, and two identically tagged black spools, with the neighbor moved and restored when required. The driver has no functional changes since those tests. Download of the public v2.9.2 tag and installation as an update from dev17 have been verified on the physical CC1. Independent first installation on another printer and post-update print testing are not yet verified.

## v2.9.1

### Improvements
- Improved adaptive filament loading and unloading.
- Improved encoder-based transport evaluation.
- Improved automatic recovery from transport and communication errors.
- Extended guided manual recovery for failed tool changes.
- Improved filament parking accuracy.

### Bug fixes
- Fixed various ACE communication and timeout-related issues.
- Fixed encoder measurement validation during short filament movements.
- Fixed insufficient filament retraction after supply calibration.
- Fixed runout handling without a configured replacement lane.
- Fixed incorrect extruder temperature selection during filament runout.
- Prevented unnecessary full filament ejection during Infinite Spool changes.
- Deferred filament removal notifications until successful print completion.
- Reduced unnecessary error messages and print interruptions.

### Compatibility
- COSMOS 26.11.0
- Native AFC 1.2.16
- Existing Fluidd 1.38.1 and supported CC1 Mainsail 2.19.0 integration retained.

### Validation
- 144 offline tests passed in separate test processes on the final driver source.
- All 25 hardware validation criteria were subsequently satisfied, including both runout scenarios and a successful 121-tool-change endurance print.
- Full-package installation of v2.9.1 on physical hardware remains to be verified.

Previous release: [v2.9.0](https://github.com/donnie207/ACE2Pro-CC1-COSMOS/releases/tag/v2.9.0).
