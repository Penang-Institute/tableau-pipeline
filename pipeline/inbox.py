"""Shared inbox engine: Drive folder -> parse by sheet name -> validate -> upsert.

For sources a person downloads by hand (eStatistik, MIDA, NAPIC) and drops into
a Drive folder. Generalises the flow gdp_capita_states.py proved:

  - a workbook is recognised by the sheet names it holds, never by its file
    name, which the data specs allow to change between releases;
  - where publications overlap, the newest one wins;
  - rows are checked against the sheet's spec before anything is written;
  - the write is an upsert on a natural key, so older history is kept;
  - a file that cannot be read fails the run instead of logging "0 rows".

One deliberate difference from gdp_capita_states.main: if any file is
unreadable, nothing is written. Loading the files that did parse would let an
older publication overwrite revised live figures when the newest is the broken
one.

A transform supplies a parser and a SheetSpec, then calls run().
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from pipeline.fetchers.gdrive import (
    download_excel_from_drive,
    list_drive_folder,
    read_google_sheet,
)
from pipeline.loaders.google_sheets import dataframe_to_rows, upsert_rows_to_sheet

logger = logging.getLogger(__name__)

EXCEL_SUFFIXES = (".xlsx", ".xls")
EXCEL_LOCK_PREFIX = "~$"
EARLIEST_YEAR = 1900
SAMPLE_SIZE = 5

# Receives {requested sheet name: raw sheet read with header=None} and returns
# rows in the spec's long layout.
Parser = Callable[[dict[str, pd.DataFrame]], pd.DataFrame]


class InboxError(RuntimeError):
    """The inbox produced nothing usable, or rows that must not be written."""


@dataclass(frozen=True)
class SheetSpec:
    """What a target tab must look like, taken from the data specification."""

    columns: tuple[str, ...]                  # exact output columns, in order
    # Natural key for the upsert. Must hold text or whole numbers: the Sheet
    # matches keys as text, so emit dates as ISO strings, never Timestamps.
    key_cols: tuple[str, ...]
    categories: Mapping[str, frozenset] = field(default_factory=dict)  # column -> allowed values
    numeric: tuple[str, ...] = ()             # columns that must hold numbers (blank allowed)
    year_col: str | None = None               # checked against a sane range
    order_col: str | None = None              # publication recency: highest value is newest


def _sample(values) -> str:
    listed = sorted({str(v) for v in values})
    more = f" (+{len(listed) - SAMPLE_SIZE} more)" if len(listed) > SAMPLE_SIZE else ""
    return ", ".join(listed[:SAMPLE_SIZE]) + more


def _key_text(df: pd.DataFrame, key_cols: Sequence[str]) -> pd.DataFrame:
    """Key columns as the text upsert_rows_to_sheet will match them on."""
    keys = list(key_cols)
    return pd.DataFrame(dataframe_to_rows(df[keys]), columns=keys, index=df.index)


def _file_fault(rows: pd.DataFrame, spec: SheetSpec) -> str | None:
    """Why one parsed file cannot be used, or None."""
    if rows.empty:
        return "has the sheet(s) but yielded no rows"
    clashes = int(_key_text(rows, spec.key_cols).duplicated().sum())
    if clashes:
        # Across files the newest wins. Inside one file it is a parser bug.
        return f"{clashes} row(s) repeat a key {list(spec.key_cols)} within the file"
    if spec.order_col and pd.isna(rows[spec.order_col].max()):
        return f"no usable '{spec.order_col}' to date the publication by"
    return None


def read_inbox(
    folder_id: str,
    sheet_names: Sequence[str],
    parse: Parser,
    spec: SheetSpec,
    skip_unmatched: bool = False,
) -> tuple[pd.DataFrame, list[str]]:
    """Parse every workbook in the folder.

    Returns (rows, unreadable). unreadable names each workbook that raised,
    gave no rows, repeated a key, or lacked one of sheet_names. The last case
    is how a new edition with a renamed sheet shows up, so it counts as a
    failure. Set skip_unmatched only for a folder shared by several parsers,
    where a workbook without these sheets belongs to another one.
    """
    wanted = [name.strip() for name in sheet_names]
    frames: list[pd.DataFrame] = []
    unreadable: list[str] = []

    for entry in list_drive_folder(folder_id):
        name = entry["name"]
        if name.startswith(EXCEL_LOCK_PREFIX) or not name.lower().endswith(EXCEL_SUFFIXES):
            continue
        try:
            xls = download_excel_from_drive(entry["id"])
            actual = {sheet.strip(): sheet for sheet in xls.sheet_names}
            if not set(wanted) <= set(actual):
                if skip_unmatched:
                    logger.info("Skipping %s: no sheet(s) %s", name, ", ".join(wanted))
                    continue
                raise InboxError(f"no sheet(s) {', '.join(wanted)}")
            rows = parse({
                sheet: pd.read_excel(xls, sheet_name=actual[sheet], header=None)
                for sheet in wanted
            })
            fault = _file_fault(rows, spec)
            if fault:
                raise InboxError(fault)
        except Exception as error:  # one bad file must not hide the others
            logger.warning("Cannot use %s: %s", name, error)
            unreadable.append(name)
            continue
        logger.info("Parsed %s: %d rows", name, len(rows))
        frames.append(rows)

    if not frames:
        return pd.DataFrame(columns=list(spec.columns)), unreadable
    if spec.order_col:
        # Drive lists by name. Put the newest publication last so its revised
        # figures win the keep="last" dedupe below.
        frames = sorted(frames, key=lambda frame: frame[spec.order_col].max())
    merged = pd.concat(frames, ignore_index=True)
    newest = ~_key_text(merged, spec.key_cols).duplicated(keep="last")
    return merged[newest].reset_index(drop=True), unreadable


def _key_problems(df: pd.DataFrame, spec: SheetSpec) -> list[str]:
    found: list[str] = []
    for col in spec.key_cols:
        dtype = df[col].dtype
        if pd.api.types.is_float_dtype(dtype) or pd.api.types.is_datetime64_any_dtype(dtype):
            found.append(f"{col}: key must be text or whole numbers, got {dtype}")
    text = _key_text(df, spec.key_cols)
    for col in spec.key_cols:
        blank = int(text[col].str.strip().eq("").sum())
        if blank:
            found.append(f"{col}: {blank} blank key value(s)")
    duplicates = int(text.duplicated().sum())
    if duplicates:
        found.append(f"{duplicates} duplicate row(s) on key {list(spec.key_cols)}")
    return found


def problems(df: pd.DataFrame, spec: SheetSpec, this_year: int | None = None) -> list[str]:
    """Every reason df must not be written to its tab. Empty list means clean."""
    if list(df.columns) != list(spec.columns):
        return [f"columns are {list(df.columns)}, expected {list(spec.columns)}"]

    found = _key_problems(df, spec)

    for col, allowed in spec.categories.items():
        unknown = set(df[col].dropna()) - set(allowed)
        if unknown:
            found.append(f"{col}: value(s) not in the spec: {_sample(unknown)}")

    for col in spec.numeric:
        numbers = pd.to_numeric(df[col], errors="coerce").astype(float)
        bad = df[col].notna() & ~np.isfinite(numbers)
        if bad.any():
            found.append(f"{col}: not numeric: {_sample(df.loc[bad, col])}")

    if spec.year_col:
        latest = (this_year or pd.Timestamp.today().year) + 1
        years = pd.to_numeric(df[spec.year_col], errors="coerce")
        outside = ~years.between(EARLIEST_YEAR, latest)
        if outside.any():
            found.append(
                f"{spec.year_col}: outside {EARLIEST_YEAR} to {latest}: "
                + _sample(df.loc[outside, spec.year_col])
            )
    return found


def header_problems(live: pd.DataFrame, spec: SheetSpec) -> list[str]:
    """Differences between a non-empty live tab's header and the spec.

    upsert_rows_to_sheet writes df[live header]: a spec column the tab lacks
    would be dropped without a word, and an extra tab column raises mid-write.
    """
    if live.empty:
        return []
    missing = [col for col in spec.columns if col not in live.columns]
    extra = [col for col in live.columns if col not in spec.columns]
    return (
        ([f"live tab is missing column(s): {', '.join(missing)}"] if missing else [])
        + ([f"live tab has column(s) not in the spec: {', '.join(map(str, extra))}"] if extra else [])
    )


def diff_against_live(
    new: pd.DataFrame, live: pd.DataFrame, key_cols: Sequence[str],
) -> dict[str, int]:
    """What an upsert of new would do to the live tab, as row counts.

    ponytail: cells are compared as the text the Sheet would hold, so a live
    "1" against a new "1.0" counts as changed. Good enough to spot a wrong
    write before it happens; compare numerically if the noise gets in the way.
    """
    cols = list(new.columns)
    keys = list(key_cols)
    if live.empty:
        return {"added": len(new), "changed": 0, "unchanged": 0, "kept_from_live": 0}
    missing = [col for col in cols if col not in live.columns]
    if missing:
        raise InboxError(f"live tab is missing column(s): {', '.join(missing)}")

    def by_key(df: pd.DataFrame) -> dict[tuple, tuple]:
        text = pd.DataFrame(dataframe_to_rows(df[cols]), columns=cols)
        return {
            tuple(record[k] for k in keys): tuple(record[c] for c in cols)
            for record in text.to_dict("records")
        }

    new_rows, live_rows = by_key(new), by_key(live)
    shared = new_rows.keys() & live_rows.keys()
    changed = sum(1 for key in shared if new_rows[key] != live_rows[key])
    return {
        "added": len(new_rows) - len(shared),
        "changed": changed,
        "unchanged": len(shared) - changed,
        "kept_from_live": len(live_rows) - len(shared),
    }


def run(
    folder_id: str,
    sheet_names: Sequence[str],
    parse: Parser,
    spec: SheetSpec,
    spreadsheet_id: str,
    tab: str,
    dry_run: bool = False,
    skip_unmatched: bool = False,
) -> pd.DataFrame:
    """Read the inbox, validate, and upsert into the tab.

    Every check happens before the write, and any failure writes nothing.
    With dry_run, logs what the upsert would change instead of writing: run it
    before a new transform's first real write.
    """
    df, unreadable = read_inbox(folder_id, sheet_names, parse, spec, skip_unmatched)
    if unreadable:
        raise InboxError(
            f"inbox file(s) for '{tab}' yielded no rows: {', '.join(unreadable)}. "
            "Nothing was written. Fix the parser or remove the file from the inbox."
        )
    if df.empty:
        raise InboxError(f"no rows for '{tab}' from inbox folder {folder_id}")

    live = read_google_sheet(spreadsheet_id, tab)
    found = problems(df, spec) + header_problems(live, spec)
    if found:
        raise InboxError(f"refusing to write '{tab}': " + "; ".join(found))

    if dry_run:
        logger.info("DRY RUN '%s': %s", tab, diff_against_live(df, live, spec.key_cols))
    else:
        upsert_rows_to_sheet(df, spreadsheet_id, tab, key_cols=list(spec.key_cols))
    return df
