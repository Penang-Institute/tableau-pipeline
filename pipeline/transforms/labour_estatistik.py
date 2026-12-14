"""Labour Force "by age and gender" tab fed by the eStatistik tables.

Source (data specification 4, section 3; confirmed by Hajar on 14 December
2026): the yearly Labour Force Survey tables from eStatistik, which someone
downloads into "Labour Force Survey/Labour Force Survey YYYY" on the shared
drive. Sheets B2.3M and B2.3F hold the labour force by state and age group,
B4.3M and B4.3F the employed. Unemployed = labour force - employed.

Workbooks are recognised by sheet name ("B2.3M 2023"), never by file name. A
sheet's own title must agree, because the table numbering has changed between
editions.

Each edition supplies its own year only. Its revised sheets for earlier years
("2020r", "2021r") are ignored: in the 2022 edition they are empty, all zero or
half filled, and taking one measure from them would mix two vintages.

Usage:
    python -m pipeline.transforms.labour_estatistik --csv-dir OUT   # no Sheets
    python -m pipeline.transforms.labour_estatistik                 # upsert
"""

from __future__ import annotations

import argparse
import logging
import re
from pathlib import Path

import pandas as pd

from pipeline.config.registry import get_drive_id, get_sheet_id
from pipeline.fetchers.gdrive import download_excel_from_drive, list_drive_folder, read_google_sheet
from pipeline.inbox import EXCEL_LOCK_PREFIX, EXCEL_SUFFIXES, InboxError, SheetSpec, header_problems, problems
from pipeline.loaders.google_sheets import upsert_rows_to_sheet
from pipeline.transforms.labour_timeseries import ROUNDING_TOLERANCE, UNEMPLOYED_DECIMALS, _number, _squash

logger = logging.getLogger(__name__)

AGE_TAB = "data"
FOLDER_MIME = "application/vnd.google-apps.folder"
# ponytail: history is static and the upsert keeps it, so only the newest
# editions are read each week. Raise this once to backfill older years (the
# editions before 2022 are .xls and their sheets carry no year in the name).
EDITIONS_TO_READ = 2

TABLES = {"B2": "Labour force", "B4": "Employed"}
GENDERS = {"M": "Male", "F": "Female"}
UNEMPLOYED = "Unemployed"
AGE_GROUPS = ("Total", "15–19", "20–24", "25–29", "30–34", "35–39", "40–44", "45–49", "50–54", "55–59", "60–64")
MALAYSIA = "Malaysia"
# The specification lists "Penang" for this tab; eStatistik writes "Pulau Pinang".
STATE_RENAMES = {"Pulau Pinang": "Penang"}
STATES = frozenset({
    "Johor", "Kedah", "Kelantan", "Melaka", "Negeri Sembilan", "Pahang", "Perak", "Perlis", "Penang",
    "Sabah", "Sarawak", "Selangor", "Terengganu", "W.P. Kuala Lumpur", "W.P. Labuan", "W.P. Putrajaya",
    MALAYSIA,
})

KEYS = ("Gender", "State", "Year", "Age group")
LONG_COLUMNS = ("measure", *KEYS, "value")
AGE_SPEC = SheetSpec(
    columns=("Category", "Gender", "State", "Year", "Value", "Age group"),
    key_cols=("Category", *KEYS),
    categories={
        "Category": frozenset({*TABLES.values(), UNEMPLOYED}),
        "Gender": frozenset(GENDERS.values()),
        "State": STATES,
        "Age group": frozenset(AGE_GROUPS),
    },
    numeric=("Value",),
    year_col="Year",
)

SHEET_PATTERN = re.compile(r"^(B2|B4)\.3\s*([MF])\s*(\d{4})\s*r?\s*$", re.IGNORECASE)
EDITION_PATTERN = re.compile(r"((?:19|20)\d{2})\s*$")
AGE_PATTERN = re.compile(r"^(\d{2})\s*[–-]\s*(\d{2})$")
TITLE_PATTERN = re.compile(r"Table\s*B\d+\.\d+\s*:\s*(Labour force|Employed persons)\s+by\b.*age group", re.IGNORECASE)
TITLE_MEASURES = {"labour force": "Labour force", "employed persons": "Employed"}
SEX_HEADERS = {"lelaki/male": "Male", "perempuan/female": "Female"}
OUTPUT_FILE = "labour_age_by_sex.csv"
REGISTRY = "labour"
THOUSANDS_ROW = _squash("Jumlah ('000)")
PERCENT_ROW = _squash("Jumlah (%)")


def sheet_key(sheet_name: str) -> tuple[str, str, int] | None:
    """(measure, gender, year) for one of the four age-by-sex sheets, else None."""
    match = SHEET_PATTERN.match(sheet_name.strip())
    if not match:
        return None
    return TABLES[match.group(1).upper()], GENDERS[match.group(2).upper()], int(match.group(3))


