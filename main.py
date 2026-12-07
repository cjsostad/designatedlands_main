"""
Tested and working 05_29_26

Run the full designatedlands pipeline in sequence.

This script orchestrates the complete Designated Lands analysis for
British Columbia, combining 40+ spatial designation layers (parks,
conservancies, wildlife management areas, etc.) into two core output
feature classes plus a consolidated planarized CHA result:

  - designations_overlapping: all designations stacked/unioned, allowing
    overlapping polygons (a single area can carry multiple designations).
  - designations_planarized: a non-overlapping layer where each polygon
    is assigned the single highest-priority designation (based on
    process_order from the CSV).
  - designations_planarized*_sliver_consolidated: the planarized CHA
    intersection with small slivers dissolved by CHA/community group.

Pipeline steps:
  1. test-connection  — Verify the File Geodatabase is accessible.
  2. download         — Fetch each designation layer from BCGW via WFS
                        (or load from local file for manual sources).
                        Skips any layer already present in the GDB.
  3. preprocess       — Apply per-source operations (dissolve by attribute,
                        clip by another layer) and build the combined
                        BC land+marine boundary polygon.
  4. process-vector   — Build the two main output feature classes:
                        designations_overlapping and designations_planarized,
                        intersect them with CHA, and consolidate small slivers
                        in the planarized CHA output.
  5. process-raster   — (Optional, requires Spatial Analyst) Convert vector
                        outputs to raster TIFs for designation and
                        restriction levels.
  6. dump             — Export the two output feature classes from the
                        working GDB into a clean output File Geodatabase
                        (outputs/designatedlands_output.gdb).
  7. cleanup          — Remove intermediate feature classes (src_*, *_pp)
                        from the working GDB to free disk space.

Defaults (can be run with no arguments from VS Code):
  - Date filtering is OFF by default. Set START_DATE to a valid ISO date
    (YYYY-MM-DD) in the PIPELINE OPTIONS block to enable filtering;
    leave it as "" to run the full dataset.
  - Federal layers (National Parks, National Wildlife Areas, Migratory
    Bird Sanctuaries) are excluded by default.
  - Raster processing is off by default (no Spatial Analyst license).
  - All other steps run automatically.

To change options, edit the PIPELINE OPTIONS block at the top of main().

Usage:
    python main.py
    python main.py --config path/to/config.cfg
    python main.py --verbose
"""
import argparse
import csv
import logging
import importlib.util
import importlib.util
import os
import sys
import datetime
import arcpy

# Resolve project modules from the same directory as this script first.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Resolve project modules from the same directory as this script first.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from designatedlands import DesignatedLands, log_arcpy_messages, set_log_level
from create_cha import prepare_cha   # <-- import CHA script (retry + fallback, no AOI)
from intersect_area_calc import run_cha_intersection, run_cha_unprotected_summary
from date_filter import run_report
from gdb_utils import ensure_file_gdb

sliver_module_path = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "Sliver_Consolidator.py",
)
sliver_spec = importlib.util.spec_from_file_location(
    "_project_sliver_consolidator",
    sliver_module_path,
)
if sliver_spec is None or sliver_spec.loader is None:
    raise ImportError(
        f"Could not load Sliver_Consolidator.py from {sliver_module_path}"
    )

sliver_module = importlib.util.module_from_spec(sliver_spec)
sliver_spec.loader.exec_module(sliver_module)
try:
    consolidate_slivers = sliver_module.consolidate_slivers
except AttributeError as exc:
    raise ImportError(
        f"Sliver_Consolidator.py at {sliver_module_path} "
        "does not define consolidate_slivers."
    ) from exc

sliver_module_path = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "Sliver_Consolidator.py",
)
sliver_spec = importlib.util.spec_from_file_location(
    "_project_sliver_consolidator",
    sliver_module_path,
)
if sliver_spec is None or sliver_spec.loader is None:
    raise ImportError(
        f"Could not load Sliver_Consolidator.py from {sliver_module_path}"
    )

sliver_module = importlib.util.module_from_spec(sliver_spec)
sliver_spec.loader.exec_module(sliver_module)
try:
    consolidate_slivers = sliver_module.consolidate_slivers
