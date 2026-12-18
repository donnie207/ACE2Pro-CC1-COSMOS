# Automatic RFID/NFC filament identification

Identification is optional. During normal initial feed, the driver reads compatible tags through the ACE's original firmware. When the filament is safely parked, it may fill in the material and colour, and a uniquely matching catalog product, manufacturer and Orca filament ID. Existing explicit product assignments and Spoolman assignments are not overwritten. The driver does not automatically change print temperatures.

## Tags and catalog mapping

For custom stock-format tags decoded with version 101, the product SKU can match a unique readable catalog entry. Use ASCII SKU values up to 16 bytes, derived from manufacturer and product name (spaces become hyphens, uppercase; Elegoo uses the prefix ELE). The tag's base material must match the catalog product; colour is encoded separately. The existing user catalog takes precedence over the factory catalog. An ambiguous or unknown SKU does not resolve a specific product; a valid basic tag may still provide material and colour.

Examples from the included catalog:

| SKU | Base material | Catalog product |
| --- | --- | --- |
| ELE-RAPID-PLA+ | PLA+ | Elegoo Rapid PLA+ |
| ELE-PETG-PRO | PETG | Elegoo PETG Pro |
| ELE-RAPID-PETG | PETG | Elegoo Rapid PETG |
| ELE-PAHT-CF | PAHT-CF | Elegoo PAHT-CF |
| ELE-ASA | ASA | Elegoo ASA |

These are decoded metadata examples, **not an NFC writer database or a complete byte-level tag format**. The writer must produce the compatible Anycubic tag structure, not merely an NDEF text record containing the SKU. A writing app and predefined tag database are not part of this release. Identical products may share the same SKU and colour; the driver does not require per-spool unique SKUs.

## Shared-reader behavior

- Two neighboring lanes share a reader. A response can contain data from a stationary neighbor.
- The driver collects valid candidates throughout confirmed forward feed and compares them with already occupied neighboring lane metadata. It also recognizes a tag appearing after a short verified no-tag sequence.
- A code-4 read error starts a bounded faster scan (100 ms minimum interval for one second) during motion. Repeated errors or matching neighbor responses can indicate interference; a single code 4 alone does not establish a conflict.
- If necessary and safe, the driver moves the parked neighboring filament by a nominal 50 mm (normal retract speed capped at 75 mm/s), then restores its measured travel. Motion is limited to one shift transaction with at most one bounded return correction. A 5 mm tolerance is used; true path, motion or ownership faults still require attention. Empty lanes do not need a shift; no shift is needed when the target is already confidently identified.
- RFID scanning is suppressed during active printing. At a paused print, optional identification can occur during permitted normal staging, but the optional neighbor movement is not performed.
- No readable or unambiguous tag is not a loading failure by itself: normal parking and manual filament settings remain available. If there is a genuine motion failure, follow the normal recovery instructions.

## Limitations

The ACE firmware does not expose a proven unique physical tag identifier to this path. Matching and appearance are heuristics, not guaranteed physical identity. Correct lane occupancy and existing neighbor metadata are important; tags placed at the reader in an otherwise empty lane, inaccurate metadata and unreadable/multiple conflicting tags can defeat attribution. Permitted small park deviations can accumulate if the same neighbor is shifted repeatedly without ordinary parking. Verify identification and correct ambiguous results manually in the AFC panel. See [hardware and offline validation](VALIDATION.md).
