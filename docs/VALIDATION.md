# Validation — ACE 2 Pro for CC1, 2.9.0

## Software test record

The following results summarize the development test report dated 2026-12-07; no new test executions are included.

| Test area | Recorded result | Scope and limitations |
| --- | --- | --- |
| Python transport regression | 1,306 passed; 53 historical tests excluded | Existing exclusion list for obsolete development assumptions |
| Installer | 32 passed | Original COSMOS files, actual patched COSMOS/Kalico configuration parser, simulated services and filesystem operations |
| Panel configuration backups | 4 passed; 6 old installer tests deselected | Old installer tests replaced by the new installer suite |
| JavaScript | 113 checks/scenarios passed | Mocked transport and status |
| Fluidd | 38 Chromium scenarios passed | Original Vue runtime, simulated components and Moonraker |
| Mainsail | 9 passing test groups | Original AFC components and Vue/Vuetify; simulated boot and Moonraker |
| Frontend overlays | 259 Fluidd and 192 Mainsail original files unchanged | Payload and service-worker revision checked; unsupported version rejected; no actual bind mounts in this test |

The installer suite covers first installation, supported updates, preservation of SAVE_CONFIG and harmless additional includes, conflicting configuration and backup names, version detection, no-op behavior, repair, recovery from simulated interruption/write/start failures, socket readiness using a test server, uninstall, preservation of user data and historical backups, and a simulated supported legacy downgrade/upgrade. The legacy bridge was not tested with every earlier package.

The release retains the tested transport and motion behavior. Later source changes are limited to attribution comments, the material catalog and Mainsail select styling.

## Physical printer validation

Hardware validation on the Elegoo Centauri Carbon 1 successfully covered the installation update to 2.9.0, Klipper startup, Mainsail/Fluidd integration and switching, the manufacturer checkbox, encoder diagnostics, preservation of calibration and filament data, fixed backup handling, loading/unloading and a two-colour print.

Hardware validation was performed on one configured printer and does not constitute independent certification. A fresh installation on a second real CC1 remains unconfirmed. Installation recovery was verified in simulated interruption and failure scenarios, without deliberately cutting power to a physical printer. The software-test report did not exercise actual bind mounts.

### Startup with the ACE switched off — passed (2026-12-07)

The CC1 was powered on while the ACE 2 Pro was unpowered. AFC initialized all four lanes and reported `ACE NOT CONNECTED`. After five unsuccessful connection attempts, the driver reported that it would continue searching every 15 seconds (21:22:27).

The ACE was then powered on without restarting Klipper. At 21:24:12 the console reported `found it, connecting late`, followed by `connected, mode=combined, port=auto, slots=4`, feed-check configuration and factory identification disabled. At 21:24:14 it reported `ACE: lane2 restoring TOOLED state from saved vars`. The subsequent AFC panel screenshot showed the ACE connected, lane 2 highlighted as loaded, both hub and toolhead sensors occupied, and material data displayed.

Result: startup with an unpowered ACE, background connection retries, automatic late connection and restoration of the saved loaded-lane state passed on the physical CC1 test system. This satisfies the release's unavailable-ACE startup and automatic late-connection test. The ACE was electrically unpowered during startup; no additional cable-disconnection test is required for this release. No new load/unload cycle or mid-print power-loss test was performed.

## Git distribution validation

A local tag-pinned shallow-clone simulation with the original software-tested package verified its package hashes, Python and JavaScript syntax, installer help and clean checkout. This was not an anonymous GitHub download, an installer check on a physical printer or an installation. Git 2.53.0 is available on the tested CC1. 

### Public Git distribution on a physical CC1 — passed (2026-12-07)

After public release, the documented shallow clone of tag `v2.9.0` over HTTPS succeeded directly on the physical CC1 with `GIT_TERMINAL_PROMPT=0` and no authentication prompt. `git rev-parse HEAD` returned `b825fc177da499d28590185a19755f56fa269aede7e5770f33d23f099b1f48cb`, the verified release commit. All 16 entries in `SHA256SUMS.txt` returned `OK`. The installer reported `Installed: 2.9.0 | package: 2.9.0`, `Interrupted work: False` and `Installed: 2.9.0 | Mode: already installed` for `check --diff` under COSMOS CC1 26.11.0. No update, configuration change or service restart was required or performed. This verifies the public distribution path and recognition of the existing installation; it is not an independent first installation. The public release tag is retained at the tested commit; this validation record is a subsequent documentation update.

## Catalog integration after the hardware test

The factory catalog was revised to use the pinned OrcaSlicer snapshot before public release. The revised catalog was accepted by the original panel validator in isolation: all 356 names and IDs retained, 141 complete temperature pairs, 215 blank pairs, 712 normalized temperature-field comparisons passed. The release manifest and package checksums were updated. The original software test totals and two-colour print above relate to the previous factory catalog. The installer, driver logic and configuration behavior are unchanged. No new hardware print has been performed. See [CATALOG.md](CATALOG.md).

## Mainsail theme correction before release

The native HTML select controls in ACE dialogs now explicitly follow the Mainsail dialog's light or dark colour scheme, with matching option backgrounds and inherited text colour. The change is scoped to the Mainsail adapter; Fluidd styling and all JavaScript and calibration logic are unchanged.

A Chromium regression test using the original Mainsail 2.19.0 Vue/Vuetify runtime and stylesheets, the unchanged release loader, and simulated Moonraker status opened the supply-length calibration dialog in each theme before and after the CSS change. Before the fix, the select colour scheme was `normal` with transparent option backgrounds. After the fix, both themes produced matching explicit colour schemes and option colours/backgrounds. Selection of the equal-length setting and lane succeeded; no printer commands were sent. 

