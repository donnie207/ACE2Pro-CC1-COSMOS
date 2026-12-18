# ACE 2 Pro for Elegoo Centauri Carbon 1

**Independent community add-on for COSMOS — version 2.9.2.**

[Installation guide](ACE_2_9_2_Final/README.md) · [Quick start](docs/QUICKSTART.md) · [Panel guide](docs/PANEL_GUIDE.md) · [Release notes](RELEASE_NOTES.md) · [Changelog](CHANGELOG.md)

This project enables one Anycubic ACE 2 Pro (four lanes) on a CC1 using the native AFC integration in COSMOS. It extends the existing AFC widget in both Fluidd and Mainsail rather than replacing the original printer software.

## Multicolour printing

An articulated multicolour print and the Centauri Carbon 1 with the ACE 2 Pro.

<p>
  <img src="docs/images/prints/multicolour-print.webp" alt="Finished multicolour articulated gecko on the CC1 build plate" width="48%">
  <img src="docs/images/prints/cc1-ace2-setup.webp" alt="Elegoo Centauri Carbon 1 with the Anycubic ACE 2 Pro and the multicolour print on its build plate" width="48%">
</p>

## Supported system

| Component | Supported baseline |
| --- | --- |
| Printer | Elegoo Centauri Carbon 1 |
| Filament changer | Anycubic ACE 2 Pro, one unit |
| Firmware | COSMOS 26.11.0 |
| AFC | Native 1.2.16 shipped with the supported COSMOS build |
| Web interface | Fluidd 1.38.1 or supported CC1 Mainsail 2.19.0 |
| CANVAS toolhead | Retrofitted CANVAS toolhead board with a working pre-gear filament sensor |
| External filament sensor | Original CC1 frame-mounted filament sensor, retained and wired as the AFC hub sensor |
| Filament path | Four-to-one filament merger upstream of the original external sensor |
| ACE connection | Anycubic KS1/K3 USB-to-RS485 adapter; original CANVAS cable repinned at its mainboard-side connector only |
| Native CANVAS feeder | Disabled; must not operate alongside the ACE |

