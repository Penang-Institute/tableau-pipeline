"""Tests for the shared inbox engine (Drive folder -> parse -> validate -> upsert)."""

import io
from unittest.mock import patch

import pandas as pd
import pytest

from pipeline import inbox
from pipeline.inbox import InboxError, SheetSpec

SPEC = SheetSpec(
    columns=("State", "Year", "Value"),
    key_cols=("State", "Year"),
    categories={"State": frozenset({"Penang", "Johor"})},
    numeric=("Value",),
    year_col="Year",
    order_col="Year",
)


def workbook(**sheets: pd.DataFrame) -> pd.ExcelFile:
    """A real in-memory workbook, so sheet lookup runs against pandas itself."""
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer) as writer:
        for name, df in sheets.items():
            df.to_excel(writer, sheet_name=name, header=False, index=False)
    return pd.ExcelFile(io.BytesIO(buffer.getvalue()))


def table(*rows) -> pd.DataFrame:
    return pd.DataFrame(list(rows))


def parse(sheets: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Toy parser: sheet B1 already holds State, Year, Value rows."""
    return sheets["B1"].set_axis(list(SPEC.columns), axis=1)


def fake_drive(files: dict[str, pd.ExcelFile]):
    """Patch the two Drive calls the engine makes."""
    listing = [{"id": name, "name": name} for name in files]
    return (
        patch.object(inbox, "list_drive_folder", return_value=listing),
        patch.object(inbox, "download_excel_from_drive", side_effect=lambda file_id: files[file_id]),
    )


def read(files, parser=parse, **kwargs):
    listed, downloaded = fake_drive(files)
    with listed, downloaded:
        return inbox.read_inbox("folder", ["B1"], parser, SPEC, **kwargs)


class TestReadInbox:
    def test_finds_the_sheet_whatever_the_file_is_called(self):
        df, unreadable = read({"renamed by Hajar.xlsx": workbook(B1=table(["Penang", 2024, 1.5]))})
        assert df.to_dict("records") == [{"State": "Penang", "Year": 2024, "Value": 1.5}]
        assert unreadable == []

    def test_matches_a_sheet_name_with_stray_spaces(self):
        df, _ = read({"a.xlsx": workbook(**{" B1 ": table(["Penang", 2024, 1.5])})})
        assert len(df) == 1

    def test_ignores_files_that_are_not_workbooks(self):
        df, unreadable = read({
            "notes.pdf": None,
            "~$lock.xlsx": None,
            "a.xlsx": workbook(B1=table(["Penang", 2024, 1.5])),
        })
        assert len(df) == 1
        assert unreadable == []

    def test_a_new_edition_with_a_renamed_sheet_is_reported(self):
        # The GDP failure of Jul to Oct 2026: the old file still parsed, the
        # new one had a renumbered sheet, and the run reported success.
        _, unreadable = read({
            "old.xlsx": workbook(B1=table(["Penang", 2023, 1.0])),
            "new.xlsx": workbook(B9=table(["Penang", 2024, 2.0])),
        })
        assert unreadable == ["new.xlsx"]

    def test_a_shared_folder_can_skip_other_parsers_workbooks(self):
        df, unreadable = read({
            "other publication.xlsx": workbook(Z9=table(["x", 1, 1])),
            "a.xlsx": workbook(B1=table(["Penang", 2024, 1.5])),
        }, skip_unmatched=True)
        assert len(df) == 1
        assert unreadable == []

    def test_reports_a_file_that_has_the_sheet_but_yields_nothing(self):
        files = {"empty.xlsx": workbook(B1=table(["Penang", 2024, 1.5]))}
        _, unreadable = read(files, parser=lambda sheets: parse(sheets).iloc[0:0])
        assert unreadable == ["empty.xlsx"]

    def test_reports_a_file_whose_rows_repeat_a_key(self):
        _, unreadable = read({"clash.xlsx": workbook(B1=table(["Penang", 2024, 1.0], ["Penang", 2024, 999.0]))})
        assert unreadable == ["clash.xlsx"]

    def test_reports_a_file_that_cannot_be_dated(self):
        files = {"undated.xlsx": workbook(B1=table(["Penang", 2024, 1.5]))}
        _, unreadable = read(files, parser=lambda sheets: parse(sheets).assign(Year=None))
        assert unreadable == ["undated.xlsx"]

    def test_reports_a_file_the_parser_cannot_read(self):
        _, unreadable = read({"two columns.xlsx": workbook(B1=table(["Penang", 2024]))})
        assert unreadable == ["two columns.xlsx"]

    def test_the_newest_publication_wins_whatever_the_listing_order(self):
        df, _ = read({
            "a_newer.xlsx": workbook(B1=table(["Penang", 2023, 9.0], ["Penang", 2024, 2.0])),
            "b_older.xlsx": workbook(B1=table(["Penang", 2022, 1.0], ["Penang", 2023, 1.0])),
        })
        assert dict(zip(df["Year"], df["Value"])) == {2022: 1.0, 2023: 9.0, 2024: 2.0}

    def test_no_usable_file_gives_an_empty_frame_with_the_spec_columns(self):
        df, _ = read({})
        assert df.empty and list(df.columns) == list(SPEC.columns)


def good() -> pd.DataFrame:
    return pd.DataFrame({"State": ["Penang", "Johor"], "Year": [2024, 2024], "Value": [1.5, 2.5]})


class TestProblems:
    def test_a_conforming_frame_has_none(self):
        assert inbox.problems(good(), SPEC) == []

    def test_columns_must_match_the_spec_in_order(self):
        found = inbox.problems(good()[["Year", "State", "Value"]], SPEC)
        assert len(found) == 1 and "columns" in found[0]

    @pytest.mark.parametrize("change, expected", [
        ({"State": ["Penang", "Pulau Pinang"]}, "Pulau Pinang"),
        ({"State": ["Penang", None]}, "blank"),
        ({"State": ["Penang", "Penang"]}, "duplicate"),
        ({"Value": [1.5, "n.a."]}, "not numeric"),
        ({"Value": [1.5, float("inf")]}, "not numeric"),
        # The Sheet matches keys as text: 2024.0 never meets a live "2024",
        # and 2024 beside "2024" is one key written twice.
        ({"Year": [2024.0, 2023.0]}, "whole numbers"),
        ({"State": ["Penang", "Penang"], "Year": [2024, "2024"]}, "duplicate"),
        ({"Year": [2024, 20244]}, "outside"),
        ({"Year": [2024, 1800]}, "outside"),
    ])
    def test_each_rule_is_reported(self, change, expected):
        found = inbox.problems(good().assign(**change), SPEC, this_year=2026)
        assert any(expected in line for line in found), found

    def test_every_problem_is_reported_at_once(self):
        bad = good().assign(State=["Penang", "Perak"], Value=[1.5, "x"])
        assert len(inbox.problems(bad, SPEC)) == 2

    def test_a_blank_value_is_allowed_in_a_numeric_column(self):
        assert inbox.problems(good().assign(Value=[1.5, None]), SPEC) == []


class TestDiffAgainstLive:
    def test_counts_added_changed_unchanged_and_kept(self):
        new = pd.DataFrame({"State": ["Penang"] * 3, "Year": [2022, 2023, 2024], "Value": [1, 9, 2]})
        live = pd.DataFrame({"State": ["Penang"] * 3, "Year": [2021, 2022, 2023], "Value": [0, 1, 1]})
        assert inbox.diff_against_live(new, live, SPEC.key_cols) == {
            "added": 1, "changed": 1, "unchanged": 1, "kept_from_live": 1,
        }

    def test_an_empty_live_tab_means_everything_is_added(self):
        assert inbox.diff_against_live(good(), pd.DataFrame(), SPEC.key_cols)["added"] == 2

    def test_a_live_tab_without_the_spec_columns_is_refused(self):
        with pytest.raises(InboxError, match="missing"):
            inbox.diff_against_live(good(), pd.DataFrame({"State": ["Penang"]}), SPEC.key_cols)


def run(files, live=None, **kwargs):
    listed, downloaded = fake_drive(files)
    live = pd.DataFrame() if live is None else live
    with listed, downloaded, \
            patch.object(inbox, "upsert_rows_to_sheet") as upsert, \
            patch.object(inbox, "read_google_sheet", return_value=live) as read_live:
        try:
            result = inbox.run("folder", ["B1"], parse, SPEC, "sheet-id", "data", **kwargs)
        except InboxError as error:
            result = error
    return result, upsert, read_live


class TestRun:
    def test_upserts_validated_rows_on_the_spec_key(self):
        result, upsert, _ = run({"a.xlsx": workbook(B1=table(["Penang", 2024, 1.5]))})
        assert len(result) == 1
        (df, sheet_id, tab), kwargs = upsert.call_args
        assert df.to_dict("records") == [{"State": "Penang", "Year": 2024, "Value": 1.5}]
        assert (sheet_id, tab, kwargs) == ("sheet-id", "data", {"key_cols": ["State", "Year"]})

    def test_nothing_parsed_fails_the_run_and_writes_nothing(self):
        result, upsert, _ = run({"other.xlsx": workbook(Z9=table(["x", 1, 1]))})
        assert isinstance(result, InboxError) and "no rows" in str(result)
        upsert.assert_not_called()

    def test_an_empty_folder_fails_the_run(self):
        result, upsert, _ = run({})
        assert isinstance(result, InboxError) and "no rows" in str(result)
        upsert.assert_not_called()

    def test_invalid_rows_stop_the_write(self):
        result, upsert, _ = run({"a.xlsx": workbook(B1=table(["Perak", 2024, 1.5]))})
        assert isinstance(result, InboxError) and "Perak" in str(result)
        upsert.assert_not_called()

    def test_one_unreadable_file_stops_the_whole_write(self):
        # Otherwise an older file could overwrite revised live figures when
        # the newest publication is the one that failed.
        result, upsert, _ = run({
            "a.xlsx": workbook(B1=table(["Penang", 2024, 1.5])),
            "broken.xlsx": workbook(B1=table(["Penang", 2024])),
        })
        assert isinstance(result, InboxError) and "broken.xlsx" in str(result)
        upsert.assert_not_called()

    @pytest.mark.parametrize("live, expected", [
        (pd.DataFrame({"State": ["Penang"], "Year": [2023]}), "missing column(s): Value"),
        (pd.DataFrame({"State": ["Penang"], "Year": [2023], "Value": [1], "Note": ["x"]}), "not in the spec: Note"),
    ])
    def test_a_live_tab_whose_header_differs_from_the_spec_is_refused(self, live, expected):
        result, upsert, _ = run({"a.xlsx": workbook(B1=table(["Penang", 2024, 1.5]))}, live=live)
        assert isinstance(result, InboxError) and expected in str(result)
        upsert.assert_not_called()

    def test_dry_run_logs_the_change_against_a_populated_tab(self, caplog):
        live = pd.DataFrame({"State": ["Penang"], "Year": [2023], "Value": [1.0]})
        with caplog.at_level("INFO", logger="pipeline.inbox"):
            _, upsert, _ = run({"a.xlsx": workbook(B1=table(["Penang", 2024, 1.5]))}, live=live, dry_run=True)
        assert "'added': 1" in caplog.text and "'kept_from_live': 1" in caplog.text
        upsert.assert_not_called()

    def test_dry_run_reads_the_live_tab_and_never_writes(self):
        result, upsert, read_live = run({"a.xlsx": workbook(B1=table(["Penang", 2024, 1.5]))}, dry_run=True)
        assert len(result) == 1
        read_live.assert_called_once_with("sheet-id", "data")
        upsert.assert_not_called()
