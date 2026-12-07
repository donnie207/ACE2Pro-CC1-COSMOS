# Filament catalog — OrcaSlicer-based data

The factory catalog in version 2.9.0 contains 356 material names in 13 manufacturer/group categories. 141 materials are mapped to exact Orca profile names and filament IDs and have both default temperatures. The remaining 215 material names have no Orca ID or temperature defaults.

## Source and resolution

The source for the mapped records is the fixed [OrcaSlicer commit 1f459a9f722046a022880f4d16d4e8ee6c22d210](https://github.com/OrcaSlicer/OrcaSlicer/tree/1f459a9f722046a022880f4d16d4e8ee6c22d210). All 141 mapped profile names and identifiers were matched to this snapshot. The resolution used 175 distinct profile files, including 34 additional ancestor profiles. Bundle filament indexes locate the parent profiles; child fields override parent fields within the same bundle.

The catalog stores the regular-layer `nozzle_temperature` and `textured_plate_temp` setpoints as equal-endpoint ranges for the existing validator. Scalar integer strings and uniform integer-string arrays are supported. Missing, ambiguous or out-of-range values are left blank. Accepted numeric ranges are 180–320 °C for the nozzle and 1–110 °C for the textured plate. The [temperature provenance record](temperature-provenance.json) lists the exact paths, blob hashes, inheritance chains, field origins and resulting catalog values for the two used fields.

These are Orca preset setpoints, not manufacturer-recommended ranges, not first-layer temperatures and not CC1-specific calibration. Many profiles target other printers. Check the actual slicer preset, material, nozzle, extruder and build plate before accepting a suggested value. Numerical bounds alone do not prove material compatibility.

## Attribution and validation

See the [catalog data license notice](CATALOG_LICENSE.md) and the [upstream AGPLv3 text](licenses/OrcaSlicer-AGPL-3.0.txt). The ACE software remains GPLv3. The data source and license scope are separate from the software license.

The catalog passed the original panel catalog validator in isolation (356 records; 141 complete pairs, 215 blank; all 712 temperature-field comparisons passed). No physical print using this catalog revision has been performed. See [validation](VALIDATION.md).