### Physical printer verification — passed (2026-12-07)

The current 2.9.0 package was downloaded from the private release-preparation repository and transferred to the physical CC1. The installer check identified an existing 2.9.0 installation and selected `Mode: same version`. The update succeeded. The expanded supply-length calibration dropdown in Mainsail was visually checked in both light and dark colour schemes; the option text was readable in both. This confirms the Mainsail dropdown colour correction in actual use. No new calibration or print test is claimed by this verification. The subsequent public Git distribution test is recorded above.

## Limits

Only the documented COSMOS/AFC/frontend baseline is supported. First-install distances are placeholders and must be calibrated before normal loading or printing. No new hard calibration lockout is implemented. Unsupported or ambiguous configurations require manual review rather than bypassing safety checks. No individual support, maintenance or future compatibility is promised.

## v2.9.1 validation

144 offline tests passed on the final v2.9.1 driver in four separate processes (65 + 25 + 26 + 28). All 25 hardware validation criteria are now satisfied on one physical CC1, including both runout scenarios and a successful four-colour endurance print with 121 consecutive tool changes on 2026-12-13. The 121-change print was accepted in place of the originally planned 180-change test. The full v2.9.1 installer has not yet been verified on physical hardware. Independent installation on a second physical CC1 remains unconfirmed.

The four offline suites must be run independently because their test stubs share global module state in a combined discovery run. The driver source differs from the hardware-tested dev6g3 only in its version string. No native AFC source files were changed.

### Extended hardware validation — 2026-12-13

- Successfully completed a four-colour print with 121 consecutive tool changes.
- All 121 tool changes completed successfully.
- 17 communication timeout events recovered automatically.
- No AFC errors, warnings or error-related print interruptions during the test.

The 121-change print was accepted as the endurance test, rather than the originally planned 180-change run. This validates the tested transport and recovery behaviour, not a fresh installation of the complete v2.9.1 package.

## v2.9.2 validation — 2026-12-18

337 offline driver tests passed in 11 independent processes. On one physical CC1, development testing included a successful 164-tool-change print, initial parking and RFID identification. The last hardware tests of the release driver (dev17) successfully identified a moving red Rapid PLA+ tag beside a stationary black tag, and two identically tagged black spools, with the neighbor moved and restored when required. The driver has no functional changes since those tests. Download of the public v2.9.2 tag and installation as an update from dev17 have been verified on the physical CC1. Independent first installation on another printer and post-update print testing are not yet verified.
 
### Hardware-tested RFID cases

| Scenario | Result |
| --- | --- |
| Untagged spool during development | Initial feed and parking completed; optional RFID retries did not interrupt loading. |
| Correct target tag with empty sibling reader lane | Identification passed during development. |
| Identical black profiles and red target with black neighbor, ordinary detection | Identification passed in dev16 without unnecessary shift in the successful cases. |
| Stationary black tag immediately at reader, moving red target (dev17) | Earlier shift during initial feed; measured neighbor retraction 47 mm, return 46 mm by encoder; 3 red hits after shift and no black hits; correct panel assignment. |
| Identical black tags, stationary neighbor directly at reader (dev17) | Neighbor moved during initial feed and returned by 47 mm; 7 black hits separated by no-tag phases after shift; correct panel assignment. |

### Offline coverage and limits

The 11 test processes cover transport, runout, parking, recovery, bypass, coupled acknowledgement recovery, catalog metadata, moving RFID scans, identical tags, optional neighbor shifts and actual motion fault regressions. The final driver is identical to dev17 except for its version identifier. The installer logic, panel, catalog and configuration files are unchanged. Simulated short/zero travel, bounded correction, lost acknowledgements, timeout, and hard motion errors are **offline** checks, not physical fault-injection tests.

The reader is shared by two adjacent lanes; a returned slot index or matching SKU is not proof of physical tag identity. Correct lane occupancy and existing metadata matter. Small tolerable park deviations can accumulate across repeated shifts without fresh normal parking. Tags must be compatible and correctly written; app-specific writing instructions are not yet validated. No guarantee of identification for every tag placement, firmware or spool. In ambiguous cases use manual settings. Genuine motion or safety faults must still be reported. The public final package has been installed as an update on the physical CC1; this does not establish a fresh installation on a second device.


### Public release distribution and installation — 2026-12-18

- Successful shallow HTTPS clone of the public `v2.9.2` tag on the physical CC1, resolving to commit `e63f97d18379114474b01a1855d15e6114b5d82e61931be1aafd4e8cf354867c`.
- All 16 package SHA-256 checksums returned `OK`.
- `install.py check --diff` recognized `2.9.2-native-dev17` and selected update mode; only the driver and installation manifest required changes.
- The confirmed installation completed successfully, stopped and started Klipper and Moonraker, and retained the Fluidd panel and existing `/etc/webui` symlink.
- Final installer status: `Installed: 2.9.2 | package: 2.9.2`; `Interrupted work: False`.

This confirms the public release download and supported update transaction on one physical CC1. Klipper Ready and normal AFC panel functionality were confirmed on the physical CC1 after the update. A new print after the final update has not yet been separately confirmed. The hardware-validated dev17 driver differs from the release driver only in its version identifier. The published `v2.9.2` tag is the new development reference. The published tag and installer package remain unchanged; this record is a documentation-only update on `main`.
