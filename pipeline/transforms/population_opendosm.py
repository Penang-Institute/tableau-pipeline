"""Population by state, age, sex, and ethnicity from OpenDOSM.

Migrated from: scripts/population/prep_pop_opendosm.R (287 lines)

Combines OpenDOSM population parquets (state + Malaysia + district) with
legacy Tableau CSVs. Produces multiple outputs for Tableau dashboards.

Sources:
  - OpenDOSM parquets: population_state, population_malaysia, population_district
  - Local CSV: data/population/ (various legacy Tableau exports)
Output:
  - Google Drive file: 1BMxNmnlH7lhNn2T2gK3QEpxySXn3uQMF (state by age/sex/ethnicity)
  - Google Sheet: 1iKZnD78AubC--HFKiBsSFSCxQB7l2M15SbNsQW22hUw (multiple tabs)
"""

import logging
from pathlib import Path

import pandas as pd

from pipeline.config.registry import get_drive_id, get_sheet_id
from pipeline.fetchers.gdrive import read_google_sheet
from pipeline.fetchers.opendosm import fetch_parquet
from pipeline.loaders.google_sheets import (
    append_rows_to_sheet,
    update_drive_file,
    write_sheet,
)
from pipeline.loaders.file_writer import write_csv
from pipeline.utils.opendosm_helpers import (
    ETHNICITY_MAP,
    clean_opendosm as _clean_opendosm,
    recode_ethnicity_for_district,
)

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "population"
DOSM_BASE = "https://storage.dosm.gov.my/population"

OUTPUT_SHEET_ID = get_sheet_id("population_opendosm", "output")
DRIVE_FILE_ID = get_drive_id("population_opendosm", "state_csv")

# OpenDOSM codes all-ethnicity as "overall". The R script mapped that to "Total";
# ETHNICITY_MAP in opendosm_helpers only maps "overall_ethnicity", so "overall"
# is cleaned to "Overall" and a filter on "Total" alone matches nothing (the
# by-sex tab got 0 rows on every run since the Python port). Accept both here.
# The root-cause fix is adding "overall" to ETHNICITY_MAP, but that relabels
# live Tableau sources, so it is deferred until the workbooks are checked.
_ALL_ETHNICITIES = ["Total", "Overall"]
DISTRICT_SEX_TAB = "pop-district-sex"


def rows_for_missing_years(new: pd.DataFrame, live_years) -> pd.DataFrame:
    """Rows of new whose Year is absent from the live tab (append-only delta)."""
    have = {int(y) for y in live_years if str(y).strip()}
    new = new.dropna(subset=["Year"])  # legacy rows with an unparseable date
    return new[~new["Year"].astype(int).isin(have)]


# Layout of population_by_state_age_ethnicity_sex.csv. The Tableau workbook
# reads that Drive file by ID and binds to these exact lowercase names, the
# ones prep_pop_opendosm.R wrote and the data spec lists. Do not route this
# output through clean_opendosm(): that helper renames to Age / Ethnic /
# Gender / Year for the district tabs, which breaks the workbook's Refresh.
STATE_CSV_COLUMNS = ["state", "sex", "age", "ethnicity", "population", "year"]
_STATE_SOURCE_COLUMNS = ("state", "date", "sex", "age", "ethnicity", "population")


def _total_label(values: pd.Series) -> pd.Series:
    """Title-case, then collapse OpenDOSM's 'overall*' and 'both' codes to 'Total'."""
    # .str keeps a missing value missing (an empty CSV cell, as R wrote it);
    # astype(str) would turn it into the literal text "nan".
    titled = values.str.title()
    return titled.mask(titled.str.startswith("Overall", na=False) | (titled == "Both"), "Total")


