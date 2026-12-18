"""Labour Force "by sex" tabs fed by the eStatistik tables.

Source (data specification 4, section 6; confirmed by Hajar on 15 and 17
December 2026): the yearly Labour Force Survey tables from eStatistik, which
someone downloads into "Labour Force Survey/Labour Force Survey YYYY" on the
shared drive. Two tabs are built, each from a labour force table and an
employed table, one sheet per sex. Unemployed = labour force - employed.

    age and gender               B2.3M/F and B4.3M/F
    highest certificate and sex  B2.9M/F and B4.18M/F

Marital status and sex is not built: DOSM stopped publishing that breakdown.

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
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pandas as pd

from pipeline.config.registry import get_drive_id, get_sheet_id
from pipeline.fetchers.gdrive import download_excel_from_drive, list_drive_folder, read_google_sheet
from pipeline.inbox import EXCEL_LOCK_PREFIX, EXCEL_SUFFIXES, InboxError, SheetSpec, header_problems, problems
from pipeline.loaders.google_sheets import upsert_rows_to_sheet
from pipeline.transforms.labour_timeseries import (
    ROUNDING_TOLERANCE, UNEMPLOYED_DECIMALS, _number, _squash, to_persons,
)

logger = logging.getLogger(__name__)

DATA_TAB = "data"
FOLDER_MIME = "application/vnd.google-apps.folder"
# ponytail: history is static and the upsert keeps it, so only the newest
# editions are read each week. Raise this once to backfill older years (the
# editions before 2022 are .xls and their sheets carry no year in the name).
EDITIONS_TO_READ = 2
# Hajar, 17 December 2026: leave 2022 as it is live. DOSM revised 2022 after
# the 2022 edition and published no revised breakdown, so the edition's
# figures do not add up to the Principal statistics tab. She answered for the
# age tab; the certificate tab comes from the same edition, so it is treated
# the same way until she says otherwise.
YEARS_LEFT_AS_LIVE = frozenset({2022})

LABOUR_FORCE, EMPLOYED, UNEMPLOYED = "Labour force", "Employed", "Unemployed"
GENDERS = {"M": "Male", "F": "Female"}
TOTAL = "Total"
HALF_STEP = 0.05   # thousand persons; every published figure is rounded to 0.1
MALAYSIA = "Malaysia"
# eStatistik writes "Pulau Pinang". The live age tab says "Penang" and the live
# certificate tab "Pulau Pinang"; each tab is written as it is live, because
# the upsert matches keys as text.
PENANG, PULAU_PINANG = "Penang", "Pulau Pinang"
STATES = frozenset({
    "Johor", "Kedah", "Kelantan", "Melaka", "Negeri Sembilan", "Pahang", "Perak", "Perlis", PULAU_PINANG,
    "Sabah", "Sarawak", "Selangor", "Terengganu", "W.P. Kuala Lumpur", "W.P. Labuan", "W.P. Putrajaya",
    MALAYSIA,
})


@dataclass(frozen=True)
class Tab:
    """One Google Sheet tab and the pair of eStatistik tables that feed it."""

    label: str
    tables: Mapping[str, str]      # table number -> measure
    stratum: str                   # the tab's breakdown column, as eStatistik's titles word it
    values: tuple[str, ...]        # the breakdown values the specification lists
    columns: tuple[str, ...]
    registry_key: str
    output_file: str
    penang: str                    # how the live tab names the state

    @property
    def states(self) -> frozenset[str]:
        return frozenset(self.penang if state == PULAU_PINANG else state for state in STATES)

    @property
    def keys(self) -> tuple[str, ...]:
        return ("Gender", "State", "Year", self.stratum)

    @property
    def sheet_pattern(self) -> re.Pattern[str]:
        numbers = "|".join(re.escape(number) for number in self.tables)
        return re.compile(rf"^({numbers})\s*([MF])\s*(\d{{4}})\s*r?\s*$", re.IGNORECASE)

    @property
    def title_pattern(self) -> re.Pattern[str]:
        return re.compile(
            rf"Table\s*B\d+\.\d+\s*:\s*(Labour force|Employed persons)\s+by\s+state,?\s+"
            rf"{re.escape(self.stratum)}\s+and\s+sex\b",
            re.IGNORECASE,
        )

    @property
    def spec(self) -> SheetSpec:
        return SheetSpec(
            columns=self.columns,
            key_cols=("Category", *self.keys),
            categories={
                "Category": frozenset({*self.tables.values(), UNEMPLOYED}),
                "Gender": frozenset(GENDERS.values()),
                "State": self.states,
                self.stratum: frozenset(self.values),
            },
            numeric=("Value",),
            year_col="Year",
        )


AGE = Tab(
    label="age by sex",
    tables={"B2.3": LABOUR_FORCE, "B4.3": EMPLOYED},
    stratum="Age group",
    values=(TOTAL, "15–19", "20–24", "25–29", "30–34", "35–39", "40–44", "45–49", "50–54", "55–59", "60–64"),
    columns=("Category", "Gender", "State", "Year", "Value", "Age group"),
    registry_key="age",
    output_file="labour_age_by_sex.csv",
    penang=PENANG,
)
# The specification lists no "Total" for this tab, so the tables' Total column is read but not written.
CERTIFICATE = Tab(
    label="highest certificate by sex",
    tables={"B2.9": LABOUR_FORCE, "B4.18": EMPLOYED},
    stratum="Highest certificate obtained",
    values=(
        "UPSR/UPSRA or equivalent", "PT3/PMR/SRP/LCE/SRA or equivalent", "SPM or equivalent", "STPM or equivalent",
        "Certificate", "Diploma", "Degree", "No certificate", "Not applicable",
    ),
    columns=("Category", "Highest certificate obtained", "Gender", "State", "Year", "Value"),
    registry_key="highest_cert",
    output_file="labour_certificate_by_sex.csv",
    penang=PULAU_PINANG,
)
TABS = (AGE, CERTIFICATE)

EDITION_PATTERN = re.compile(r"((?:19|20)\d{2})\s*$")
TITLE_MEASURES = {"labour force": LABOUR_FORCE, "employed persons": EMPLOYED}
SEX_HEADERS = {"lelaki/male": "Male", "perempuan/female": "Female"}
REGISTRY = "labour"
THOUSANDS_ROW = _squash("Jumlah ('000)")
PERCENT_ROW = _squash("Jumlah (%)")


def sheet_key(sheet_name: str, tab: Tab) -> tuple[str, str, int] | None:
    """(measure, gender, year) if the sheet is one of the tab's four, else None."""
    match = tab.sheet_pattern.match(sheet_name.strip())
    if not match:
        return None
    return tab.tables[match.group(1).upper()], GENDERS[match.group(2).upper()], int(match.group(3))


