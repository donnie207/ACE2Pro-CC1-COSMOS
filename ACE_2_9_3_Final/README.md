# ACE 2 Pro for COSMOS CC1 — 2.9.3

Independent add-on for the Elegoo Centauri Carbon 1 and one Anycubic ACE 2 Pro (four lanes). Native AFC integration for Fluidd and Mainsail. This is not a separate printer firmware.

## Requirements

### Required hardware

- Elegoo Centauri Carbon 1 fitted with the CANVAS toolhead board and its functioning pre-gear filament sensor. The tested toolhead sensor input is `!hotend:PB2`.
- Retain the original external, frame-mounted CC1 filament sensor. It is connected to its original mainboard input (`PC0`) and serves as the AFC hub sensor in this integration.
- One Anycubic ACE 2 Pro (four lanes), with a four-to-one filament merger directly upstream of the external filament sensor. Retain the PTFE path from that sensor to the toolhead.
- Anycubic KS1/K3 USB-to-RS485 adapter. Repin the original CANVAS cable at its mainboard-side connector only; the adapter itself is not repinned.
- The native CANVAS feeder must be disabled and must not operate alongside the ACE. The CANVAS toolhead board and its sensor remain required.

**Printable hub mounting adapter:** For attaching the Anycubic four-to-one filament merger to the original external CC1 filament sensor, see the [printable hub adapter on Printables](https://www.printables.com/model/1820714-anycubic-filament-hub-to-elegoo-centauri-carbon-fi), referenced in [Shawn's original CosmoACE AFC project](https://github.com/shawn-makes-stuff/cosmoace_afc). Thanks to Shawn for sharing this hardware solution and the original integration work. The model is provided by its original source under its own terms; no model files are redistributed here.

The supported filament path is:

```text
ACE 2 Pro (4 lanes) -> 4-to-1 merger -> original external CC1 sensor
                    -> PTFE tube -> CANVAS pre-gear sensor -> extruder
```

**Hardware modification is required.** A stock CC1 without the CANVAS toolhead board is not supported. The original CANVAS cable must be repinned at the mainboard-side connector before use with the ACE adapter. Do not repin the adapter itself or the other end of the CANVAS cable. Verify the connector pinout and electrical compatibility with both devices powered off and disconnected before wiring. The software does not perform hardware modifications.

### CANVAS port wiring

Use the original CANVAS cable and the Anycubic KS1/K3 USB-to-RS485 adapter. Repin only the mainboard-side connector of the original CANVAS cable; the adapter and the opposite cable end remain unchanged.

![Schematic CANVAS port to Anycubic ACE 2 Pro adapter signal mapping](../docs/images/hardware/canvas-ace2-wiring.svg)

| CC1 CANVAS mainboard pin | Anycubic adapter USB-side contact |
| --- | --- |
| 1 — 24 V | **Do not connect** |
| 2 — GND | GND |
| 3 — 5 V | **Do not connect** |
| 4 — DM (USB D−) | D− |
| 5 — DP (USB D+) | D+ |

The adapter contact marked NC remains unconnected. This is the USB-side signal mapping, not the native RS485 pinout at the ACE 2 Pro. The ACE 2 Pro has its own power supply.

**Electrical safety:** Disconnect both devices from power before repinning. Do not connect the CC1's 24 V or 5 V supply pins to the adapter. Insulate unused contacts and verify actual pin numbering, connector orientation, continuity and absence of shorts before powering on. Wire colours are not standardized. The diagram reproduces the project's earlier schematic mapping; the physical orientation of the mainboard connector and exact cable contact positions have not been independently verified. Do not use the diagram as a physical connector template. Stop if the actual wiring cannot be identified unambiguously.

### Software and installation prerequisites

- COSMOS 26.11.0, its supported native AFC 1.2.16 files, Fluidd 1.38.1 or the supported CC1 Mainsail 2.19.0 build.
- Root SSH, Python 3, Git, and working internet access, DNS and HTTPS for the download.
- Completely idle printer (no printing, pause, movement or calibration). Remove all filament from the path before first installation or uninstall.
- Other firmware/AFC versions, foreign or hybrid feeder installations and ambiguous configuration conflicts are not automatically migrated. Do not bypass compatibility checks.

**Firmware updates:** Do not enable automatic firmware or software updates, where available. COSMOS, AFC, the web interface or ACE 2 Pro firmware updates may break compatibility. Verify compatibility before updating any of these components.

## Download and installation

The sole documented distribution method is Git. No separate installation ZIP is published. The following commands require the repository to be public and the version tag to exist. Stop if any command fails; do not automatically delete an existing checkout.

```sh
cd /user-resource && \
git clone --depth 1 --branch v2.9.3 https://github.com/donnie207/ACE2Pro-CC1-COSMOS.git ACE2Pro-CC1-COSMOS-2.9.3 && \
cd ACE2Pro-CC1-COSMOS-2.9.3/ACE_2_9_3_Final && \
sha256sum -c SHA256SUMS.txt && \
python3 install.py status && \
python3 install.py check --diff
```

Review the read-only plan. Resolve reported conflicts before continuing. Git 2.53.0 is available on the tested CC1; the public tag-pinned clone and read-only installer check passed on the physical CC1 with an earlier release.

**First installation** (empty filament path, idle printer):

```sh
python3 install.py install --idle-confirmed --empty-path-confirmed
```

**Update of a supported existing native ACE installation** (idle printer):

If the driver was manually replaced with a development patch, the installed manifest may still refer to the previous version. The normal check intentionally rejects modified installations. After reviewing the installed files and saving a backup, use `python3 install.py repair --idle-confirmed` only on a supported, idle printer and confirm the displayed plan. Do not manually edit the manifest or bypass the integrity checks.

```sh
python3 install.py install --idle-confirmed
```

Confirm with `y` only after reviewing the plan. The optional `--yes` flag is an explicit non-interactive confirmation. Verify Klipper Ready and reload the browser (Ctrl+F5). The ACE settings show the installed version. A healthy identical version needs no restart. Installation can be prepared without serial probing of a connected ACE. Hardware testing successfully verified startup with the ACE switched off and automatic connection after powering it on.

## First commissioning — before normal loading or printing

The first-install values are conservative placeholders, not measured physical dimensions or universally validated safe values. Calibration is required; no new hard calibration lockout is implemented.

| Parameter | Initial value |
| --- | ---: |
| Hub distance (each of lanes 1–4) | 330 mm |
| Park distance | 120 mm |
| Bowden distance (load and unload) | 100 mm |
| Automatic staging | Enabled, initially 190 mm (330 − 120 − 20; manual placeholder 210 mm) |
| Feed / retract speed | 50 / 75 mm/s |
| Approach distance / speed | 75 mm / 15 mm/s |
| Gear push / eject buffer | 8 / 500 mm |
| Tool load / unload speed | 8 / 15 mm/s |
| Serial connection | Auto |

1. Connect and power the ACE. Verify communication, sensors, mechanical filament path and tube routing. Stop if sensor readings are implausible.
2. Select the ACE supply-length calibration in the ACE settings. The printer must be idle, bypass off, hub and toolhead clear, and the selected lane empty. Choose equal or individual paths to match the actual setup. Start preparation in the panel, then insert filament as instructed until it reaches the feed rollers. Start and observe the measurement, review and save the result, and perform the prompted Klipper restart. Measure unequal paths separately.
3. Calibrate Bowden only after valid supply-path calibration. The selected lane must be correctly parked and the hub and toolhead clear. Follow the displayed prerequisites, review and save the result, and restart Klipper.
4. Observe a controlled load/unload test before normal printing. Stop on errors instead of repeatedly commanding movement. Cancel an open calibration through the panel rather than manually deleting internal session data.

## Configuration and backups

- The central `printer.cfg` is retained. First installation adds only necessary ACE sections before an existing SAVE_CONFIG block and creates `printer.cfg.bak` alongside it. An existing backup is not overwritten; resolve a name conflict manually.
- Updates preserve individual transport settings, calibration, materials and user configuration. The former `cc1-motion-preview.cfg` include is replaced with `ace2_cc1_motion.cfg` without duplicate includes; the old file is retained.
- For actual panel configuration changes, only `printer.cfg.ace-panel.bak` is updated.
- No permanent installation archives are created; historical backups are never rotated or deleted. `/etc/ace2-cc1-install/manifest.json` manages installation state. Existing historical files are not update prerequisites.
- Temporary recovery data resides in `/user-resource/ACE2Pro-installation-in-progress` during installation. It is removed after a successful transaction but may remain after an interruption. Do not manually delete interrupted work.

## Material catalog

The factory catalog uses temperatures from a fixed public OrcaSlicer source snapshot. It retains all 356 material names and the 141 existing Orca filament IDs. The 141 exactly mapped profiles provide regular-layer nozzle and textured-plate setpoints; the remaining 215 entries have no temperature defaults. These are slicer preset values, not manufacturer ranges or proof of compatibility with this printer, build plate or ACE. Verify suggestions against the actual slicer profile before saving them.

See [catalog documentation](../docs/CATALOG.md) for data sources and temperature selection, and [catalog data licensing](../docs/CATALOG_LICENSE.md) for attribution and applicable rights.

## Maintenance and troubleshooting

From the package directory:

```sh
python3 install.py status
python3 install.py check --diff
python3 install.py repair --idle-confirmed
python3 install.py recover --idle-confirmed
python3 install.py uninstall --idle-confirmed --empty-path-confirmed
```

These are separate commands for different situations, not a sequence to run together. Repair confirms replacement of damaged managed files; conflicts with foreign files are not forced. Recovery is only intended for interrupted transactions. The installer checks Klipper readiness after restart and restores the previous file state on failure where safe. Retain the error output. Do not restart or delete the work directory during installation.

Uninstall removes only clearly identifiable managed files and configuration entries, not the entire printer.cfg. Ambiguous custom configuration may require manual review. Backups and user data are retained. Before reinstalling, inspect retained backups, inactive motion files and AFC state; the installer may stop on name conflicts.

## Automatic filament identification

RFID metadata is optional and is applied only after confirmed initial parking. See the [RFID/NFC guide](../docs/RFID.md) for supported tags, shared-reader behavior and limitations. Manual filament settings remain available. No ACE firmware changes are required.

## Validation and support

Automated tests used original COSMOS, AFC and frontend files, the real COSMOS/Kalico configuration parser, simulated services/filesystems and browser tests. Hardware validation on one CC1 using the release's transport logic successfully covered both web interfaces, loading/unloading and a two-colour print. The catalog was revised afterwards and has isolated software validation. A same-version update to the current 2.9.0 package succeeded on the physical CC1, and Mainsail dropdown readability was verified in both light and dark themes. Startup with the ACE switched off, automatic late connection and restoration of the saved loaded-lane state passed hardware validation. Independent first installation on another physical CC1 remains unconfirmed. Installation recovery was tested through simulated interruptions and failures.

This is a completed hobby project provided as-is, with no individual support or maintenance commitment. See the [quick start](../docs/QUICKSTART.md), [panel guide](../docs/PANEL_GUIDE.md), [release notes](../RELEASE_NOTES.md), [LICENSE](LICENSE) and [THIRD_PARTY.md](THIRD_PARTY.md).


### v2.9.3 validation

337 offline driver tests passed in 11 independent processes. On one physical CC1, development testing included a successful 164-tool-change print, initial parking and RFID identification. The last hardware tests of the release driver (dev17) successfully identified a moving red Rapid PLA+ tag beside a stationary black tag, and two identically tagged black spools, with the neighbor moved and restored when required. The driver has no functional changes since those tests. Full installation of the assembled v2.9.3 package and independent testing on another printer are not yet verified. See [validation](../docs/VALIDATION.md).
