"""Tests for the Labour Force age-by-sex tab fed by the eStatistik tables."""

from unittest.mock import patch

import pandas as pd
import pytest

from pipeline import inbox
from pipeline.transforms import labour_estatistik as les

AGES = ["15–19", "20–24"]


def age_sheet(measure: str, sex: str, rows: list[list], year_line: str = "2023") -> pd.DataFrame:
    """A sheet laid out like eStatistik's B2.3 / B4.3: thousands block, then a percent block."""
    title = f"Table B2.3: {measure} by state, age group and sex, Malaysia, {year_line}"
    return pd.DataFrame(
        [["Jadual B2.3", None, None, None], [title, None, None, None], [None] * 4,
         [sex, None, *AGES], ["Negeri", "Jumlah", None, None], ["State", "Total", None, None]]
        + rows
        + [["Jumlah (%) Total", 100, 100, 100], ["Pulau Pinang", 5.5, 3.6, 5.9]]
    )


def lf_male() -> pd.DataFrame:
    return age_sheet("Labour force", "Lelaki/Male", [
        ["Jumlah (\'000) Total", 10188.5, 399.3, 1282.3], ["Pulau Pinang", 562.8, 14.2, 75.0],
        ["W.P. Putrajaya", 28.2, 0.3, 0.5]])


def emp_male() -> pd.DataFrame:
    return age_sheet("Employed persons", "Lelaki/Male", [
        ["Jumlah (\'000) Total", 9900.0, 350.0, 1200.0], ["Pulau Pinang", 549.3, 10.9, 70.1],
        ["W.P. Putrajaya", 28.0, "-", 0.5]])


class TestParseSheet:
    def test_reads_the_thousands_block_only_and_renames_states(self):
        df = les.parse_sheet("B2.3M 2023", lf_male())
        assert set(df["State"]) == {"Malaysia", "Penang", "W.P. Putrajaya"}
        assert set(df["measure"]) == {"Labour force"} and set(df["Gender"]) == {"Male"}
        assert set(df["Year"]) == {2023}
        penang = df[df["State"] == "Penang"]
        assert dict(zip(penang["Age group"], penang["value"])) == {"Total": 562.8, "15–19": 14.2, "20–24": 75.0}

    def test_title_must_agree_with_the_sheet_name(self):
        with pytest.raises(ValueError, match="title"):
            les.parse_sheet("B4.3M 2023", lf_male())    # B4.3 is Employed, the title says Labour force

    def test_sheet_of_blanks_or_zeros_yields_nothing(self):
        # The 2022 edition's "2020r" sheets are empty or all zero.
        zeros = age_sheet("Labour force", "Lelaki/Male", [["Jumlah (\'000) Total", 0, 0, 0], ["Pulau Pinang", 0, 0, 0]])
        assert les.parse_sheet("B2.3M 2023", zeros).empty

    def test_unknown_state_is_refused(self):
        bad = age_sheet("Labour force", "Lelaki/Male", [["Jumlah (\'000) Total", 1, 1, 1], ["Atlantis", 1, 1, 1]])
        with pytest.raises(ValueError, match="Atlantis"):
            les.parse_sheet("B2.3M 2023", bad)

    def test_other_sheets_are_not_ours(self):
        assert les.sheet_key("B2.4U 2023") is None
        assert les.sheet_key("B4.3F 2021r") == ("Employed", "Female", 2021)


class TestCombine:
    def test_three_categories_with_unemployed_by_subtraction(self):
        long = pd.concat([les.parse_sheet("B2.3M 2023", lf_male()), les.parse_sheet("B4.3M 2023", emp_male())])
        out = les.combine(long)
        assert list(out.columns) == list(les.AGE_SPEC.columns)
        assert set(out["Category"]) == {"Labour force", "Employed", "Unemployed"}
        row = out[(out["State"] == "Penang") & (out["Age group"] == "Total")]
        assert dict(zip(row["Category"], row["Value"])) == {"Labour force": 562.8, "Employed": 549.3, "Unemployed": 13.5}
        # Employed is nil ("-") for Putrajaya 15-19: no unemployed figure can be derived.
        nil = out[(out["State"] == "W.P. Putrajaya") & (out["Age group"] == "15–19") & (out["Category"] == "Unemployed")]
        assert nil["Value"].isna().all()
        assert inbox.problems(out, les.AGE_SPEC, this_year=2026) == []

    def test_employed_above_labour_force_is_left_out(self, caplog):
        emp = age_sheet("Employed persons", "Lelaki/Male", [
            ["Jumlah (\'000) Total", 9900.0, 350.0, 1200.0], ["Pulau Pinang", 700.0, 10.9, 70.1]])
        long = pd.concat([les.parse_sheet("B2.3M 2023", lf_male()), les.parse_sheet("B4.3M 2023", emp)])
        with caplog.at_level("WARNING"):
            out = les.combine(long)
        assert out[(out["State"] == "Penang") & (out["Age group"] == "Total")].empty
        assert "exceeds" in caplog.text


