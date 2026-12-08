# Sliver Consolidator — To-Do List

**Branch:** [merging_main_into_sliver_cons_eidt](https://github.com/cjsostad/designatedlands_main/tree/merging_main_into_sliver_cons_eidt)

## Objective

The primary goal is to reduce the number of rows in the final Excel spreadsheet while preserving accurate Critical Habitat area, designation and restriction information. We do not necessarily need to physically eliminate sliver polygons or change their geometry to achieve this. Keep the original spatial output as the authoritative source.

## Priority 1 — Essential corrections


- [ ] **Fix duplicate Python code from the merge.** Verify the Copilot cleanup of the five duplicated sections in `main.py`, particularly the repeated `planarized_out_name` argument. Run `python -m py_compile main.py` before testing.

- [ ] **Integrate consolidation into the spreadsheet output.** Currently Excel still uses the original intersection rows, with a 100,000-row capture limit. Aggregate compatible records from the full authoritative GDB data before exporting, so the spreadsheet actually contains fewer rows without losing coverage. Currently the records stored in Python memory do not automatically update when the spatial consolidation creates a new feature class.
The simplest fix
- If you want to retain the existing spatial consolidation methodology, you don't need to redesign the entire process. You need to change where the spreadsheet gets its records.
1. Run the CHA intersection.
2. Run the spatial sliver consolidation.
3. Read the records from the newly consolidated feature class.
4. Export those records to Excel.

- [ ] **Correct the CHA area calculations.** `ECCC_Cha_Area_Ha` is currently summed even though it represents the whole CHA and is repeated on every fragment. Retain one verified original area 

Change sum_fields = [
    "Overlap_Area_Ha",
    "ECCC_Cha_Area_Ha",
]

to 

sum_fields = [
    "Overlap_Area_Ha",
]

- [ ] **Expand the aggregation grouping criteria.** Group by CHA_Source_ID, primary designation, process order, the three restriction ratings and overlapping designations. Otherwise, fragments with different protection classifications could be combined and reported incorrectly.

- [ ] **Prevent duplication of overlap area.** Sum each original fragment's overlap area only once. If retaining the spatial dissolve, calculate each output feature's geodesic area individually; multiple dissolve results for one group must not each receive the full group's area.
This is a potential problem with how Sunny's code assigns area values to polygons after the Dissolve operation.

The code assumes that ArcGIS will always create exactly one dissolved feature for each group of slivers. However, under certain circumstances, ArcGIS can return multiple features for the same group.
Example 1 — When everything works correctly
Suppose these four slivers have identical grouping attributes.
Polygon	Designation	Overlap area
A	Legal OGMA	0.02 ha
B	Legal OGMA	0.03 ha
C	Legal OGMA	0.04 ha
D	Legal OGMA	0.01 ha
Total		0.10 ha

![Diagram](image.png)
Correct — One output record

Your current code sums the four areas and assigns 0.10 ha to the dissolved feature. This is correct.
Example 2 — Where the problem occurs
Now suppose ArcGIS returns two dissolved features for the same group, potentially because of adaptive tiling when processing complex geometry.

![Diagram](image2.png)



Incorrect — Area counted twice

Because both output features have identical grouping attributes, Sunny's code retrieves the same calculated group total and assigns it to both features.

The physical geometry still covers 0.10 ha, but your spreadsheet would incorrectly report 0.20 ha.
The simplest fix
After the Dissolve operation, recalculate the geodesic overlap area directly from each output feature's geometry.


arcpy.management.CalculateGeometryAttributes(    output_fc,    [["Overlap_Area_Ha", "AREA_GEODESIC"]],    area_unit="HECTARES")


Then recalculate Pct_of_Cha_Prot_by_LandDes using the newly calculated overlap area and the correct CHA denominator.

This ensures every feature receives its own actual area rather than the entire group's summed area.

Is this definitely happening in your current outputs? Not necessarily. It is a potential vulnerability in the code, rather than a confirmed occurrence in your production data. However, the correction is relatively simple and provides an additional safeguard against double-counting when generating the spreadsheet.

- [ ] **Add before-and-after quality assurance checks.** Confirm total overlap hectares and hectares by CHA, designation, restriction class and overlapping-designation combination match the original data. Check row reduction, verify percentages, and flag material discrepancies rather than relying on record counts alone.

## Priority 2 — Reporting integrity and maintainability

- [ ] **Fix attribute and source lineage handling.** Preserve required attributes, including the SARA agency, CHA source identity and newer unprotected-area fields. Avoid assigning arbitrary source IDs/names to multi-source groups; retain source identity in the grouping or a separate lineage table.

- [ ] **Make the sliver threshold configurable.** If keeping a small-polygon selection, replace the hard-coded 1,000 m² threshold with a named setting and clear units. Spreadsheet aggregation of equivalent records need not be limited to small polygons.

- [ ] **Improve logging.** Use the existing pipeline logger rather than only print statements, so row counts, area comparisons, warnings and failures are recorded.



- [ ] **Clean up imports and obsolete field references.** Review the module-loading and working-directory workarounds before changing them. Remove outdated FID references and check that the correct source CSV is loaded.

## Priority 3 — Optional spatial improvements

These are not prerequisites for a smaller, accurate spreadsheet.

- [ ] **Allow equivalent small polygons to merge with larger neighbours.** If a simplified spatial output is also useful, dissolve adjacent features with identical reporting attributes regardless of area. Preserve designation and restriction boundaries.

- [ ] **Improve physical sliver detection.** If true geometric sliver elimination is required later, consider width, compactness and adjacency as well as area. Do not automatically reassign genuine small polygons or change authoritative protection boundaries.

## Testing before merge to main

Test using one representative species or region, with the same input data and date/federal-removal settings for both methods. Verify that the spreadsheet has fewer rows, all protection and area totals reconcile to the full GDB, and the original spatial data remains unchanged. Review the results together before submitting a pull request.

