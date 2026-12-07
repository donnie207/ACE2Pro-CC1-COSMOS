# ACE 2 Pro for CC1 — 2.9.0

Independent community add-on for the Elegoo Centauri Carbon 1 and one Anycubic ACE 2 Pro under COSMOS 26.11.0 / native AFC 1.2.16.

## Features

- Native AFC integration in Fluidd and Mainsail, including load, unload, multicolour tool changes, Feed Assist and Infinite Spool.
- ACE supply-length, Bowden and filament-position calibration tools.
- Filament editor, material catalog with 141 Orca profile mappings, integrated dryer controls, and read-only encoder diagnostics.
- Version-aware installer with configuration review, repair, recovery and uninstall. Existing user calibration and configuration are preserved on supported upgrades.
- One-time first-install configuration backup and a rolling panel configuration backup. No permanent installation archives.
- Native light/dark dropdown styling in Mainsail.

## Required hardware

A CC1 fitted with the CANVAS toolhead board, its pre-gear filament sensor, the original external CC1 filament sensor, a four-to-one filament merger, and an Anycubic KS1/K3 USB-to-RS485 adapter, and the original CANVAS cable repinned at its mainboard-side connector only is required. The native CANVAS feeder must be disabled. Hardware prerequisites are detailed in the [installation guide](ACE_2_9_0_Final/README.md).

## Installation

Use the Git installation method in the [quick start](docs/QUICKSTART.md) and [complete installation guide](ACE_2_9_0_Final/README.md). No separate installation ZIP is distributed. First installation requires an idle printer and an empty filament path. Initial distances are placeholders; complete the required calibration and observe a controlled load/unload test before printing. Do not bypass compatibility checks.

## Validation

Hardware validation on one physical CC1 successfully covered both supported interfaces, loading/unloading and a two-colour print. Software validation covers transport, installer and browser checks; the revised catalog has isolated software validation. A same-version update to the current 2.9.0 package succeeded on the physical CC1, and Mainsail dropdown readability was verified in both light and dark themes. Startup with the ACE switched off, automatic late connection and restoration of the saved loaded-lane state passed hardware validation. Installation recovery was tested through simulated interruptions and failures. The public tag-pinned GitHub download, all 16 package checksums and the read-only installer check passed on the physical CC1 without an authentication prompt. Independent first installation on another physical CC1 remains unconfirmed. See the [validation record](docs/VALIDATION.md).

Provided as-is, without individual support, maintenance or future firmware compatibility commitments. See [software licensing and credits](ACE_2_9_0_Final/THIRD_PARTY.md) and [catalog data licensing](docs/CATALOG_LICENSE.md).