except AttributeError as exc:
    raise ImportError(
        f"Sliver_Consolidator.py at {sliver_module_path} "
        "does not define consolidate_slivers."
    ) from exc


# Max rows written to each CHA result sheet in the xlsx report.
# If a CHA intersect FC has more rows than this, only the first N are
# written and a banner row points back to the GDB for the full table.
CHA_REPORT_ROW_LIMIT = 100_000
# TODO (not implemented): full run ~355k planarized / ~279k overlapping rows exceed this 100k cap, so the xlsx fragment sheets are a partial slice. Options to decide: analyze from the output GDB, raise the limit (fits under Excel's ~1.05M), or aggregate to one row per CHA_Source_ID.

LOG = logging.getLogger(__name__)


def build_parser():
    """Parse CLI args for --config and --verbose/--quiet only.

    All pipeline options are set in the PIPELINE OPTIONS block at the
    top of main() so they can be edited directly in VS Code.
    """
    parser = argparse.ArgumentParser(
        description="Run the full designatedlands pipeline."
    )
    parser.add_argument("--config", "-c", metavar="CONFIG_FILE", default=None)
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--quiet", "-q", action="store_true")
    return parser


DATE_FILTER_COLUMN = "date_filter_query"


def _require_date_filter_column(csv_path):
    """Abort with a clear message if the date filter is active but the
    sources CSV is missing the ``date_filter_query`` column.

    Without that column every designation layer is treated as
    "no date field available" and silently excluded, producing an empty
    output table. This usually happens when sources_designations.csv is
    replaced by a copy that dropped the column.
    """
    try:
        with open(csv_path, encoding="utf-8") as f:
            header = csv.DictReader(f).fieldnames or []
    except OSError as exc:
        print(f"\n[ERROR] Could not read sources file '{csv_path}': {exc}\n")
        sys.exit(1)

    if DATE_FILTER_COLUMN in header:
        return

    print("\n" + "=" * 70)
    print("  DATE FILTER ENABLED, BUT REQUIRED COLUMN IS MISSING")
    print("=" * 70)
    print("  The date filter is turned on (START_DATE is set), but the")
    print(f"  '{DATE_FILTER_COLUMN}' column was not found in:")
    print(f"      {csv_path}")
    print()
    print("  Without this column every designation layer is treated as")
    print("  'no date field available' and excluded, so the output")
    print("  table comes out empty.")
    print()
    print("  To fix this, either:")
    print(f"    - Restore the '{DATE_FILTER_COLUMN}' column (with each")
    print("      layer's date query) to the sources CSV, or")
    print('    - Disable the date filter by setting START_DATE = "" in')
    print("      the PIPELINE OPTIONS block of main().")
    print("=" * 70 + "\n")
    LOG.error(
        "Date filter active but '%s' column missing from %s; aborting.",
        DATE_FILTER_COLUMN, csv_path,
    )
    sys.exit(1)