**Printable hub mounting adapter:** For attaching the Anycubic four-to-one filament merger to the original external CC1 filament sensor, see the [printable hub adapter on Printables](https://www.printables.com/model/1820714-anycubic-filament-hub-to-elegoo-centauri-carbon-fi), referenced in [Shawn's original CosmoACE AFC project](https://github.com/shawn-makes-stuff/cosmoace_afc). Thanks to Shawn for sharing this hardware solution and the original integration work. The model is provided by its original source under its own terms; no model files are redistributed here.

**Hardware modification is required.** A stock CC1 without the CANVAS toolhead board is not supported. The original CANVAS cable must be repinned at the mainboard-side connector before use with the ACE adapter. Do not repin the adapter itself or the other end of the CANVAS cable. Verify the connector pinout and electrical compatibility with both devices powered off and disconnected before wiring. The software does not perform hardware modifications. See the [CANVAS port wiring diagram and pin mapping](ACE_2_9_2_Final/README.md#canvas-port-wiring) before connecting the adapter.

Other versions and hardware combinations are not claimed to be compatible. COSMOS is a resource-constrained system; do not bypass the installer's compatibility checks.

**Firmware updates:** Do not enable automatic firmware or software updates, where available. COSMOS, AFC, the web interface or ACE 2 Pro firmware updates may break compatibility. Verify compatibility before updating any of these components.

## Web interfaces

The ACE integration extends the native AFC card in both supported web interfaces. The following screenshots show the same physical printer using Fluidd and Mainsail.

### Fluidd

![ACE 2 Pro — native AFC card in Fluidd](docs/images/fluidd/overview.webp)

### Mainsail

![ACE 2 Pro — native AFC card in Mainsail](docs/images/mainsail/overview.webp)

See the [illustrated panel guide](docs/PANEL_GUIDE.md) for the action menu, filament management, settings, calibration dialogs and encoder diagnostics.

*Screenshots show an individual printer configuration. Filament path lengths, speeds and temperatures are examples, not installation defaults.*

## Features

- Native AFC integration with filament loading, unloading and multicolour tool changes.
- Feed Assist and Infinite Spool.
- Fluidd and Mainsail integration, filament and material management, encoder diagnostics and calibration tools.
- Local installer with version detection, configuration review, update, repair, recovery and uninstall.
- Existing user configuration and calibration values preserved on supported upgrades.

### What's new in v2.9.2

- Automatic NFC/RFID identification during initial filament staging, including catalog product matching, manufacturer, colour and the catalog's Orca filament ID.
- Improved shared-reader handling: distinguish neighboring tag data, collect candidates throughout staging, briefly accelerate scans after read errors and, only when indicated, move and restore the neighboring spool.
- Improved handling of identical tags, empty neighboring lanes and spools without readable tags. Ambiguous or unavailable RFID data falls back to manual settings.
- Improved recovery from missed motor acknowledgements and RFID read timeouts.
- Added a 20 mm safety reserve to automatic initial filament staging without changing saved calibration.
- Allow bypass activation when the currently loaded lane is providing Feed Assist; the normal unload and clear-path checks still apply.

See the [RFID/NFC guide](docs/RFID.md) for supported tags, setup and limitations.

## Getting started

[Quick start](docs/QUICKSTART.md) · [Panel guide](docs/PANEL_GUIDE.md)

Installation uses a shallow clone of the fixed `v2.9.2` tag directly on the printer over SSH. Git 2.53.0 is available on the tested CC1.

```sh
cd /user-resource && \
git clone --depth 1 --branch v2.9.2 https://github.com/donnie207/ACE2Pro-CC1-COSMOS.git ACE2Pro-CC1-COSMOS-2.9.2 && \
cd ACE2Pro-CC1-COSMOS-2.9.2/ACE_2_9_2_Final && \
sha256sum -c SHA256SUMS.txt && \
python3 install.py check --diff
```

This only downloads and checks the package. Read the [quick start](docs/QUICKSTART.md) and [full installation and calibration instructions](ACE_2_9_2_Final/README.md) before running the installer. Internet access on the printer is required for the Git download. No separate installation ZIP is published.

**Important:** Remove all filament from the path before a first installation. The printer must be completely idle. The first-install values are conservative placeholders, not measured dimensions. Calibrate all necessary filament paths and the Bowden length before normal loading or printing; no hard calibration lockout is implemented. Observe the first load/unload test.

The installer is restricted to the supported system baseline and refuses unsupported or ambiguous configuration conflicts.

## Validation and limitations

337 offline driver tests passed in 11 independent processes. On one physical CC1, development testing included a successful 164-tool-change print, initial parking and RFID identification. The last hardware tests of the release driver (dev17) successfully identified a moving red Rapid PLA+ tag beside a stationary black tag, and two identically tagged black spools, with the neighbor moved and restored when required. The driver has no functional changes since those tests. Download of the public v2.9.2 tag and installation as an update from dev17 have been verified on the physical CC1. Independent first installation on another printer and post-update print testing are not yet verified. See the [validation record](docs/VALIDATION.md).

## Project status — no support or maintenance commitment

This is a private hobby project shared with the community as-is. It is not a commercial product and is not affiliated with or endorsed by Elegoo, Anycubic, OpenCentauri or AFCProject.

No individual support, bug fixes, feature requests, future updates or compatibility with future firmware versions are promised. Installation and use are at your own risk, subject to applicable law and the applicable license terms. Other developers may maintain or fork the project under the applicable license.

## License and credits

Software license: GNU GPL version 3; see [LICENSE](LICENSE) and [source origins and licensing](ACE_2_9_2_Final/THIRD_PARTY.md).

Thanks to [OpenCentauri/COSMOS](https://github.com/OpenCentauri/cosmos), [AFCProject](https://github.com/AFCProject/AFC-Klipper-Add-On), [CosmoACE AFC](https://github.com/shawn-makes-stuff/cosmoace_afc), [multiACE](https://github.com/decay71/multiACE), Kalico, Fluidd, Mainsail and OrcaSlicer contributors. The installed upstream application distributions are not bundled in the add-on. The [factory catalog](docs/CATALOG.md) and [catalog data license notice](docs/CATALOG_LICENSE.md) describe the separate Orca-derived data, attribution and applicable rights.

### AI-assisted development

This project was developed with extensive assistance from OpenAI's ChatGPT, including code development, debugging, software testing, documentation and release preparation. Hardware testing and final decisions were carried out by the project maintainer.
