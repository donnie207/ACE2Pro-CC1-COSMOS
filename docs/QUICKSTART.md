# Quick start

**Supported software baseline:** COSMOS 26.11.0, native AFC 1.2.16, Fluidd 1.38.1 or supported CC1 Mainsail 2.19.0. This is not a firmware installer. Other hardware and firmware combinations are not supported by this release.

**Firmware updates:** Do not enable automatic firmware or software updates, where available. COSMOS, AFC, the web interface or ACE 2 Pro firmware updates may break compatibility. Verify compatibility before updating any of these components.

**Required hardware before installation:**

- CC1 with a retrofitted CANVAS toolhead board and functional pre-gear filament sensor.
- Original external CC1 filament sensor retained and connected as the AFC hub sensor.
- One Anycubic ACE 2 Pro (four lanes), with a four-to-one merger before the external sensor.
- Anycubic KS1/K3 USB-to-RS485 adapter and original CANVAS cable repinned at its mainboard-side connector only.
- Native CANVAS feeder disabled.

**Printable hub mounting adapter:** For attaching the Anycubic four-to-one filament merger to the original external CC1 filament sensor, see the [printable hub adapter on Printables](https://www.printables.com/model/1820714-anycubic-filament-hub-to-elegoo-centauri-carbon-fi), referenced in [Shawn's original CosmoACE AFC project](https://github.com/shawn-makes-stuff/cosmoace_afc). Thanks to Shawn for sharing this hardware solution and the original integration work. The model is provided by its original source under its own terms; no model files are redistributed here.

**Hardware modification is required.** A stock CC1 without the CANVAS toolhead board is not supported. The original CANVAS cable must be repinned at the mainboard-side connector before use with the ACE adapter. Do not repin the adapter itself or the other end of the CANVAS cable. Verify the connector pinout and electrical compatibility with both devices powered off and disconnected before wiring. The software does not perform hardware modifications. Follow the [CANVAS port wiring diagram and pin mapping](../ACE_2_9_3_Final/README.md#canvas-port-wiring) before connecting the adapter.

Read the full [English installation guide](../ACE_2_9_3_Final/README.md). Confirm the mechanical installation, sensor wiring and filament path match the supported configuration before installing. Do not infer a wiring diagram or hardware specification from the software alone.

1. With the printer fully idle (no printing, pause, movement or calibration) and the filament path empty for a first installation, log in via root SSH.
2. Download via Git using the fixed `v2.9.3` tag:

```sh
cd /user-resource && \
git clone --depth 1 --branch v2.9.3 https://github.com/donnie207/ACE2Pro-CC1-COSMOS.git ACE2Pro-CC1-COSMOS-2.9.3 && \
cd ACE2Pro-CC1-COSMOS-2.9.3/ACE_2_9_3_Final
```

Git 2.53.0 is available on the tested CC1. Internet access, working DNS and HTTPS are required for the download. If the destination already exists, do not delete it automatically; use a different destination or inspect the existing checkout. The public tag-pinned clone and read-only installer check have been verified on the physical CC1 with an earlier release. Stop if any command fails.

No separate ZIP is published.

3. From the package directory, review the system and proposed configuration changes:

```sh
sha256sum -c SHA256SUMS.txt
python3 install.py status
python3 install.py check --diff
```

If the check fails, stop; do not bypass the compatibility checks or overwrite unrelated configuration files.

4. For a first installation:

```sh
python3 install.py install --idle-confirmed --empty-path-confirmed
```

For an update of a supported existing native ACE installation:

```sh
python3 install.py install --idle-confirmed
```

Confirm only after reviewing the planned changes. Verify Klipper Ready and reload your browser (Ctrl+F5).

5. **Calibrate before normal loading or printing.** The installer uses placeholders (330 mm hub distance per lane, 120 mm park distance, 100 mm Bowden distance for loading and unloading). These are not measurements. There is no hard software lockout for uncalibrated paths. Verify ACE connection, hub and toolhead sensor readings. Use the existing panel supply-path calibration, then Bowden calibration, following all on-screen prerequisites. Save the measured values and restart Klipper as instructed. Observe the first load/unload test.

For supported firmware switches between Fluidd and Mainsail, run the following only when the printer is idle:

```sh
config-manager ui web_ui fluidd && sync && reboot
```

or:

```sh
config-manager ui web_ui mainsail && sync && reboot
```

No ACE reinstall is required for this switch.

## RFID/NFC filament identification

Optional identification during initial staging is described in the [RFID/NFC guide](RFID.md). Tags are not required for normal loading or manual filament settings.

## Maintenance

The full installation guides explain repair, recovery, supported legacy downgrade and uninstall. Use the matching version's installer. Never delete the temporary installation work directory during an interrupted transaction. The project is supplied as-is, with no individual support or maintenance commitment.