def _check_title(header: pd.DataFrame, tab: Tab, measure: str, gender: str, year: int) -> None:
    """The sheet's own title and sex heading must agree with its name."""
    cells = [" ".join(str(cell).split()) for cell in header.to_numpy().ravel() if not pd.isna(cell)]
    said = [
        TITLE_MEASURES[match.group(1).lower()]
        for cell in cells
        if (match := tab.title_pattern.search(cell)) and re.search(rf"\b{year}\b", cell[match.end():])
    ]
    if measure not in said:
        raise ValueError(f"sheet title does not say '{measure} by state, {tab.stratum.lower()} and sex ... {year}'")
    sexes = {SEX_HEADERS[_squash(cell)] for cell in cells if _squash(cell) in SEX_HEADERS}
    if sexes != {gender}:
        raise ValueError(f"sheet heading says {sorted(sexes) or 'no sex'}, the sheet name says {gender}")


def _stratum_columns(header: pd.DataFrame, block: pd.DataFrame, tab: Tab) -> dict[int, str]:
    """{column position: breakdown value}: every figure column named once, none missing.

    Headers are bilingual ("Tiada sijil No certificate"), so a column is named by
    the longest specification value its header ends with.
    """
    names = sorted({TOTAL, *tab.values}, key=len, reverse=True)
    found: dict[int, str] = {}
    for position in range(1, header.shape[1]):
        text = _squash(" ".join(str(cell) for cell in header.iloc[:, position].dropna())).replace("-", "–")
        name = next((name for name in names if text.endswith(_squash(name))), None)
        if name:
            found[position] = name
        elif block.iloc[:, position].notna().any():
            raise ValueError(f"column {position + 1} holds figures but has no {tab.stratum.lower()} header")
    seen = list(found.values())
    # A missing column would leave its live rows stale without a word.
    missing = [name for name in (TOTAL, *tab.values) if name not in seen]
    if missing or len(set(seen)) != len(seen):
        raise ValueError(f"{tab.stratum.lower()} header not understood: {seen}; missing: {missing}")
    return found


