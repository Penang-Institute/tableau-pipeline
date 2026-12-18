"""Labour Force tabs fed by the DOSM Time Series workbooks.

Source (data specification 4, confirmed by Hajar in December 2026):
https://www.dosm.gov.my/portal-main/time-series

Two tabs are built:

  - "Principal labour statistics by sex, Penang": Labour force, Employed,
    Unemployed and Outside labour force by sex.
  - "Principal statistics by state and selected strata": labour force and
    employed persons for 17 states by five strata, with
    unemployed = labour force - employed, as the specification says.

The page address is stable but each Excel link carries an upload timestamp, so
workbooks are found by their title on the page, never by file name.

The strata workbooks have no Male/Female split, so they cannot feed the three
"by sex" tabs (age, highest certificate, marital status).

Usage:
    python -m pipeline.transforms.labour_timeseries --csv-dir OUT   # no Sheets
    python -m pipeline.transforms.labour_timeseries                 # upsert
"""

from __future__ import annotations

import argparse
import html as html_lib
import io
import logging
import numbers
import re
from pathlib import Path
from typing import Mapping, Sequence
from urllib.parse import urljoin

import pandas as pd
import requests

from pipeline.config.registry import get_sheet_id
from pipeline.fetchers.gdrive import read_google_sheet
from pipeline.inbox import InboxError, SheetSpec, header_problems, problems
from pipeline.loaders.google_sheets import upsert_rows_to_sheet

logger = logging.getLogger(__name__)

TIME_SERIES_URL = "https://www.dosm.gov.my/portal-main/time-series"
USER_AGENT = "Mozilla/5.0 (compatible; data-pipeline)"
TIMEOUT_SECONDS = 90

PRINCIPAL_TITLE = "Principal statistics of the labour force by sex"
PRINCIPAL_TAB = "data"
DEMOGRAPHICS_TAB = "Principal statistics by state and selected strata"

MEASURES = {"labour force": "labour_force", "employed persons": "employed_persons"}

# Value columns of each strata workbook, left to right, named as in the spec.
STRATA: Mapping[str, tuple[str, ...]] = {
    "age group": (
        "Total", "15–19", "20–24", "25–29", "30–34", "35–39",
        "40–44", "45–49", "50–54", "55–59", "60–64",
    ),
    "ethnic group": (
        "Total", "Total Malaysian citizens", "Bumiputera", "Chinese", "Indians",
        "Others", "Non Malaysian citizens",
    ),
    "educational attainment": (
        "Total", "No formal education", "Primary", "Secondary", "Tertiary",
    ),
    "highest certificate obtained": (
        # "LCE/ SRA" with the space is how the live tab spells it; the upsert matches keys as text.
        "Total", "UPSR/UPSRA or equivalent", "PT3/PMR/SRP/LCE/ SRA or equivalent",
        "SPM or equivalent", "STPM or equivalent", "Certificate", "Diploma", "Degree",
        "Religious certificate", "No certificate", "Not applicable",
    ),
    "marital status": (
        "Total", "Never married", "Married", "Widowed", "Divorced/permanently separated",
    ),
}
STRATA_TITLES = tuple(
    f"{measure.capitalize()} by {strata}" for measure in MEASURES for strata in STRATA
)

# State names as the specification lists them for the demographics tab.
STATES = frozenset({
    "JOHOR", "KEDAH", "KELANTAN", "MELAKA", "N.SEMBILAN", "PAHANG", "PERAK", "PERLIS",
    "P.PINANG", "SABAH", "SARAWAK", "SELANGOR", "TERENGGANU", "KUALA LUMPUR", "LABUAN",
    "PUTRAJAYA", "MALAYSIA",
})

# Hajar, 15 December 2026: this tab keeps "Outside labour force", which the
# principal workbook still publishes. The strata workbooks do not carry it.
PRINCIPAL_CATEGORIES = ("Labour force", "Employed", "Unemployed", "Outside labour force")
PRINCIPAL_SHEETS = {"P.PINANG(M)": "Male", "P.PINANG(F)": "Female"}

DEMOGRAPHICS_SPEC = SheetSpec(
    columns=("state", "year", "name", "strata", "employed_persons", "labour_force", "unemployed_persons"),
    key_cols=("state", "year", "name", "strata"),
    categories={
        "state": STATES,
        "strata": frozenset(STRATA),
        "name": frozenset(name for names in STRATA.values() for name in names),
    },
    numeric=("employed_persons", "labour_force", "unemployed_persons"),
    year_col="year",
)
PRINCIPAL_SPEC = SheetSpec(
    columns=("Category", "Gender", "Year", "Value"),
    key_cols=("Category", "Gender", "Year"),
    categories={
        "Category": frozenset(PRINCIPAL_CATEGORIES),
        "Gender": frozenset(PRINCIPAL_SHEETS.values()),
    },
    numeric=("Value",),
    year_col="Year",
)

