# Source origins and licensing

## ACE software

The ACE 2 Pro CC1 add-on software is distributed under the GNU General Public License, version 3 (see [LICENSE](LICENSE)). The native extension declares GPL-3.0-only. The add-on is provided in editable source form, including its installer, Python and JavaScript sources, CSS and configuration files. Preserve upstream copyright and license notices.

This project is independent of the upstream projects. Its CC1-specific transport integration, motion overrides, installer and frontend extensions were developed and adapted in 2026; this source distribution is dated 2026-12-07.

## Upstream projects and attribution

- [OpenCentauri/COSMOS](https://github.com/OpenCentauri/cosmos), release 26.11.0, GNU GPLv3 at repository level. The local motion overrides adapt the CC1 `macros.cfg` and `shared-macros.cfg` conventions and macro code from that release. They are modified versions, not stock COSMOS files.
- [AFCProject/AFC-Klipper-Add-On](https://github.com/AFCProject/AFC-Klipper-Add-On), native AFC 1.2.16 as shipped in COSMOS; examined snapshot [b1e8e18ba0a155440f5903b6e1a7c07dd4ba7bc4](https://github.com/AFCProject/AFC-Klipper-Add-On/tree/b1e8e18ba0a155440f5903b6e1a7c07dd4ba7bc4). The upstream AFC_ACE2.py and AFC_ACE.py notices identify AFCProject, copyright 2026, and GPLv3. The earlier CC1 hybrid development source retained AFCProject copyright 2024–2026. This release extends the installed native AFC implementation rather than distributing those complete drivers.
- [shawn-makes-stuff/cosmoace_afc](https://github.com/shawn-makes-stuff/cosmoace_afc), GNU GPLv3: backend foundation of the earlier CC1 integration. The precise historical checkout is not established; credit is retained without claiming that the current extension is a verbatim copy.
- [decay71/multiACE](https://github.com/decay71/multiACE), GNU GPLv3: ACE2 protocol implementation by decay71, credited in upstream AFC_ACE2.py for wire framing, CRC, command opcodes, protobuf field layouts and response decoding.
- [Kobra-S1/ACEPRO](https://github.com/Kobra-S1/ACEPRO), GNU GPLv3: ACE Pro command implementation credited in upstream AFC_ACE.py. The earlier hybrid driver also credited CosmoACE and [printers-for-people/ACEResearch](https://github.com/printers-for-people/ACEResearch) for ACE Pro protocol knowledge. These research references do not imply that their source files are redistributed here.
- Kalico (examined baseline 122c70c8c04bed1c97f316b76650bdfdc192b7ab with COSMOS patches), Fluidd 1.38.1 and supported CC1 Mainsail 2.19.0: the existing installed software is used locally. Complete upstream AFC, Kalico, COSMOS and frontend distributions are not included. The installer creates local overlay views of the installed frontend.

## Separate catalog data

The factory catalog and its provenance record contain product names, interoperability identifiers, profile references and numerical temperatures. See [catalog data licensing](../docs/CATALOG_LICENSE.md) and [catalog sources](../docs/CATALOG.md). The upstream OrcaSlicer AGPLv3 license is included verbatim; the GPL software license does not override applicable third-party data rights. No complete slicer profiles or proprietary profile-cache archives are distributed.

Product and project names identify compatibility and data sources only and do not imply endorsement. The project is supplied as-is, subject to the applicable licenses and law.