def _check_sums(rows: pd.DataFrame, tab: Tab) -> None:
    """Each state's breakdown must add up to its Total: the proof the columns were read right."""
    is_total = rows[tab.stratum] == TOTAL
    totals = rows[is_total].set_index("State")["value"]
    parts = rows[~is_total].groupby("State")["value"]
    allowed = HALF_STEP * (parts.size() + 1) + 1e-9      # every part and the total are rounded
    off = (parts.sum() - totals).abs() > allowed
    if off.any():
        raise ValueError(f"{tab.stratum.lower()} figures do not add up to the total for: {', '.join(off[off].index)}")


def _state(label: object, first: bool) -> str:
    if first:
        return MALAYSIA
    state = " ".join(str(label).split())
    if state not in STATES:
        raise ValueError(f"'{state}' is not a state in the specification")
    return state


def parse_sheet(sheet_name: str, raw: pd.DataFrame, tab: Tab) -> pd.DataFrame:
    """Long rows for one sheet's thousands block; empty if the sheet holds no figures."""
    key = sheet_key(sheet_name, tab)
    if key is None:
        raise ValueError(f"'{sheet_name}' is not a sheet of the {tab.label} tab")
    measure, gender, year = key
    labels = raw.iloc[:, 0].map(_squash).tolist()
    starts = [row for row, label in enumerate(labels) if label.startswith(THOUSANDS_ROW)]
    if not starts:
        raise ValueError("no \"Jumlah ('000)\" row found")
    start = starts[0]
    end = next((row for row in range(start + 1, len(labels)) if labels[row].startswith(PERCENT_ROW)), len(labels))
    _check_title(raw.iloc[:start], tab, measure, gender, year)
    columns = _stratum_columns(raw.iloc[:start], raw.iloc[start:end], tab)
    records = [
        {"measure": measure, "Gender": gender, "State": _state(raw.iloc[row, 0], row == start), "Year": year,
         tab.stratum: name, "value": _number(raw.iloc[row, position])}
        for row in range(start, end)
        if labels[row] not in ("", "nan")
        for position, name in columns.items()
    ]
    rows = pd.DataFrame(records, columns=["measure", *tab.keys, "value"])
    repeated = sorted(set(rows.loc[rows.duplicated(["State", tab.stratum]), "State"]))
    if repeated:
        # A percent block with no "Jumlah (%)" heading would be read as thousands.
        raise ValueError(f"state(s) listed twice in the thousands block: {', '.join(repeated)}")
    _check_sums(rows, tab)
    # A revised-year sheet with broken formulas reads as blanks or zeros.
    return rows if (rows["value"] > 0).any() else rows.iloc[0:0]


@lru_cache(maxsize=None)
def _read_workbook(file_id: str) -> dict[str, pd.DataFrame]:
    """{sheet name: raw sheet} for every tab's sheets in one Drive workbook.

    Cached so that each tab does not download the edition's workbooks again.
    """
    workbook = download_excel_from_drive(file_id)
    return {
        name: pd.read_excel(workbook, sheet_name=name, header=None)
        for name in workbook.sheet_names
        if any(sheet_key(name, tab) for tab in TABS)
    }