TITLE_PATTERN = re.compile(r"Table \d+:\s*(Labour force|Employed persons) by ([a-z ]+),", re.IGNORECASE)
ROW_PATTERN = re.compile(r"<tr>\s*<td>\s*\d+\.\s*</td>\s*<td>(.*?)</td>(.*?)</tr>", re.DOTALL)
EXCEL_LINK_PATTERN = re.compile(r'href="([^"]+\.xlsx?)"', re.IGNORECASE)
YEAR_PATTERN = re.compile(r"\s*((?:19|20)\d{2})(?!\d)")
# DOSM writes nil as a hyphen, an en dash or a minus sign (U+2212), depending on the sheet.
NIL_MARKS = frozenset({"", "-", "–", "\u2212"})
UNEMPLOYED_DECIMALS = 3    # trims float noise from the subtraction; source has 1 to 3
ROUNDING_TOLERANCE = 0.1   # thousand persons; the two measures are rounded separately
# DOSM publishes thousands. The live Principal, age and certificate tabs hold
# persons; the strata tab holds thousands and is written as published.
PERSONS_PER_THOUSAND = 1000
TITLE_ROWS = 4


def _squash(text: object) -> str:
    return "".join(str(text).split()).lower()


def to_persons(thousands: pd.Series) -> pd.Series:
    """Whole persons from thousands; blanks stay blank, and 11.3 reaches the Sheet as "11300"."""
    return (thousands * PERSONS_PER_THOUSAND).round().astype("Int64")


def _year(cell: object) -> int | None:
    """The year in a row label, tolerating footnote marks such as '2020b'.

    A fractional number (253.1, or 1693.3 thousand persons) is a value, not a year.
    """
    if isinstance(cell, numbers.Real):
        if pd.isna(cell) or cell != int(cell):
            return None
        cell = int(cell)
    match = YEAR_PATTERN.match(str(cell))
    return int(match.group(1)) if match else None


def _number(cell: object) -> float:
    """A value cell as a float; DOSM's '-' (nil) becomes blank. Text raises."""
    if pd.isna(cell) or str(cell).strip() in NIL_MARKS:
        return float("nan")
    return float(cell)


def _split(raw: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, list[int]]:
    """(header rows, year rows, years) for the columns right of the year column.

    The year column is the one holding the most years: some sheets carry stray
    cells left of the table, so it is not always the first non-empty column.
    """
    years_by_col = raw.apply(lambda col: col.map(_year))
    year_col = years_by_col.notna().sum().idxmax()
    years = years_by_col[year_col]
    is_data = years.notna().to_numpy()
    if not is_data.any():
        raise ValueError("no year rows found")
    values = raw.loc[:, raw.columns > year_col]
    return values.iloc[: is_data.argmax()], values[is_data], [int(y) for y in years[is_data]]


def _state(sheet_name: str) -> str:
    state = re.sub(r"^W\.P\.\s*", "", sheet_name.strip().upper())
    if state not in STATES:
        raise ValueError(f"sheet '{sheet_name}' is not a state in the specification")
    return state


def _title(raw: pd.DataFrame) -> tuple[str, str]:
    """(measure, strata) from the English table title at the top of a sheet."""
    for cell in raw.head(TITLE_ROWS).to_numpy().ravel():
        match = TITLE_PATTERN.search(str(cell))
        if match and match.group(2).strip().lower() in STRATA:
            return MEASURES[match.group(1).lower()], match.group(2).strip().lower()
    raise ValueError("no 'Table N: <measure> by <strata>' title found")


def _named_columns(header: pd.DataFrame, names: Sequence[str]) -> list[tuple[int, str]]:
    """(column position, spec name) for each headed column, matched in order.

    A sheet may lack a spec column (W.P. Putrajaya has no "Religious
    certificate"), so names are read from each header, never from position.
    A header that matches several names ("... Malaysian citizens Jumlah Total"
    also holds "total") takes the one with the most words. A column with no
    header text is skipped here; _parse_strata_sheet refuses one inside the table.
    """
    remaining = list(names)
    matched = []
    for position in range(header.shape[1]):
        text = " ".join(" ".join(str(cell).split()) for cell in header.iloc[:, position].dropna())
        if not text:
            continue
        seen = _squash(text)
        fits = [name for name in remaining if all(_squash(word) in seen for word in name.split())]
        if not fits:
            raise ValueError(f"column {position + 1} is headed '{text}', which matches no expected name")
        name = max(fits, key=lambda candidate: len(candidate.split()))  # ties: first in order
        matched.append((position, name))
        remaining = remaining[remaining.index(name) + 1:]
    if not matched:
        raise ValueError("no headed value column found")
    return matched