def main():

    parser = build_parser()
    args = parser.parse_args()

    # =================================================================
    # PIPELINE OPTIONS  —  Edit these directly, then hit Run in VS Code
    # =================================================================

    # If changing the date filter settings, run pipeline_reset.py before running main.py to clear out stale layers from the GDB so the next run downloads fresh data matching your new settings.
    # START_DATE: "" (empty string) = no date filter (process full datasets).
    #             "YYYY-MM-DD"      = filter active; only features
    #                                 added/modified in the window are kept.
    # END_DATE:   "" with a populated START_DATE defaults to today.
    START_DATE     = "2020-01-01"   # Start of date window (YYYY-MM-DD) or "" for no filter
    END_DATE       = ""   # End of date window (YYYY-MM-DD) or "" for today
    EXCLUDE_FEDERAL = True          # Drop federal designation layers (NP, NWA, MBS) from the creation of Land Designations Stack
    FEDERAL_ERASE  = True           # Erase federal land (PMBC fed, IRs, NPs, NWAs) from CHA before intersect, Independent of EXCLUDE_FEDERAL (that one gates designation sources; this one gates CHA geometry).
    SKIP_DOWNLOAD  = False          # True = skip WFS download (use existing data in GDB)
    SKIP_PREPROCESS = False         # True = skip preprocess + BC boundary (use existing pp layers)
    SKIP_VECTOR    = False          # True = skip vector build (use designations_overlapping/planarized already in GDB)
    SKIP_CLEANUP   = True           # True = keep intermediate feature classes
    RASTER         = False          # True = create raster outputs (requires Spatial Analyst) *Currently untested
    CHA_FILTER_OUT_WRS = False       # True = full CHA filter (FINAL + BC + exclude species)
                                    # False = minimal CHA filter (FINAL + BC only)
    # =================================================================

    # Single source of truth for "is the date filter on?". Derived from
    # the presence of START_DATE — replaces the previous separate
    # RECENT_ONLY boolean.
    date_filter_active = bool(START_DATE.strip())

    # Naming suffix: when a date filter is active, output FC names are
    # appended with "_date_filter" so filtered results are immediately
    # distinguishable from full-run outputs in the GDB.
    dl_suffix = "_date_filter" if date_filter_active else ""

    # ---------------------------------
    # Get script directory
    # ---------------------------------
    script_dir = os.path.dirname(os.path.abspath(__file__))

    # Keep a relative user-supplied config path anchored to the launch folder.
    if args.config:
        args.config = os.path.abspath(args.config)

    # ---------------------------------
    # Logging setup
    # ---------------------------------
    logs_dir = os.path.join(script_dir, "logs")
    log_path = set_log_level(args.verbose, args.quiet, log_dir=logs_dir)

    LOG.info("Run log: %s", log_path)

    # Capture any WARNING/ERROR records emitted during the run so they
    # can be written into the xlsx report's Summary sheet.
    run_messages = []

    class _RunMessageCollector(logging.Handler):
        def emit(self, record):
            try:
                run_messages.append({
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                })
            except Exception:
                pass

    _msg_handler = _RunMessageCollector(level=logging.WARNING)
    logging.getLogger().addHandler(_msg_handler)

    def run_step(step_name, func):
        try:
            func()
            log_arcpy_messages(step_name)
        except Exception:
            log_arcpy_messages(f"{step_name}-failed")
            LOG.exception("Step failed: %s", step_name)
            raise

    if date_filter_active:
        date_banner = f"{START_DATE}  →  {END_DATE or 'today'}"
    else:
        date_banner = "OFF (full dataset)"

    print("\n" + "=" * 70)
    print("  DESIGNATED LANDS PIPELINE")
    print("=" * 70)
    print(f"  Date filter               : {date_banner}")
    print(f"  Exclude federal layers    : {EXCLUDE_FEDERAL}")
    print(f"  Erase federal land from CHA: {FEDERAL_ERASE}")
    print(f"  Skip download             : {SKIP_DOWNLOAD}")
    print(f"  Skip preprocess           : {SKIP_PREPROCESS}")
    print(f"  Skip vector processing    : {SKIP_VECTOR}")
    print(f"  Skip cleanup              : {SKIP_CLEANUP}")
    print(f"  Raster processing         : {RASTER}")
    print(f"  CHA filter out WRS        : {CHA_FILTER_OUT_WRS}")
    print("=" * 70 + "\n")

    # ---------------------------------
    # INIT
    # ---------------------------------

    LOG.info("=== Initialising DesignatedLands ===")

    print("[INIT] Loading configuration and source tables...")

    sources_csv = os.path.join(script_dir, "sources_designations.csv")
    if not os.path.isfile(sources_csv):
        raise FileNotFoundError(
            f"Expected sources_designations.csv beside main.py: {sources_csv}"
        )

    original_cwd = os.getcwd()
    try:
        # The source loader opens this CSV by its relative filename.
        os.chdir(script_dir)
        DL = DesignatedLands(
            config_file=args.config,
            start_date=START_DATE,
            end_date=END_DATE,
            exclude_federal=EXCLUDE_FEDERAL,
        )
    finally:
        os.chdir(original_cwd)

    log_arcpy_messages("initialise")

    print(f"[INIT] Loaded {len(DL.sources)} designation sources")

    print(f"[INIT] GDB: {DL.gdb}\n")

    # Fail fast if the date filter is on but the sources CSV lost its
    # date_filter_query column (otherwise every layer is silently
    # excluded and the outputs come back empty).
    if date_filter_active:
        _require_date_filter_column(DL.config["sources_designations"])

    # ---------------------------------
    # STEP 1
    # ---------------------------------

    print("[Step 1/7] Testing GDB connection...")
    LOG.info("=== Step 1/7: test-connection ===")

    run_step("test-connection", DL.test_connection)

    print("[Step 1/7] Connection OK.\n")

    # ---------------------------------
    # STEP 2 - DOWNLOAD
    # ---------------------------------

    if not SKIP_DOWNLOAD:

        print("[Step 2/7] Downloading designation layers...")
        LOG.info("=== Step 2/7: download ===")

        run_step("download", lambda: DL.download(overwrite=date_filter_active))

        # ---------------------------------
        # Run create_cha.py
        # ---------------------------------

        print("[Step 2/7] Preparing Critical Habitat Area dataset...")

        cha_query_override = None
        if not CHA_FILTER_OUT_WRS:
            cha_query_override = (
                "RD_Status IN (1) And ProvTerr_E LIKE '%British Columbia%'"
            )

        prepare_cha(
            source_data_dir=os.path.join(script_dir, "source_data"),
            query_override=cha_query_override,
            federal_mask_gdb=DL.gdb,
            apply_federal_erase=FEDERAL_ERASE,
        )

        print("[Step 2/7] CHA preparation complete.\n")

        print("[Step 2/7] Download complete.\n")

    else:

        print("[Step 2/7] Download SKIPPED (SKIP_DOWNLOAD=True).\n")

    # ---------------------------------
    # PRE-CHECK: verify all sources exist
    # ---------------------------------

    print("[Pre-check] Verifying source feature classes in GDB...")
    LOG.info("=== Pre-check: verify sources ===")
    verify_result = DL.verify_sources()
    log_arcpy_messages("verify-sources")
    n_present = verify_result["present"]
    n_missing = verify_result["missing_designations"]
    n_total = verify_result["total_designations"]
    if n_missing:
        print(f"[Pre-check] {n_present} sources present, "
              f"{n_missing}/{n_total} designation sources skipped "
              f"(no features in date window).\n")
    else:
        print(f"[Pre-check] All {n_present} sources present.\n")

    # ---------------------------------
    # STEP 3
    # ---------------------------------

    if not SKIP_PREPROCESS:

        print("[Step 3/7] Preprocessing sources...")

        LOG.info("=== Step 3/7: preprocess ===")

        run_step("preprocess", DL.preprocess)

        run_step("create-bc-boundary", DL.create_bc_boundary)

        print("[Step 3/7] Preprocessing complete.\n")

    else:

        print("[Step 3/7] Preprocessing SKIPPED (SKIP_PREPROCESS=True).\n")

    # ---------------------------------
    # STEP 4
    # ---------------------------------

    if not SKIP_VECTOR:

        print("[Step 4/7] Building vector outputs...")

        LOG.info("=== Step 4/7: process-vector ===")

        run_step("designations-overlapping", lambda: DL.create_designations_overlapping(suffix=dl_suffix))

        run_step("designations-planarized", lambda: DL.create_designations_planarized(suffix=dl_suffix))

        print("[Step 4/7] Vector processing complete.\n")

    else:

        print("[Step 4/7] Vector processing SKIPPED (SKIP_VECTOR=True).\n")

    print("[Step 4/7] Running Critical Habitat Area intersections...")

    # CHA dataset created by create_cha.py
    cha_fc = os.path.join(
        script_dir,
        "source_data",
        "cha_exported.gdb",
        "critical_habitat_area_post_fed_erase"
    )

    # Pipeline outputs (intermediate)
    planarized_fc = os.path.join(DL.gdb, f"designations_planarized{dl_suffix}")
    overlapping_fc = os.path.join(DL.gdb, f"designations_overlapping{dl_suffix}")

    # Final output gdb
    output_gdb = os.path.join(script_dir, "outputs", "designatedlands_output.gdb")
    ensure_file_gdb(output_gdb, recreate_invalid=True, logger=LOG)

    # Date-stamped output names
    now = datetime.datetime.now()
    date_suffix = now.strftime("%m_%d")
    planarized_cha_name = f"designations_planarized{dl_suffix}_cha_{date_suffix}"
    planarized_cha_name = f"designations_planarized{dl_suffix}_cha_{date_suffix}"

    cha_result = run_cha_intersection(
        cha_fc=cha_fc,
        planarized_fc=planarized_fc,
        overlapping_fc=overlapping_fc,
        output_gdb=output_gdb,
        planarized_out_name=planarized_cha_name,
        planarized_out_name=planarized_cha_name,
        overlapping_out_name=f"designations_overlapping{dl_suffix}_cha_{date_suffix}",
        return_rows=True,
        row_limit=CHA_REPORT_ROW_LIMIT,
    )

    cha_unprot = run_cha_unprotected_summary(
        cha_fc=cha_fc,
        designations_fc=planarized_fc,
        planarized_intersect_fc=cha_result["planarized_intersect"],
        overlapping_intersect_fc=cha_result["overlapping_intersect"],
        output_gdb=output_gdb,
        summary_out_name=f"cha_unprotected_summary{dl_suffix}_{date_suffix}",
        remainder_out_name=f"cha_prov_unprotected_geom{dl_suffix}_{date_suffix}",
    )

    # The run_cha_intersection capture ran before run_cha_unprotected_summary
    # stamped the two per-CHA columns, so the already-captured fragment rows do
    # not carry them yet. Augment the rows in place (keyed by CHA_Source_ID) so
    # the xlsx fragment sheets match the stamped GDB tables.
    for rows_key, names_key in (
        ("planarized_rows", "planarized_field_names"),
        ("overlapping_rows", "overlapping_field_names"),
    ):
        for row in cha_result.get(rows_key) or []:
            cid = row["CHA_Source_ID"]
            row["Prov_Unprotect_Cha_Area"] = cha_unprot["unprot_by_id"].get(cid)
            row["Fed_Prov_Unprotect_Cha_Pct"] = cha_unprot["pct_by_id"].get(cid)
        names = cha_result.get(names_key)
        if names is not None:
            for col in ("Prov_Unprotect_Cha_Area", "Fed_Prov_Unprotect_Cha_Pct"):
                if col not in names:
                    names.append(col)

    print("[Step 4/7] CHA intersection and area calculation complete.")

    print("[Step 4/7] Consolidating small planarized CHA slivers...")
    consolidated_output_name = f"{planarized_cha_name}_sliver_consolidated"
    sliver_working_folder = os.path.join(
        script_dir, "outputs", "sliver_consolidation_work",
    )
    run_step(
        "sliver-consolidation",
        lambda: consolidate_slivers(
            input_fc=os.path.join(output_gdb, planarized_cha_name),
            final_gdb=output_gdb,
            working_folder=sliver_working_folder,
            output_name=consolidated_output_name,
        ),
    )
    print(
        "[Step 4/7] Sliver consolidation complete: "
        f"{os.path.join(output_gdb, consolidated_output_name)}\n"
    )

    # ---------------------------------
    # REPORT - Generate xlsx pipeline report
    # ---------------------------------
    # Produces an Excel workbook in outputs/ with a date-stamped filename.
    # Sheets:
    #   - Changes: WFS features added/modified in the date window
    #              (placeholder when no date filter is set)
    #   - Excluded Layers: layers removed by date or federal filter
    #                      (placeholder when no date filter is set)
    #   - Summary: dashboard of all pipeline options + warnings/errors
    #              + dataset counts
    #   - Pipeline Options: federal exclusion list + per-layer query filters
    #   - Designation Categories: each designation mapped to a category
    #   - CHA Planarized / CHA Overlapping: non-spatial dumps of the two
    #     CHA intersect tables (capped at CHA_REPORT_ROW_LIMIT rows each)

    print("[Report] Generating pipeline report (xlsx)...")

    xlsx_path = os.path.join(
        script_dir, "outputs", "designated_lands_pipeline_report.xlsx",
    )

    # Collect query filters from sources for the report
    source_queries = []
    for src in DL.sources:
        source_queries.append({
            "designation": src.get("designation", ""),
            "name": src.get("name", ""),
            "query": src.get("query", ""),
        })
    for src in DL.sources_supporting:
        if src.get("query", "").strip():
            source_queries.append({
                "designation": src.get("designation", ""),
                "name": src.get("name", ""),
                "query": src.get("query", ""),
            })

    pipeline_options = {
        # Date-filter flag + window
        "date_filter_active": DL.date_filter_active,
        "start_date": DL.start_date,
        "end_date": DL.end_date,
        # Full snapshot of every PIPELINE OPTION flag from main.py
        "exclude_federal": EXCLUDE_FEDERAL,
        "federal_erase": FEDERAL_ERASE,
        "skip_download": SKIP_DOWNLOAD,
        "skip_cleanup": SKIP_CLEANUP,
        "raster": RASTER,
        "cha_filter_out_wrs": CHA_FILTER_OUT_WRS,
        "cha_report_row_limit": CHA_REPORT_ROW_LIMIT,
        # Per-layer query filter table (rendered on Pipeline Options sheet)
        "source_queries": source_queries,
        # Warnings/errors collected by _RunMessageCollector during this run
        "run_messages": run_messages,
        # Run timestamp
        "run_timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        # CHA intersect tables (non-spatial dumps for the xlsx report)
        "cha_planarized_rows": cha_result.get("planarized_rows"),
        "cha_planarized_field_names": cha_result.get("planarized_field_names"),
        "cha_planarized_total_rows": cha_result.get("planarized_total_rows"),
        "cha_planarized_truncated": cha_result.get("planarized_truncated"),
        "cha_overlapping_rows": cha_result.get("overlapping_rows"),
        "cha_overlapping_field_names": cha_result.get("overlapping_field_names"),
        "cha_overlapping_total_rows": cha_result.get("overlapping_total_rows"),
        "cha_overlapping_truncated": cha_result.get("overlapping_truncated"),
        # CHA unprotected summary sheet (one row per surviving CHA)
        "cha_summary_rows": cha_unprot["summary_rows"],
        "cha_summary_field_names": cha_unprot["summary_field_names"],
        "cha_summary_total_rows": cha_unprot["summary_total_rows"],
    }

    written_report = run_report(
        DL.start_date, DL.end_date,
        xlsx_path=xlsx_path, avoid_overwrite=True,
        exclude_federal=DL.exclude_federal,
        federal_excluded=DL.federal_excluded_sources,
        pipeline_options=pipeline_options,
    )

    print(f"[Report] Saved to {written_report}\n")
    # ---------------------------------
    # STEP 5
    # ---------------------------------

    if RASTER:

        print("[Step 5/7] Creating raster outputs...")

        LOG.info("=== Step 5/7: process-raster ===")

        run_step("rasterize", DL.rasterize)

        run_step("overlay-rasters", DL.overlay_rasters)

        print("[Step 5/7] Raster processing complete.\n")

    else:

        print("[Step 5/7] Raster processing SKIPPED.\n")

    # ---------------------------------
    # STEP 6
    # ---------------------------------

    print("[Step 6/7] Exporting results...")

    LOG.info("=== Step 6/7: dump ===")

    run_step("dump", lambda: DL.dump(suffix=dl_suffix, output_gdb=output_gdb))

    print("[Step 6/7] Export complete.\n")

    # ---------------------------------
    # STEP 7
    # ---------------------------------

    if not SKIP_CLEANUP:

        print("[Step 7/7] Cleaning up intermediate data...")

        LOG.info("=== Step 7/7: cleanup ===")

        run_step("cleanup", DL.cleanup)

        print("[Step 7/7] Cleanup complete.\n")

    else:

        print("[Step 7/7] Cleanup SKIPPED (SKIP_CLEANUP=True).\n")

    print("=" * 70)
    print("  PIPELINE COMPLETE")
    print("=" * 70)

    LOG.info("=== Pipeline complete ===")


if __name__ == "__main__":
    main()