def _is_workbook(name: str) -> bool:
    return name.lower().endswith(EXCEL_SUFFIXES) and not name.startswith(EXCEL_LOCK_PREFIX)


def _with_workbooks(dated: list[tuple[int, str]], editions: int) -> list[tuple[int, str]]:
    """The newest `editions` folders that hold a workbook, oldest first.

    A year folder may be created before its files arrive; it must not push an
    edition that has data out of the run.
    """
    found: list[tuple[int, str]] = []
    waiting: list[int] = []
    for year, folder_id in reversed(dated):
        if len(found) == editions:
            break
        if any(_is_workbook(entry["name"]) for entry in list_drive_folder(folder_id)):
            found = [(year, folder_id), *found]
        else:
            waiting = [year, *waiting]
    if waiting:
        logger.info("Labour Force Survey folder(s) %s hold no workbook yet, skipped", waiting)
    return found


def _edition_folders(root_folder_id: str, editions: int) -> list[tuple[int, str]]:
    """(edition year, folder id) for the newest edition folders that hold a workbook."""
    dated = sorted(
        (int(match.group(1)), entry["id"])
        for entry in list_drive_folder(root_folder_id)
        if entry.get("mimeType") == FOLDER_MIME and (match := EDITION_PATTERN.search(entry["name"]))
    )
    years = [year for year, _ in dated]
    twice = sorted({year for year in years if years.count(year) > 1})
    if twice:
        raise InboxError(f"more than one Labour Force Survey folder for {twice}; keep one per year")
    return _with_workbooks(dated, editions)


def _read_edition(edition: int, folder_id: str, tab: Tab) -> list[pd.DataFrame]:
    """Long rows from the tab's own-year sheets in one edition."""
    frames: list[pd.DataFrame] = []
    for entry in list_drive_folder(folder_id):
        name = entry["name"]
        if not _is_workbook(name):
            continue
        try:
            sheets = {sheet: raw for sheet, raw in _read_workbook(entry["id"]).items() if sheet_key(sheet, tab)}
            own = {sheet: raw for sheet, raw in sheets.items() if sheet_key(sheet, tab)[2] == edition}
            parsed = {sheet: parse_sheet(sheet, raw, tab) for sheet, raw in own.items()}
        except Exception as error:
            raise InboxError(f"cannot use '{name}' (edition {edition}): {error}") from error
        ignored = sorted(set(sheets) - set(own))
        if ignored:
            logger.info("%s: other-year sheets ignored: %s", name, ", ".join(ignored))
        empty = [sheet for sheet, rows in parsed.items() if rows.empty]
        if empty:
            logger.warning("%s: sheet(s) with no figures skipped: %s", name, ", ".join(empty))
        frames.extend(rows for rows in parsed.values() if not rows.empty)
    if not frames:
        logger.warning("Labour Force Survey %s: no %s sheets in its workbooks", edition, tab.label)
    return frames


def read_editions(root_folder_id: str, tab: Tab, editions: int = EDITIONS_TO_READ) -> pd.DataFrame:
    """Long rows for one tab from the newest edition folders, each supplying its own year."""
    folders = _edition_folders(root_folder_id, editions)
    left = [edition for edition, _ in folders if edition in YEARS_LEFT_AS_LIVE]
    if left:
        logger.info("%s: edition(s) %s not read, the year stays as it is live", tab.label, left)
    frames = [
        rows
        for edition, folder_id in folders
        if edition not in YEARS_LEFT_AS_LIVE
        for rows in _read_edition(edition, folder_id, tab)
    ]
    if not frames:
        raise InboxError(
            f"no {tab.label} sheets found under Drive folder {root_folder_id}"
            + (f" (edition(s) {left} are left as they are live)" if left else "")
        )
    merged = pd.concat(frames, ignore_index=True)
    if merged.duplicated(["measure", *tab.keys]).any():
        raise InboxError(f"the same {tab.label} sheet appears in two workbooks of one edition")
    return merged