def _parse_strata_sheet(raw: pd.DataFrame, names: Sequence[str]) -> pd.DataFrame:
    """Long rows (year, name, value) from one state's sheet."""
    header, data, years = _split(raw)
    columns = _named_columns(header, names)
    headed = {position for position, _ in columns}
    for position in range(max(headed)):
        if position not in headed and data.iloc[:, position].notna().any():
            raise ValueError(f"column {position + 1} holds figures but has no header")
    rows = [
        (year, [(name, _number(data.iloc[row, position])) for position, name in columns])
        for row, year in enumerate(years)
    ]
    # A year label with no figures at all is a leftover cell, not a data row.
    return pd.DataFrame(
        [
            {"year": year, "name": name, "value": value}
            for year, cells in rows
            if not all(pd.isna(value) for _, value in cells)
            for name, value in cells
        ],
        columns=["year", "name", "value"],
    )


def _suspect_years(years: Sequence[int]) -> set[int]:
    """Year labels that cannot be trusted: repeated, or breaking the ascending order.

    DOSM's 2025 release labels a 1995 row "2020". Both neighbours of a break
    are dropped, since the sheet does not say which of the two is mislabelled.
    """
    repeated = {year for year in years if years.count(year) > 1}
    breaks = {
        year
        for earlier, later in zip(years, years[1:])
        if earlier >= later
        for year in (earlier, later)
    }
    return repeated | breaks


def parse_strata_workbook(sheets: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
    """Long rows (state, year, name, strata, measure, value) from one workbook."""
    frames = []
    for sheet_name, raw in sheets.items():
        try:
            measure, strata = _title(raw)
            rows = _parse_strata_sheet(raw, STRATA[strata])
            state = _state(sheet_name)
        except ValueError as error:
            raise ValueError(f"sheet '{sheet_name}': {error}") from error
        suspect = _suspect_years(rows.loc[rows["name"] == rows["name"].iloc[0], "year"].tolist())
        if suspect:
            # Which row is right cannot be told from the sheet, so none of them
            # is used and the live figures for those years stay as they are.
            logger.warning(
                "%s by %s, sheet '%s': year(s) %s are repeated or out of sequence and are left out",
                measure, strata, sheet_name, ", ".join(map(str, sorted(suspect))),
            )
        frames.append(rows[~rows["year"].isin(suspect)].assign(state=state, strata=strata, measure=measure))
    return pd.concat(frames, ignore_index=True)


def combine(long: pd.DataFrame) -> pd.DataFrame:
    """Demographics tab layout: one row per state, year, name and strata.

    Only keys present in both measures are kept: a row with one measure alone
    would blank the other measure's live figure on upsert.
    """
    keys = list(DEMOGRAPHICS_SPEC.key_cols)
    sides = {
        measure: long.loc[long["measure"] == measure, keys + ["value"]].rename(columns={"value": measure})
        for measure in MEASURES.values()
    }
    missing = [measure for measure, side in sides.items() if side.empty]
    if missing:
        raise ValueError(f"no workbook supplied measure(s): {', '.join(missing)}")
    wide = sides["labour_force"].merge(sides["employed_persons"], on=keys, validate="one_to_one")
    one_sided = len(long) - 2 * len(wide)
    if one_sided:
        logger.warning("%d value(s) have no counterpart in the other measure and are left out", one_sided)
    # Employed cannot exceed the labour force. Beyond the source's own rounding
    # it is a publisher error, so the row is left out rather than published.
    impossible = wide["employed_persons"] - wide["labour_force"] > ROUNDING_TOLERANCE
    if impossible.any():
        logger.warning(
            "employed exceeds labour force in %d row(s), left out: %s",
            int(impossible.sum()),
            "; ".join(sorted({f"{r.state} {r.year} {r.strata}" for r in wide[impossible].itertuples()})),
        )
    wide = wide[~impossible]
    unemployed = (wide["labour_force"] - wide["employed_persons"]).round(UNEMPLOYED_DECIMALS)
    return (
        wide.assign(unemployed_persons=unemployed)
        .sort_values(keys, kind="stable")
        .reset_index(drop=True)[list(DEMOGRAPHICS_SPEC.columns)]
    )


def parse_principal(sheets: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
    """Principal tab layout from the Penang male and female sheets."""
    by_name = {_squash(name).upper(): raw for name, raw in sheets.items()}
    wanted = {_squash(category): category for category in PRINCIPAL_CATEGORIES}
    records = []
    for sheet_name, gender in PRINCIPAL_SHEETS.items():
        if sheet_name not in by_name:
            raise ValueError(f"principal workbook has no sheet '{sheet_name}'")
        header, data, years = _split(by_name[sheet_name])
        positions = {
            wanted[_squash(cell)]: position
            for row in header.itertuples(index=False)
            for position, cell in enumerate(row)
            if _squash(cell) in wanted
        }
        absent = [category for category in PRINCIPAL_CATEGORIES if category not in positions]
        if absent:
            raise ValueError(f"sheet '{sheet_name}' has no column(s): {', '.join(absent)}")
        records.extend(
            {"Category": category, "Gender": gender, "Year": year, "Value": _number(cell)}
            for category in PRINCIPAL_CATEGORIES
            for year, cell in zip(years, data.iloc[:, positions[category]])
        )
    thousands = pd.DataFrame(records, columns=list(PRINCIPAL_SPEC.columns))
    return thousands.assign(Value=to_persons(thousands["Value"]))


def find_links(page: str, titles: Sequence[str]) -> dict[str, str]:
    """Excel address of each titled workbook listed on the Time Series page."""
    listed = {}
    for title_html, cells in ROW_PATTERN.findall(page):
        title = " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", title_html)).split()).lower()
        links = EXCEL_LINK_PATTERN.findall(cells)
        if links:
            listed[title] = urljoin(TIME_SERIES_URL, links[0])
    found = {
        wanted: next((url for title, url in listed.items() if title.startswith(wanted.lower() + ",")), None)
        for wanted in titles
    }
    missing = [wanted for wanted, url in found.items() if url is None]
    if missing:
        raise ValueError(f"not listed on {TIME_SERIES_URL}: {', '.join(missing)}")
    return found