def _check_title(header: pd.DataFrame, measure: str, gender: str, year: int) -> None:
    """The sheet's own title and sex heading must agree with its name."""
    cells = [" ".join(str(cell).split()) for cell in header.to_numpy().ravel() if not pd.isna(cell)]
    titles = [(match, cell) for cell in cells if (match := TITLE_PATTERN.search(cell))]
    if not any(TITLE_MEASURES[match.group(1).lower()] == measure and str(year) in cell for match, cell in titles):
        raise ValueError(f"sheet title does not say '{measure} by ... age group ... {year}'")
    sexes = {SEX_HEADERS[_squash(cell)] for cell in cells if _squash(cell) in SEX_HEADERS}
    if sexes != {gender}:
        raise ValueError(f"sheet heading says {sorted(sexes) or 'no sex'}, the sheet name says {gender}")


def _age_columns(header: pd.DataFrame, figures: pd.Series) -> dict[int, str]:
    """{column position: age group}; every column holding figures must be named once."""
    found = {}
    for position in range(1, header.shape[1]):
        cells = [" ".join(str(cell).split()) for cell in header.iloc[:, position].dropna()]
        ages = [f"{match.group(1)}–{match.group(2)}" for cell in cells if (match := AGE_PATTERN.match(cell))]
        if ages:
            found[position] = ages[0]
        elif any(_squash(cell) == "total" for cell in cells):
            found[position] = "Total"
        elif not pd.isna(figures.iloc[position]):
            raise ValueError(f"column {position + 1} holds figures but has no age group header")
    names = list(found.values())
    if set(names) - set(AGE_GROUPS) or "Total" not in names or len(names) < 2 or len(set(names)) != len(names):
        raise ValueError(f"age group header not understood: {names}")
    return found


def _state(label: object, first: bool) -> str:
    if first:
        return MALAYSIA
    name = " ".join(str(label).split())
    state = STATE_RENAMES.get(name, name)
    if state not in STATES:
        raise ValueError(f"'{name}' is not a state in the specification")
    return state


def parse_sheet(sheet_name: str, raw: pd.DataFrame) -> pd.DataFrame:
    """Long rows for one sheet's thousands block; empty if the sheet holds no figures."""
    key = sheet_key(sheet_name)
    if key is None:
        raise ValueError(f"'{sheet_name}' is not an age-by-sex sheet")
    measure, gender, year = key
    labels = raw.iloc[:, 0].map(_squash).tolist()
    starts = [row for row, label in enumerate(labels) if label.startswith(THOUSANDS_ROW)]
    if not starts:
        raise ValueError("no \"Jumlah ('000)\" row found")
    start = starts[0]
    end = next((row for row in range(start + 1, len(labels)) if labels[row].startswith(PERCENT_ROW)), len(labels))
    _check_title(raw.iloc[:start], measure, gender, year)
    columns = _age_columns(raw.iloc[:start], raw.iloc[start])
    records = [
        {"measure": measure, "Gender": gender, "State": _state(raw.iloc[row, 0], row == start), "Year": year,
         "Age group": age, "value": _number(raw.iloc[row, position])}
        for row in range(start, end)
        if labels[row] not in ("", "nan")
        for position, age in columns.items()
    ]
    rows = pd.DataFrame(records, columns=list(LONG_COLUMNS))
    repeated = sorted(set(rows.loc[rows.duplicated(["State", "Age group"]), "State"]))
    if repeated:
        # A percent block with no "Jumlah (%)" heading would be read as thousands.
        raise ValueError(f"state(s) listed twice in the thousands block: {', '.join(repeated)}")
    # A revised-year sheet with broken formulas reads as blanks or zeros.
    return rows if (rows["value"] > 0).any() else rows.iloc[0:0]


def _read_workbook(file_id: str) -> dict[str, pd.DataFrame]:
    """{sheet name: raw sheet} for the age-by-sex sheets of one Drive workbook."""
    workbook = download_excel_from_drive(file_id)
    return {
        name: pd.read_excel(workbook, sheet_name=name, header=None)
        for name in workbook.sheet_names
        if sheet_key(name)
    }


def _edition_folders(root_folder_id: str, editions: int) -> list[tuple[int, str]]:
    """(edition year, folder id) for the newest edition folders."""
    dated = sorted(
        (int(match.group(1)), entry["id"])
        for entry in list_drive_folder(root_folder_id)
        if entry.get("mimeType") == FOLDER_MIME and (match := EDITION_PATTERN.search(entry["name"]))
    )
    years = [year for year, _ in dated]
    twice = sorted({year for year in years if years.count(year) > 1})
    if twice:
        raise InboxError(f"more than one Labour Force Survey folder for {twice}; keep one per year")
    return dated[-editions:]