def to_state_csv(raw: pd.DataFrame) -> pd.DataFrame:
    """Reshape raw population_state into the state CSV layout.

    Mirrors prep_pop_opendosm.R: map the ethnicity codes, title-case sex, age
    and ethnicity, turn 'overall' / 'both' into 'Total', and replace the date
    with its year. Population stays in thousands, as OpenDOSM publishes it.
    """
    missing = [c for c in _STATE_SOURCE_COLUMNS if c not in raw.columns]
    if missing:
        raise ValueError(f"population_state is missing columns: {', '.join(missing)}")

    dates = pd.to_datetime(raw["date"], errors="coerce")
    if dates.isna().any():
        # one NaT would turn the whole column into floats ("2024.0" in the CSV)
        raise ValueError(f"population_state has {int(dates.isna().sum())} unparseable dates")

    ethnicity = raw["ethnicity"].map(ETHNICITY_MAP).fillna(raw["ethnicity"])
    return pd.DataFrame({
        "state": raw["state"],
        "sex": _total_label(raw["sex"]),
        "age": _total_label(raw["age"]),
        "ethnicity": _total_label(ethnicity),
        "population": raw["population"],
        "year": dates.dt.year,
    })[STATE_CSV_COLUMNS].reset_index(drop=True)


# Census counts for 1901 to 1957 (12 states incl. "Peninsular Malaysia", totals
# by sex only). OpenDOSM starts in 1970, so these cannot be regenerated: the R
# script read them from Popu_Table_3.xlsx (historical data compiled by HRH
# Sultan Nazrin Shah) on a G: drive the pipeline cannot reach. The rows here
# were recovered on 2026-11-22 from the extract inside the published workbook.
# They feed the dashboard's "Show historical census count" option.
CENSUS_HISTORY_FILE = Path(__file__).resolve().parent.parent / "data" / "population_state_pre_1970.csv"


def load_census_history() -> pd.DataFrame:
    """Read the pre-1970 census rows. A missing file raises: silently dropping
    this history is how the live file lost it in July 2026."""
    return pd.read_csv(CENSUS_HISTORY_FILE)


def with_census_history(state_csv: pd.DataFrame, history: pd.DataFrame) -> pd.DataFrame:
    """Append the census rows older than anything OpenDOSM covers, as R's bind_rows did."""
    if list(history.columns) != STATE_CSV_COLUMNS:
        raise ValueError(
            f"census history has columns {list(history.columns)}, expected {STATE_CSV_COLUMNS}"
        )
    older = history[history["year"] < state_csv["year"].min()]
    return pd.concat([state_csv, older], ignore_index=True)


def transform_state() -> pd.DataFrame:
    """Transform population by state from OpenDOSM, plus the pre-1970 census rows."""
    try:
        pop_state = fetch_parquet(f"{DOSM_BASE}/population_state.parquet")
    except Exception as e:
        logger.warning("Failed to fetch population_state: %s", e)
        return pd.DataFrame()

    cleaned = with_census_history(to_state_csv(pop_state), load_census_history())

    logger.info("Population state transform: %d rows", len(cleaned))
    return cleaned


def transform_malaysia() -> pd.DataFrame:
    """Transform Malaysia-level population from OpenDOSM + legacy CSV."""
    try:
        pop_msia = fetch_parquet(f"{DOSM_BASE}/population_malaysia.parquet")
    except Exception as e:
        logger.warning("Failed to fetch population_malaysia: %s", e)
        return pd.DataFrame()

    cleaned = _clean_opendosm(pop_msia)

    # Legacy data (pre-2020)
    legacy_file = DATA_DIR / "by sex, age & ethnic (Population_byAgeEthnicGender_MAS.xlsx)_by sex, age & ethnic.csv"
    if legacy_file.exists():
        try:
            legacy = pd.read_csv(legacy_file)
            if "Year" in legacy.columns:
                legacy["Year"] = pd.to_datetime(legacy["Year"], dayfirst=True, errors="coerce").dt.year
            if "Status" in legacy.columns:
                legacy = legacy[legacy["Status"].isna() | (legacy["Status"] != "forecast")]
                legacy["Status"] = legacy["Status"].replace("confirmed", None)
            if "Population" in legacy.columns:
                legacy = legacy.rename(columns={"Population": "Population ('000)"})
                legacy["Population ('000)"] = legacy["Population ('000)"] / 1000
            if "Age" in legacy.columns:
                legacy["Age"] = legacy["Age"].str.replace(r"\s+", "", regex=True)
            legacy = legacy[legacy["Year"] < 2020]
            cleaned = pd.concat([cleaned, legacy], ignore_index=True)
        except Exception as e:
            logger.warning("Failed to read Malaysia legacy CSV: %s", e)

    logger.info("Population Malaysia transform: %d rows", len(cleaned))
    return cleaned