class TestCombineOneSided:
    def test_keys_with_one_measure_only_are_logged(self, caplog):
        with caplog.at_level("WARNING"):
            out = les.combine(les.parse_sheet("B2.3M 2023", lf_male()))
        assert out.empty and "one measure" in caplog.text


class TestParseSheetRefusals:
    def test_unemployed_title_is_not_employed(self):
        sheet = age_sheet("Unemployed persons", "Lelaki/Male", [["Jumlah (\'000) Total", 5, 1, 1]])
        with pytest.raises(ValueError, match="title"):
            les.parse_sheet("B4.3M 2023", sheet)

    def test_sex_header_must_agree_with_the_sheet_name(self):
        with pytest.raises(ValueError, match="Female"):
            les.parse_sheet("B2.3F 2023", lf_male())

    def test_title_year_must_agree_with_the_sheet_name(self):
        with pytest.raises(ValueError, match="2021"):
            les.parse_sheet("B2.3M 2021", lf_male())

    def test_state_listed_twice_is_refused(self):
        # A percent block whose heading is missing would otherwise be read as thousands.
        twice = age_sheet("Labour force", "Lelaki/Male", [
            ["Jumlah (\'000) Total", 10, 4, 6], ["Pulau Pinang", 5, 2, 3], ["Pulau Pinang", 50.0, 50.0, 50.0]])
        with pytest.raises(ValueError, match="twice"):
            les.parse_sheet("B2.3M 2023", twice)

    def test_two_total_columns_are_refused(self):
        sheet = lf_male()
        sheet.iloc[3, 2] = None
        sheet.iloc[4, 2] = "Total"
        with pytest.raises(ValueError, match="header"):
            les.parse_sheet("B2.3M 2023", sheet)

    def test_figures_under_an_unreadable_header_are_refused(self):
        sheet = lf_male()
        sheet.iloc[3, 3] = "20 to 24"
        with pytest.raises(ValueError, match="no age group"):
            les.parse_sheet("B2.3M 2023", sheet)

    def test_spaced_age_header_and_blank_label_rows_are_read(self):
        sheet = lf_male()
        sheet.iloc[3, 3] = "20 - 24"
        sheet.loc[len(sheet)] = ["  ", None, None, None]
        df = les.parse_sheet("B2.3M 2023", sheet)
        assert set(df["Age group"]) == {"Total", "15–19", "20–24"}




class TestReadEditions:
    def test_each_edition_supplies_its_own_year_only(self, caplog):
        folders = [{"id": f"y{year}", "name": f"Labour Force Survey {year}", "mimeType": les.FOLDER_MIME}
                   for year in (2021, 2022, 2023)]
        files = {
            "y2022": [{"id": "old", "name": "a.xlsx", "mimeType": "x"}],
            "y2023": [{"id": "new", "name": "b.xlsx", "mimeType": "x"}, {"id": "pdf", "name": "report.pdf", "mimeType": "x"}],
        }
        own_2022 = age_sheet("Labour force", "Lelaki/Male", [
            ["Jumlah (\'000) Total", 10000.0, 399.3, 1282.3], ["Pulau Pinang", 538.7, 13.9, 68.4]], year_line="2022")
        # A revised 2022 sheet in the 2023 edition: part filled, so never trusted.
        revised = age_sheet("Labour force", "Lelaki/Male", [
            ["Jumlah (\'000) Total", 10000.0, 399.3, 1282.3], ["Pulau Pinang", 0, 0, 0]], year_line="2022r - 2023")
        books = {"old": {"B2.3M 2022": own_2022}, "new": {"B2.3M 2023": lf_male(), "B2.3M 2022r": revised}}
        with patch.object(les, "list_drive_folder", side_effect=lambda fid: folders if fid == "root" else files[fid]), \
             patch.object(les, "_read_workbook", side_effect=lambda fid: books[fid]) as read, \
             caplog.at_level("INFO"):
            long = les.read_editions("root", editions=2)
        assert {call.args[0] for call in read.call_args_list} == {"old", "new"}     # 2021 not read, pdf skipped
        penang = long[(long["State"] == "Penang") & (long["Age group"] == "Total")]
        assert dict(zip(penang["Year"], penang["value"])) == {2022: 538.7, 2023: 562.8}
        assert "B2.3M 2022r" in caplog.text

    def test_two_folders_for_one_year_are_refused(self):
        folders = [{"id": str(n), "name": name, "mimeType": les.FOLDER_MIME}
                   for n, name in enumerate(["Labour Force Survey 2023", "Old Labour Force Survey 2023"])]
        with patch.object(les, "list_drive_folder", return_value=folders), pytest.raises(les.InboxError, match="2023"):
            les.read_editions("root")