def _read_edition(edition: int, folder_id: str) -> list[pd.DataFrame]:
    """Long rows from the edition's own-year sheets."""
    frames = []
    for entry in list_drive_folder(folder_id):
        name = entry["name"]
        if name.startswith(EXCEL_LOCK_PREFIX) or not name.lower().endswith(EXCEL_SUFFIXES):
            continue
        try:
            sheets = _read_workbook(entry["id"])
            own = {sheet: raw for sheet, raw in sheets.items() if sheet_key(sheet)[2] == edition}
            parsed = {sheet: parse_sheet(sheet, raw) for sheet, raw in own.items()}
        except Exception as error:
            raise InboxError(f"cannot use '{name}' (edition {edition}): {error}") from error
        ignored = sorted(set(sheets) - set(own))
        if ignored:
            logger.info("%s: other-year sheets ignored: %s", name, ", ".join(ignored))
        empty = [sheet for sheet, rows in parsed.items() if rows.empty]
        if empty:
            logger.warning("%s: sheet(s) with no figures skipped: %s", name, ", ".join(empty))
        frames.extend(rows for rows in parsed.values() if not rows.empty)
    return frames


def read_editions(root_folder_id: str, editions: int = EDITIONS_TO_READ) -> pd.DataFrame:
    """Long rows from the newest edition folders, each supplying its own year."""
    frames = [
        rows
        for edition, folder_id in _edition_folders(root_folder_id, editions)
        for rows in _read_edition(edition, folder_id)
    ]
    if not frames:
        raise InboxError(f"no age-by-sex sheets found under Drive folder {root_folder_id}")
    merged = pd.concat(frames, ignore_index=True)
    if merged.duplicated(["measure", *KEYS]).any():
        raise InboxError("the same age-by-sex sheet appears in two workbooks of one edition")
    return merged


def combine(long: pd.DataFrame) -> pd.DataFrame:
    """Tab layout: one row per category, gender, state, year and age group."""
    keys = list(KEYS)
    labour_force, employed = TABLES["B2"], TABLES["B4"]
    sides = {
        measure: long.loc[long["measure"] == measure, keys + ["value"]].rename(columns={"value": measure})
        for measure in (labour_force, employed)
    }
    # Inner join: a key with one measure alone would blank the other's live figure.
    both = sides[labour_force].merge(sides[employed], on=keys, how="outer", validate="one_to_one", indicator=True)
    alone = both[both["_merge"] != "both"]
    if len(alone):
        logger.warning(
            "%d key(s) with one measure only, left out: %s", len(alone),
            "; ".join(sorted({f"{r.Year} {r.Gender}" for r in alone.itertuples()})),
        )
    wide = both[both["_merge"] == "both"].drop(columns="_merge")
    impossible = wide[employed] - wide[labour_force] > ROUNDING_TOLERANCE
    if impossible.any():
        logger.warning(
            "employed exceeds labour force in %d row(s), left out: %s",
            int(impossible.sum()),
            "; ".join(sorted({f"{r.State} {r.Year} {r.Gender}" for r in wide[impossible].itertuples()})),
        )
    wide = wide[~impossible]
    wide = wide.assign(**{UNEMPLOYED: (wide[labour_force] - wide[employed]).round(UNEMPLOYED_DECIMALS)})
    return (
        wide.melt(id_vars=keys, value_vars=[labour_force, employed, UNEMPLOYED],
                  var_name="Category", value_name="Value")
        .sort_values(["Category", *keys], kind="stable")
        .reset_index(drop=True)[list(AGE_SPEC.columns)]
    )


def transform() -> pd.DataFrame:
    """The tab, checked against its spec. Raises before anything is written."""
    df = combine(read_editions(get_drive_id(REGISTRY, "lfs_tables")))
    found = problems(df, AGE_SPEC)
    if found or df.empty:
        raise InboxError("refusing to write the age-by-sex tab: " + ("; ".join(found) or "no rows"))
    logger.info("age by sex: %d rows, %s to %s", len(df), df["Year"].min(), df["Year"].max())
    return df


def load(df: pd.DataFrame) -> None:
    """Upsert; years the editions read do not cover are kept as they are."""
    sheet_id = get_sheet_id(REGISTRY, "age")
    found = header_problems(read_google_sheet(sheet_id, AGE_TAB), AGE_SPEC)
    if found:
        raise InboxError("refusing to write the age-by-sex tab: " + "; ".join(found))
    upsert_rows_to_sheet(df, sheet_id, AGE_TAB, key_cols=list(AGE_SPEC.key_cols))


def main(csv_dir: Path | None = None) -> pd.DataFrame:
    df = transform()
    if csv_dir is None:
        load(df)
        return df
    csv_dir.mkdir(parents=True, exist_ok=True)
    df.to_csv(csv_dir / OUTPUT_FILE, index=False)
    logger.info("Wrote %s", csv_dir / OUTPUT_FILE)
    return df


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--csv-dir", type=Path, help="write a CSV here instead of Google Sheets")
    main(parser.parse_args().csv_dir)