def combine(long: pd.DataFrame, tab: Tab) -> pd.DataFrame:
    """Tab layout: one row per category, gender, state, year and breakdown value."""
    keys = list(tab.keys)
    sides = {
        measure: long.loc[long["measure"] == measure, keys + ["value"]].rename(columns={"value": measure})
        for measure in (LABOUR_FORCE, EMPLOYED)
    }
    # A key with one measure alone is left out: it would blank the other's live figure.
    both = sides[LABOUR_FORCE].merge(sides[EMPLOYED], on=keys, how="outer", validate="one_to_one", indicator=True)
    alone = both[both["_merge"] != "both"]
    if len(alone):
        logger.warning(
            "%s: %d key(s) with one measure only, left out: %s", tab.label, len(alone),
            "; ".join(sorted({f"{r.Year} {r.Gender}" for r in alone.itertuples()})),
        )
    wide = both[(both["_merge"] == "both") & both[tab.stratum].isin(tab.values)].drop(columns="_merge")
    impossible = wide[EMPLOYED] - wide[LABOUR_FORCE] > ROUNDING_TOLERANCE
    if impossible.any():
        logger.warning(
            "%s: employed exceeds labour force in %d row(s), left out: %s", tab.label,
            int(impossible.sum()),
            "; ".join(sorted({f"{r.State} {r.Year} {r.Gender}" for r in wide[impossible].itertuples()})),
        )
    wide = wide[~impossible]
    wide = wide.assign(
        State=wide["State"].replace({PULAU_PINANG: tab.penang}),
        **{UNEMPLOYED: (wide[LABOUR_FORCE] - wide[EMPLOYED]).round(UNEMPLOYED_DECIMALS)},
    )
    return (
        wide.melt(id_vars=keys, value_vars=[LABOUR_FORCE, EMPLOYED, UNEMPLOYED],
                  var_name="Category", value_name="Value")
        .assign(Value=lambda melted: to_persons(melted["Value"]))     # the live tabs hold persons
        .sort_values(["Category", *keys], kind="stable")
        .reset_index(drop=True)[list(tab.columns)]
    )


def transform(tab: Tab) -> pd.DataFrame:
    """One tab, checked against its spec. Raises before anything is written."""
    df = combine(read_editions(get_drive_id(REGISTRY, "lfs_tables"), tab), tab)
    found = problems(df, tab.spec)
    if found or df.empty:
        raise InboxError(f"refusing to write the {tab.label} tab: " + ("; ".join(found) or "no rows"))
    logger.info("%s: %d rows, %s to %s", tab.label, len(df), df["Year"].min(), df["Year"].max())
    return df


def _live_sheet(tab: Tab) -> str:
    """The tab's Sheet id, once its live header is known to match the spec."""
    sheet_id = get_sheet_id(REGISTRY, tab.registry_key)
    found = header_problems(read_google_sheet(sheet_id, DATA_TAB), tab.spec)
    if found:
        raise InboxError(f"refusing to write the {tab.label} tab: " + "; ".join(found))
    return sheet_id


def main(csv_dir: Path | None = None) -> dict[str, pd.DataFrame]:
    """Every tab is built and checked, and every live header read, before the first write."""
    _read_workbook.cache_clear()
    built = [(tab, transform(tab)) for tab in TABS]
    if csv_dir is None:
        # Upsert; years the editions read do not cover are kept as they are.
        for (tab, df), sheet_id in zip(built, [_live_sheet(tab) for tab, _ in built]):
            upsert_rows_to_sheet(df, sheet_id, DATA_TAB, key_cols=list(tab.spec.key_cols), typed=True)
    else:
        csv_dir.mkdir(parents=True, exist_ok=True)
        for tab, df in built:
            df.to_csv(csv_dir / tab.output_file, index=False)
            logger.info("Wrote %s", csv_dir / tab.output_file)
    return {tab.label: df for tab, df in built}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--csv-dir", type=Path, help="write CSVs here instead of Google Sheets")
    main(parser.parse_args().csv_dir)
