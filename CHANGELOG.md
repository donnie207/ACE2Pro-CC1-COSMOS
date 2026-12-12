# Changelog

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
- 24 of 25 hardware checks passed across the development versions, including a three-colour print and both runout scenarios. The 180-change endurance test remains pending.
- Full-package installation of v2.9.1 on physical hardware remains to be verified.

Previous release: [v2.9.0](https://github.com/donnie207/ACE2Pro-CC1-COSMOS/releases/tag/v2.9.0).