def transform_district() -> dict[str, pd.DataFrame]:
    """Transform district-level population for Penang (ethnicity + sex).

    Returns dict with keys 'district_ethnicity' and 'district_sex'.
    """
    try:
        pop_district = fetch_parquet(f"{DOSM_BASE}/population_district.parquet")
        pop_state = fetch_parquet(f"{DOSM_BASE}/population_state.parquet")
    except Exception as e:
        logger.warning("Failed to fetch population district/state: %s", e)
        return {"district_ethnicity": pd.DataFrame(), "district_sex": pd.DataFrame()}

    district_cleaned = _clean_opendosm(pop_district)
    state_cleaned = _clean_opendosm(pop_state)

    # --- District by Ethnicity ---
    district_ethnic = district_cleaned[
        (district_cleaned["Age"].isin(["overall", "Total", "overall_age"])) &
        (district_cleaned["Gender"].isin(["Overall", "Total"])) &
        (district_cleaned["Ethnic"] != "Total") &
        (district_cleaned.get("state", "") == "Pulau Pinang")
    ].copy()

    if "district" in district_ethnic.columns:
        district_ethnic = district_ethnic.rename(columns={"district": "District"})
    district_ethnic = district_ethnic.drop(
        columns=[c for c in ["state", "Age", "Gender"] if c in district_ethnic.columns],
        errors="ignore",
    )
    district_ethnic["Ethnic"] = district_ethnic["Ethnic"].apply(recode_ethnicity_for_district)

    # Legacy Tableau district ethnicity
    legacy_ethnic_file = DATA_DIR / "byDistrict&Ethnic (3 - Annual_population_byDistrictEthnic_PEN.xlsx)_byDistrict&Ethnic.csv"
    if legacy_ethnic_file.exists():
        try:
            legacy = pd.read_csv(legacy_ethnic_file)
            if "Population" in legacy.columns:
                legacy = legacy.drop(columns=["Population"])
            if "Year" in legacy.columns:
                legacy["Year"] = pd.to_datetime(legacy["Year"], dayfirst=True, errors="coerce").dt.year
                legacy = legacy[legacy["Year"] != 2020]
            district_ethnic = pd.concat([district_ethnic, legacy], ignore_index=True)
        except Exception as e:
            logger.warning("Failed to read legacy district ethnicity: %s", e)

    # --- District by Sex ---
    district_sex = district_cleaned[
        (district_cleaned["Age"].isin(["overall", "Total", "overall_age"])) &
        (district_cleaned["Ethnic"].isin(_ALL_ETHNICITIES)) &
        (district_cleaned.get("state", "") == "Pulau Pinang")
    ].copy()
    # The live tab's 2023-24 rows carry a per-district both-sexes row labelled
    # "Overall". R did not build those from OpenDOSM (they most likely came from
    # the legacy CSV), so keeping them for new years is an assumption.
    district_sex["Gender"] = district_sex["Gender"].replace("Total", "Overall")

    if "district" in district_sex.columns:
        district_sex = district_sex.rename(columns={"district": "District"})
    district_sex = district_sex.drop(
        columns=[c for c in ["state", "Age", "Ethnic"] if c in district_sex.columns],
        errors="ignore",
    )

    # Also include state-level sex data
    state_sex = state_cleaned[
        (state_cleaned["Age"].isin(["overall", "Total", "overall_age"])) &
        (state_cleaned["Gender"] != "Total") &
        (state_cleaned["Ethnic"].isin(_ALL_ETHNICITIES)) &
        (state_cleaned.get("state", "") == "Pulau Pinang")
    ].copy()
    if "state" in state_sex.columns:
        state_sex = state_sex.rename(columns={"state": "District"})
    state_sex = state_sex.drop(
        columns=[c for c in ["Age", "Ethnic"] if c in state_sex.columns],
        errors="ignore",
    )
    district_sex = pd.concat([district_sex, state_sex], ignore_index=True)

    # Legacy Tableau district sex
    legacy_sex_file = DATA_DIR / "byDistrict&Gender (2 - Annual_population_byDistrictSex_PEN.xlsx)_byDistrict&Gender.csv"
    if legacy_sex_file.exists():
        try:
            legacy = pd.read_csv(legacy_sex_file)
            for drop_col in ["Population", "Number of Records"]:
                if drop_col in legacy.columns:
                    legacy = legacy.drop(columns=[drop_col])
            if "Year" in legacy.columns:
                legacy["Year"] = pd.to_datetime(legacy["Year"], dayfirst=True, errors="coerce").dt.year
                legacy = legacy[legacy["Year"] != 2020]
            district_sex = pd.concat([district_sex, legacy], ignore_index=True)
        except Exception as e:
            logger.warning("Failed to read legacy district sex: %s", e)

    logger.info(
        "District transforms: ethnicity=%d rows, sex=%d rows",
        len(district_ethnic), len(district_sex),
    )
    return {
        "district_ethnicity": district_ethnic,
        "district_sex": district_sex,
    }


