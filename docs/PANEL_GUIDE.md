# Using the ACE panel

The add-on extends the native AFC card in Fluidd and Mainsail. The native AFC functions remain responsible for lane/tool assignment, load/unload and Infinite Spool. ACE-specific options are accessible through the AFC menu.

| Feature | Use |
| --- | --- |
| Calibrate ACE supply length | Measure the distance to the hub before Bowden calibration if not already valid. |
| Calibrate Bowden | Measure the hub-to-toolhead path after supply calibration. |
| Calibrate filament positions | Follow the on-screen preparation and confirmation steps. |
| Confirm park position | Only confirm after physically checking the filament path and fulfilling the displayed prerequisites. |
| Encoder diagnostics | Read feed information while idle, including a consistent loaded Feed Assist lane. Not during printing, pause or movement. |
| ACE settings | Review and save permitted configuration changes; restart Klipper when prompted. |
| Show Filament Manufacturer | Toggle the display preference in the AFC card's display menu. |
| Edit filament | Assign manufacturer, material, colour and available filament information to a lane. |
| Infinite Spool | Configure the next lane on runout using native AFC controls. |
| Dryer | Inspect dryer status and use the available dryer controls within appropriate material limits. |

The [factory catalog](CATALOG.md) uses Orca regular-layer nozzle and textured-plate setpoints for 141 exact profile mappings; 215 other material names have no default temperatures. Check the actual manufacturer's recommendations and the active slicer profile. A catalog entry is not a guarantee of ACE or CC1 material compatibility. Review suggestions before saving them as spool data.

Automatic tool changes are disabled in bypass mode. Do not repeatedly command filament motion when calibration or the physical sensor/path state is uncertain. Follow the panel's prerequisites and error messages. Settings are read-only during printing or pause.

Read the [quick start](QUICKSTART.md) and [full installation guide](../ACE_2_9_2_Final/README.md) and complete the required calibration before normal operation.

## Illustrated guide

The screenshots were captured on the same physical printer using Fluidd and Mainsail. Layout details differ slightly, but the ACE functions are available in both interfaces.

**Screenshots show an individual printer configuration. Filament path lengths and speed settings are examples, not installation defaults.** Spool temperatures and encoder readings are also illustrative values, not recommended settings or expected test results.

<details>
<summary><strong>ACE action menu</strong></summary>

The AFC action menu provides access to the calibration tools, encoder diagnostics, park-position confirmation and ACE settings.

| Fluidd | Mainsail |
| --- | --- |
| ![Fluidd ACE action menu](images/fluidd/actions-menu.webp) | ![Mainsail ACE action menu](images/mainsail/actions-menu.webp) |

</details>

<details>
<summary><strong>ACE settings — filament paths and speeds</strong></summary>

Review the individual lane distances, shared Bowden length, park distance and transport speeds. The automatic initial target is calculated from the hub distance minus the park distance and an additional 20 mm safety reserve. Follow the editing lock and unload the toolhead before changing settings. Save and restart Klipper when prompted.

**Fluidd**

| Filament paths | Speeds |
| --- | --- |
| ![Fluidd filament path settings](images/fluidd/settings-filament-paths.webp) | ![Fluidd speed settings](images/fluidd/settings-speeds.webp) |

**Mainsail**

| Filament paths | Speeds |
| --- | --- |
| ![Mainsail filament path settings](images/mainsail/settings-filament-paths.webp) | ![Mainsail speed settings](images/mainsail/settings-speeds.webp) |

</details>

<details>
<summary><strong>Filament management and colour selection</strong></summary>

The native filament editor includes manufacturer, material, Orca filament ID, weight, temperatures and colour. Check the actual filament specifications and slicer profile before accepting temperature suggestions. Use **Set spool** to save the intended spool data.

**Fluidd**

| Filament details | Colour selection |
| --- | --- |
| ![Fluidd filament editor](images/fluidd/filament-editor.webp) | ![Fluidd filament colour selection](images/fluidd/filament-color.webp) |

**Mainsail**

![Mainsail filament editor](images/mainsail/filament-editor.webp)

</details>

<details>
<summary><strong>Calibrate ACE supply length</strong></summary>

Measure the filament path to the hub before Bowden calibration. Select equal or individual tube lengths according to the actual setup. The selected lane must be empty; follow all other displayed prerequisites. Preparation disables automatic staging but starts no motion. Proceed according to the panel instructions.

**Fluidd**

![Fluidd ACE supply length calibration](images/fluidd/calibrate-supply-length.webp)

**Mainsail**

![Mainsail ACE supply length calibration](images/mainsail/calibrate-supply-length.webp)

</details>

<details>
<summary><strong>Calibrate Bowden</strong></summary>

Measure the Bowden path after valid supply-path calibration. Use an idle printer with both sensors clear, the toolhead unloaded and bypass disabled. Select the appropriate lane, follow the dialog prerequisites and review the measured length before saving.

**Mainsail example (the same calibration is available in Fluidd)**

![Mainsail Bowden calibration](images/mainsail/calibrate-bowden.webp)

</details>

<details>
<summary><strong>Calibrate filament positions</strong></summary>

Select the occupied lanes that need position calibration. As the dialog indicates, filament already loaded in the toolhead is automatically unloaded before this calibration and is not automatically reloaded afterwards. Observe the procedure and follow the panel instructions.

**Fluidd**

![Fluidd filament position calibration](images/fluidd/calibrate-positions.webp)

**Mainsail**

![Mainsail filament position calibration](images/mainsail/calibrate-positions.webp)

</details>

<details>
<summary><strong>Encoder diagnostics</strong></summary>

Read the stored motor and encoder movement counters while the printer is idle. The values are snapshots, not a live slip measurement. Interpret differences in the context of the actual movement and filament state.

**Fluidd**

![Fluidd encoder diagnostics](images/fluidd/encoder-diagnostics.webp)

**Mainsail**

![Mainsail encoder diagnostics](images/mainsail/encoder-diagnostics.webp)

</details>

No individual support or maintenance is promised.

## Automatic filament identification

The panel displays successfully identified filament metadata after parking. Review the [RFID/NFC guide](RFID.md). If a usable tag cannot be identified, use the normal filament editor; explicitly assigned product data and Spoolman assignments are protected.