def _get(url: str) -> requests.Response:
    # ponytail: no retry; the weekly run tries again. Add one if DOSM proves flaky.
    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_SECONDS)
    response.raise_for_status()
    return response


def fetch() -> dict[str, dict[str, pd.DataFrame]]:
    """Every needed workbook, as {title: {sheet name: raw sheet}}."""
    links = find_links(_get(TIME_SERIES_URL).text, [PRINCIPAL_TITLE, *STRATA_TITLES])
    return {
        title: pd.read_excel(io.BytesIO(_get(url).content), sheet_name=None, header=None)
        for title, url in links.items()
    }


def transform(books: Mapping[str, Mapping[str, pd.DataFrame]] | None = None) -> dict[str, pd.DataFrame]:
    """Both tabs, checked against their specs. Raises before anything is written."""
    books = fetch() if books is None else books
    long = pd.concat([parse_strata_workbook(books[title]) for title in STRATA_TITLES], ignore_index=True)
    tabs = {"principal": parse_principal(books[PRINCIPAL_TITLE]), "demographics": combine(long)}
    for name, spec in (("principal", PRINCIPAL_SPEC), ("demographics", DEMOGRAPHICS_SPEC)):
        found = problems(tabs[name], spec)
        if found:
            raise InboxError(f"refusing to write '{name}': " + "; ".join(found))
        logger.info("%s: %d rows, %s to %s", name, len(tabs[name]),
                    tabs[name][spec.year_col].min(), tabs[name][spec.year_col].max())
    return tabs


def load(tabs: Mapping[str, pd.DataFrame]) -> None:
    """Upsert both tabs; older rows the workbooks no longer cover are kept."""
    targets = (
        ("principal", PRINCIPAL_SPEC, get_sheet_id("labour", "principal"), PRINCIPAL_TAB),
        ("demographics", DEMOGRAPHICS_SPEC, get_sheet_id("labour_demographics", "output"), DEMOGRAPHICS_TAB),
    )
    # Check every live header first, so a mismatch on one tab writes neither.
    for name, spec, sheet_id, tab in targets:
        found = header_problems(read_google_sheet(sheet_id, tab), spec)
        if found:
            raise InboxError(f"refusing to write '{name}': " + "; ".join(found))
    for name, spec, sheet_id, tab in targets:
        upsert_rows_to_sheet(tabs[name], sheet_id, tab, key_cols=list(spec.key_cols), typed=True)


def main(csv_dir: Path | None = None) -> dict[str, pd.DataFrame]:
    tabs = transform()
    if csv_dir is None:
        load(tabs)
        return tabs
    csv_dir.mkdir(parents=True, exist_ok=True)
    for name, df in tabs.items():
        df.to_csv(csv_dir / f"labour_{name}.csv", index=False)
        logger.info("Wrote %s", csv_dir / f"labour_{name}.csv")
    return tabs


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--csv-dir", type=Path, help="write CSVs here instead of Google Sheets")
    main(parser.parse_args().csv_dir)