def transform() -> dict[str, pd.DataFrame]:
    """Run all population OpenDOSM transforms."""
    districts = transform_district()
    return {
        "state": transform_state(),
        "malaysia": transform_malaysia(),
        **districts,
    }


def load(dfs: dict[str, pd.DataFrame]) -> None:
    """Write population data to Google Sheets."""
    if "state" in dfs and not dfs["state"].empty:
        # Update the existing Drive file in place, by ID — matches R's
        # drive_update(as_id(...)). The prior code uploaded to a folder ("")
        # which 404'd; DRIVE_FILE_ID is the real target the R script used.
        tmp_path = write_csv(dfs["state"], "population_by_state_age_ethnicity_sex.csv", date_tag=True)
        try:
            update_drive_file(DRIVE_FILE_ID, tmp_path)
        except Exception as e:
            logger.warning("Failed to update state CSV on Drive: %s", e)

    sheet_map = {
        "malaysia": "pop-msia-age_sex_ethnicity",
        "district_ethnicity": "pop-district-ethnicity",
    }
    for key, sheet_name in sheet_map.items():
        if key in dfs and not dfs[key].empty:
            write_sheet(dfs[key], OUTPUT_SHEET_ID, sheet_name)

    # The live by-sex tab is the R script's last output (2024). Its 2010-19
    # district rows came from the legacy CSV read above, which is not in the
    # repo, so a full replace would delete them for good. Only add years the
    # tab lacks; a failed read raises rather than overwriting.
    if "district_sex" in dfs and not dfs["district_sex"].empty:
        live = read_google_sheet(OUTPUT_SHEET_ID, DISTRICT_SEX_TAB)
        add = rows_for_missing_years(dfs["district_sex"], live.get("Year", []))
        if add.empty:
            logger.info("'%s' already current (%d rows)", DISTRICT_SEX_TAB, len(live))
        else:
            append_rows_to_sheet(add, OUTPUT_SHEET_ID, DISTRICT_SEX_TAB)


def main() -> dict[str, pd.DataFrame]:
    """Run full population OpenDOSM pipeline."""
    dfs = transform()
    load(dfs)
    return dfs


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
