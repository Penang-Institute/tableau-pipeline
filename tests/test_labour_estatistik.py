"""Tests for the Labour Force "by sex" tabs fed by the eStatistik tables."""

from unittest.mock import patch

import pandas as pd
import pytest

from pipeline import inbox
from pipeline.transforms import labour_estatistik as les

AGES = list(les.AGE.values[1:])
THOUSANDS = "Jumlah ('000) Total"


def figures(label: str, total: float, *known: object, width: int = len(AGES)) -> list:
    """A table row whose parts add up to its total: the known figures first, the remainder last."""
    rest = round(total - sum(value for value in known if not isinstance(value, str)), 1)
    return [label, total, *known, *[0] * (width - len(known) - 1), rest]


def parse(name: str, raw: pd.DataFrame, tab: les.Tab = les.AGE) -> pd.DataFrame:
    return les.parse_sheet(name, raw, tab)


def age_sheet(measure: str, sex: str, rows: list[list], year_line: str = "2023") -> pd.DataFrame:
    """A sheet laid out like eStatistik's B2.3 / B4.3: thousands block, then a percent block."""
    title = f"Table B2.3: {measure} by state, age group and sex, Malaysia, {year_line}"
    return pd.DataFrame(
        [["Jadual B2.3"], [title], [None], [sex, None, *AGES], ["Negeri", "Jumlah"], ["State", "Total"]]
        + rows
        + [["Jumlah (%) Total", 100, 100, 100], ["Pulau Pinang", 5.5, 3.6, 5.9]]
    )


def lf_male() -> pd.DataFrame:
    return age_sheet("Labour force", "Lelaki/Male", [
        figures(THOUSANDS, 10188.5, 399.3, 1282.3), figures("Pulau Pinang", 562.8, 14.2, 75.0),
        figures("W.P. Putrajaya", 28.2, 0.3, 0.5)])


def emp_male() -> pd.DataFrame:
    return age_sheet("Employed persons", "Lelaki/Male", [
        figures(THOUSANDS, 9900.0, 350.0, 1200.0), figures("Pulau Pinang", 549.3, 10.9, 70.1),
        figures("W.P. Putrajaya", 27.9, "-", 0.5)])


# The ten header cells of the 2023 edition's B2.9 / B4.18, Malay then English in one cell.
CERT_HEADERS = [
    "Jumlah\nTotal", "UPSR/ UPSRA atau yang\n setaraf \nUPSR/ UPSRA \nor equivalent",
    "PT3/ PMR/ SRP/ LCE/ SRA atau yang setaraf\nPT3/ PMR/ SRP/ LCE/ SRA or equivalent",
    "SPM atau\n yang setaraf \nSPM or equivalent", "STPM atau\n yang setaraf \nSTPM or equivalent",
    "Sijil\nCertificate", "Diploma", "Ijazah\nDegree", "Tiada sijil\nNo certificate",
    "Tidak berkenaan\nNot applicable",
]
CERT_THOUSANDS = "Jumlah ('000)\nTotal"
CERT_WIDTH = len(CERT_HEADERS) - 1
LF_TITLE = "Table B2.9: Labour force by state, highest certificate obtained and sex, Malaysia, 2023"


def cert_sheet(title: str, sex: str, rows: list[list]) -> pd.DataFrame:
    """A sheet laid out like eStatistik's B2.9 / B4.18: bilingual headers in one cell."""
    return pd.DataFrame(
        [["Jadual"], [title], [None], [sex], ["Negeri State", *CERT_HEADERS]]
        + rows
        + [["Jumlah (%)\nTotal", 100, 100, 100, 100, 100], ["Pulau Pinang", 5.5, 3.8, 5.7, 5.0, 4.0]]
    )


def cert_lf_male() -> pd.DataFrame:
    return cert_sheet(LF_TITLE, "Lelaki/Male", [
        figures(CERT_THOUSANDS, 10188.5, 815.8, 1000.0, 4600.0, width=CERT_WIDTH),
        ["Pulau Pinang", 562.8, 31.2, 60.0, 262.7, 20.0, 12.1, 50.0, 100.6, 9.7, 16.5],
        figures("W.P. Putrajaya", 28.2, "-", 5.0, 10.1, width=CERT_WIDTH)])


def cert_emp_male() -> pd.DataFrame:
    # eStatistik's own B4.18 title has no comma after "state" and spaces around the slash.
    return cert_sheet(
        "Table B4.18: Employed persons by state highest certificate obtained and sex, Malaysia, 2023",
        "Lelaki / Male", [
            figures(CERT_THOUSANDS, 9849.5, 775.3, 990.0, 4500.0, width=CERT_WIDTH),
            ["Pulau Pinang", 549.3, 30.4, 59.0, 256.0, 19.5, 11.9, 49.0, 99.3, 9.4, 14.8],
            figures("W.P. Putrajaya", 28.0, "-", 5.0, 10.0, width=CERT_WIDTH)])


class TestCertificateTab:
    def test_bilingual_headers_map_to_the_specification_names(self):
        df = parse("B2.9M 2023", cert_lf_male(), les.CERTIFICATE)
        penang = df[df["State"] == "Pulau Pinang"]     # as eStatistik names it; renamed per tab on output
        assert dict(zip(penang["Highest certificate obtained"], penang["value"])) == {
            "Total": 562.8, "UPSR/UPSRA or equivalent": 31.2, "PT3/PMR/SRP/LCE/SRA or equivalent": 60.0,
            "SPM or equivalent": 262.7, "STPM or equivalent": 20.0, "Certificate": 12.1, "Diploma": 50.0,
            "Degree": 100.6, "No certificate": 9.7, "Not applicable": 16.5}

    def test_sheets_belong_to_one_tab_only(self):
        assert les.sheet_key("B2.9M 2023", les.AGE) is None
        assert les.sheet_key("B2.3M 2023", les.CERTIFICATE) is None
        assert les.sheet_key("B4.18F 2022", les.CERTIFICATE) == ("Employed", "Female", 2022)

    def test_an_age_table_under_a_certificate_sheet_name_is_refused(self):
        with pytest.raises(ValueError, match="title"):
            parse("B2.9M 2023", lf_male(), les.CERTIFICATE)

    def test_tab_layout_has_no_total_and_derives_unemployed(self):
        long = pd.concat([parse("B2.9M 2023", cert_lf_male(), les.CERTIFICATE),
                          parse("B4.18M 2023", cert_emp_male(), les.CERTIFICATE)])
        out = les.combine(long, les.CERTIFICATE)
        assert list(out.columns) == ["Category", "Highest certificate obtained", "Gender", "State", "Year", "Value"]
        assert "Total" not in set(out["Highest certificate obtained"])
        # The live tabs hold persons, and this tab says "Pulau Pinang" (the age tab says "Penang").
        assert "Penang" not in set(out["State"])
        row = out[(out["State"] == "Pulau Pinang") & (out["Highest certificate obtained"] == "SPM or equivalent")]
        assert dict(zip(row["Category"], row["Value"])) == {"Labour force": 262700, "Employed": 256000, "Unemployed": 6700}
        assert inbox.problems(out, les.CERTIFICATE.spec, this_year=2026) == []

    def test_main_writes_one_csv_per_tab(self, tmp_path):
        longs = {
            "age by sex": pd.concat([parse("B2.3M 2023", lf_male()), parse("B4.3M 2023", emp_male())]),
            "highest certificate by sex": pd.concat([
                parse("B2.9M 2023", cert_lf_male(), les.CERTIFICATE),
                parse("B4.18M 2023", cert_emp_male(), les.CERTIFICATE)]),
        }
        with patch.object(les, "get_drive_id", return_value="root"), \
             patch.object(les, "read_editions", side_effect=lambda root, tab: longs[tab.label]):
            les.main(csv_dir=tmp_path)
        assert {path.name for path in tmp_path.iterdir()} == {"labour_age_by_sex.csv", "labour_certificate_by_sex.csv"}


class TestParseSheet:
    def test_reads_the_thousands_block_only(self):
        df = parse("B2.3M 2023", lf_male())
        assert set(df["State"]) == {"Malaysia", "Pulau Pinang", "W.P. Putrajaya"}
        assert set(df["measure"]) == {"Labour force"} and set(df["Gender"]) == {"Male"}
        assert set(df["Year"]) == {2023}
        penang = df[df["State"] == "Pulau Pinang"]
        assert dict(zip(penang["Age group"], penang["value"])) == {
            "Total": 562.8, "15–19": 14.2, "20–24": 75.0, **dict.fromkeys(AGES[2:-1], 0), "60–64": 473.6}

    def test_title_must_agree_with_the_sheet_name(self):
        with pytest.raises(ValueError, match="title"):
            parse("B4.3M 2023", lf_male())    # B4.3 is Employed, the title says Labour force

    def test_sheet_of_blanks_or_zeros_yields_nothing(self):
        # The 2022 edition's "2020r" sheets are empty or all zero.
        zeros = age_sheet("Labour force", "Lelaki/Male", [figures(THOUSANDS, 0), figures("Pulau Pinang", 0)])
        assert parse("B2.3M 2023", zeros).empty

    def test_unknown_state_is_refused(self):
        bad = age_sheet("Labour force", "Lelaki/Male", [figures(THOUSANDS, 1, 1), figures("Atlantis", 1, 1)])
        with pytest.raises(ValueError, match="Atlantis"):
            parse("B2.3M 2023", bad)

    def test_other_sheets_are_not_ours(self):
        assert les.sheet_key("B2.4U 2023", les.AGE) is None
        assert les.sheet_key("B4.3F 2021r", les.AGE) == ("Employed", "Female", 2021)


class TestCombine:
    def test_three_categories_with_unemployed_by_subtraction(self):
        long = pd.concat([parse("B2.3M 2023", lf_male()), parse("B4.3M 2023", emp_male())])
        out = les.combine(long, les.AGE)
        assert list(out.columns) == list(les.AGE.spec.columns)
        assert set(out["Category"]) == {"Labour force", "Employed", "Unemployed"}
        row = out[(out["State"] == "Penang") & (out["Age group"] == "Total")]
        assert dict(zip(row["Category"], row["Value"])) == {"Labour force": 562800, "Employed": 549300, "Unemployed": 13500}
        assert str(row["Value"].iloc[0]) == "549300"      # whole persons, as the live tab holds them
        # Employed is nil ("-") for Putrajaya 15-19: no unemployed figure can be derived.
        nil = out[(out["State"] == "W.P. Putrajaya") & (out["Age group"] == "15–19") & (out["Category"] == "Unemployed")]
        assert nil["Value"].isna().all()
        assert inbox.problems(out, les.AGE.spec, this_year=2026) == []

    def test_employed_above_labour_force_is_left_out(self, caplog):
        emp = age_sheet("Employed persons", "Lelaki/Male", [
            figures(THOUSANDS, 9900.0, 350.0, 1200.0), figures("Pulau Pinang", 700.0, 10.9, 70.1)])
        long = pd.concat([parse("B2.3M 2023", lf_male()), parse("B4.3M 2023", emp)])
        with caplog.at_level("WARNING"):
            out = les.combine(long, les.AGE)
        assert out[(out["State"] == "Penang") & (out["Age group"] == "Total")].empty
        assert "exceeds" in caplog.text


class TestCombineOneSided:
    def test_keys_with_one_measure_only_are_logged(self, caplog):
        with caplog.at_level("WARNING"):
            out = les.combine(parse("B2.3M 2023", lf_male()), les.AGE)
        assert out.empty and "one measure" in caplog.text


class TestParseSheetRefusals:
    def test_unemployed_title_is_not_employed(self):
        sheet = age_sheet("Unemployed persons", "Lelaki/Male", [figures(THOUSANDS, 5, 1, 1)])
        with pytest.raises(ValueError, match="title"):
            parse("B4.3M 2023", sheet)

    def test_sex_header_must_agree_with_the_sheet_name(self):
        with pytest.raises(ValueError, match="Female"):
            parse("B2.3F 2023", lf_male())

    def test_title_year_must_agree_with_the_sheet_name(self):
        with pytest.raises(ValueError, match="2021"):
            parse("B2.3M 2021", lf_male())

    def test_state_listed_twice_is_refused(self):
        # A percent block whose heading is missing would otherwise be read as thousands.
        twice = age_sheet("Labour force", "Lelaki/Male", [
            figures(THOUSANDS, 10, 4, 6), figures("Pulau Pinang", 5, 2, 3), figures("Pulau Pinang", 50.0, 50.0)])
        with pytest.raises(ValueError, match="twice"):
            parse("B2.3M 2023", twice)

    def test_two_total_columns_are_refused(self):
        sheet = lf_male()
        sheet.iloc[3, 2] = None
        sheet.iloc[4, 2] = "Total"
        with pytest.raises(ValueError, match="header"):
            parse("B2.3M 2023", sheet)

    def test_figures_under_an_unreadable_header_are_refused(self):
        sheet = lf_male()
        sheet.iloc[3, 3] = "20 to 24"
        with pytest.raises(ValueError, match="no age group"):
            parse("B2.3M 2023", sheet)

    def test_spaced_age_header_and_blank_label_rows_are_read(self):
        sheet = lf_male()
        sheet.iloc[3, 3] = "20 - 24"
        sheet.loc[len(sheet)] = ["  ", *[None] * (sheet.shape[1] - 1)]
        df = parse("B2.3M 2023", sheet)
        assert set(df["Age group"]) == set(les.AGE.values)




class TestReadEditions:
    def test_each_edition_supplies_its_own_year_only(self, caplog):
        folders = [{"id": f"y{year}", "name": f"Labour Force Survey {year}", "mimeType": les.FOLDER_MIME}
                   for year in (2021, 2022, 2023)]
        files = {
            "y2022": [{"id": "old", "name": "a.xlsx", "mimeType": "x"}],
            "y2023": [{"id": "new", "name": "b.xlsx", "mimeType": "x"}, {"id": "pdf", "name": "report.pdf", "mimeType": "x"}],
        }
        # A revised 2022 sheet in the 2023 edition: part filled, so never trusted.
        revised = age_sheet("Labour force", "Lelaki/Male", [
            figures(THOUSANDS, 10000.0, 399.3, 1282.3), figures("Pulau Pinang", 0)], year_line="2022r - 2023")
        books = {"new": {"B2.3M 2023": lf_male(), "B2.3M 2022r": revised, "B2.9M 2023": cert_lf_male()}}
        with patch.object(les, "list_drive_folder", side_effect=lambda fid: folders if fid == "root" else files[fid]), \
             patch.object(les, "_read_workbook", side_effect=lambda fid: books[fid]) as read, \
             caplog.at_level("INFO"):
            long = les.read_editions("root", les.AGE, editions=2)
        # 2021 is outside the two newest editions, the pdf is skipped, and 2022 is
        # left as it is live (Hajar, 17 December 2026): its workbook is never opened.
        assert {call.args[0] for call in read.call_args_list} == {"new"}
        penang = long[(long["State"] == "Pulau Pinang") & (long["Age group"] == "Total")]
        assert dict(zip(penang["Year"], penang["value"])) == {2023: 562.8}
        assert "B2.3M 2022r" in caplog.text and "2022" in caplog.text and "live" in caplog.text
        assert "Highest certificate obtained" not in long.columns      # the certificate sheet is another tab's

    def test_year_folders_with_no_workbook_yet_are_skipped(self, caplog):
        # 2024 and 2025 are created ahead of the files: the newest edition that
        # holds a workbook (2023) must still be read, and the wait is logged.
        folders = [{"id": f"y{year}", "name": f"Labour Force Survey {year}", "mimeType": les.FOLDER_MIME}
                   for year in (2023, 2024, 2025)]
        files = {
            "y2023": [{"id": "new", "name": "b.xlsx", "mimeType": "x"}],
            "y2024": [],
            "y2025": [{"id": "pdf", "name": "notes.pdf", "mimeType": "x"}, {"id": "lock", "name": "~$b.xlsx", "mimeType": "x"}],
        }
        with patch.object(les, "list_drive_folder", side_effect=lambda fid: folders if fid == "root" else files[fid]), \
             patch.object(les, "_read_workbook", return_value={"B2.3M 2023": lf_male()}), \
             caplog.at_level("INFO"):
            long = les.read_editions("root", les.AGE, editions=2)
        assert set(long["Year"]) == {2023}
        assert "2024" in caplog.text and "2025" in caplog.text and "no workbook" in caplog.text

    def test_newest_folders_with_workbooks_are_picked_oldest_first(self):
        folders = [{"id": f"y{year}", "name": f"Labour Force Survey {year}", "mimeType": les.FOLDER_MIME}
                   for year in (2022, 2023, 2024, 2025)]
        book = [{"id": "b", "name": "b.xlsx", "mimeType": "x"}]
        files = {"y2022": book, "y2023": book, "y2024": [], "y2025": book}
        with patch.object(les, "list_drive_folder", side_effect=lambda fid: folders if fid == "root" else files[fid]) as listed:
            assert les._edition_folders("root", 2) == [(2023, "y2023"), (2025, "y2025")]
        assert "y2022" not in {call.args[0] for call in listed.call_args_list}     # stops once two are found

    def test_every_year_folder_empty_is_refused(self):
        folders = [{"id": "y2024", "name": "Labour Force Survey 2024", "mimeType": les.FOLDER_MIME}]
        with patch.object(les, "list_drive_folder", side_effect=lambda fid: folders if fid == "root" else []), \
             pytest.raises(les.InboxError, match="no age by sex sheets"):
            les.read_editions("root", les.AGE)

    def test_an_edition_with_no_sheet_for_the_tab_is_reported(self, caplog):
        # The 2024 folder holds only the certificate workbook: the age tab must say so.
        folders = [{"id": f"y{year}", "name": f"Labour Force Survey {year}", "mimeType": les.FOLDER_MIME}
                   for year in (2023, 2024)]
        files = {"y2023": [{"id": "new", "name": "b.xlsx", "mimeType": "x"}],
                 "y2024": [{"id": "cert", "name": "c.xlsx", "mimeType": "x"}]}
        books = {"new": {"B2.3M 2023": lf_male()}, "cert": {"B2.9M 2024": cert_lf_male()}}
        with patch.object(les, "list_drive_folder", side_effect=lambda fid: folders if fid == "root" else files[fid]), \
             patch.object(les, "_read_workbook", side_effect=lambda fid: books[fid]), caplog.at_level("WARNING"):
            long = les.read_editions("root", les.AGE, editions=2)
        assert set(long["Year"]) == {2023}
        assert "2024" in caplog.text and "no age by sex sheets" in caplog.text

    def test_two_folders_for_one_year_are_refused(self):
        folders = [{"id": str(n), "name": name, "mimeType": les.FOLDER_MIME}
                   for n, name in enumerate(["Labour Force Survey 2023", "Old Labour Force Survey 2023"])]
        with patch.object(les, "list_drive_folder", return_value=folders), pytest.raises(les.InboxError, match="2023"):
            les.read_editions("root", les.AGE)


class TestGuards:
    """A sheet that would leave live rows stale or wrong is refused, never part written."""

    def test_a_missing_certificate_column_is_refused(self):
        sheet = cert_lf_male().drop(columns=7)          # no Diploma column
        with pytest.raises(ValueError, match="Diploma"):
            parse("B2.9M 2023", sheet, les.CERTIFICATE)

    def test_parts_that_do_not_add_up_to_the_total_are_refused(self):
        sheet = cert_lf_male()
        sheet.iloc[6, 4] = 162.7                        # Penang SPM, 100 short
        with pytest.raises(ValueError, match="Pulau Pinang"):
            parse("B2.9M 2023", sheet, les.CERTIFICATE)

    def test_figures_below_the_first_row_under_an_unknown_header_are_refused(self):
        sheet = cert_lf_male()
        sheet[11] = [None] * 4 + ["Mystery", None, 7.7] + [None] * (len(sheet) - 7)
        with pytest.raises(ValueError, match="column 12"):
            parse("B2.9M 2023", sheet, les.CERTIFICATE)

    @pytest.mark.parametrize("title", [
        "Table B2.10: Labour force by state, highest certificate obtained, stratum and sex, Malaysia, 2023",
        "Table B2.3: Labour force by state, age group, highest certificate obtained and sex, Malaysia, 2023",
        "Table B2.9: Labour force by ethnic group, highest certificate obtained and sex, Malaysia, 2023",
        "Table B2.9 (2023 edition): Labour force by state, highest certificate obtained and sex, Malaysia, 2022",
    ])
    def test_another_tables_title_is_refused(self, title):
        sheet = cert_lf_male()
        sheet.iloc[1, 0] = title
        with pytest.raises(ValueError, match="title"):
            parse("B2.9M 2023", sheet, les.CERTIFICATE)

    def test_2022_is_left_as_live_for_the_certificate_tab_too(self):
        folders = [{"id": "y2022", "name": "Labour Force Survey 2022", "mimeType": les.FOLDER_MIME}]
        files = [{"id": "old", "name": "a.xlsx", "mimeType": "x"}]
        with patch.object(les, "list_drive_folder", side_effect=lambda fid: folders if fid == "root" else files), \
             patch.object(les, "_read_workbook") as read, pytest.raises(les.InboxError, match="2022"):
            les.read_editions("root", les.CERTIFICATE)
        read.assert_not_called()

    def test_no_tab_is_written_when_one_live_header_is_wrong(self):
        frames = {tab.label: pd.DataFrame(columns=list(tab.columns)) for tab in les.TABS}
        live = {"age-id": pd.DataFrame(columns=list(les.AGE.columns)), "cert-id": pd.DataFrame({"Wrong": [1]})}
        with patch.object(les, "transform", side_effect=lambda tab: frames[tab.label]), \
             patch.object(les, "get_sheet_id", side_effect=lambda registry, key: {"age": "age-id"}.get(key, "cert-id")), \
             patch.object(les, "read_google_sheet", side_effect=lambda sheet_id, tab: live[sheet_id]), \
             patch.object(les, "upsert_rows_to_sheet") as upsert, pytest.raises(les.InboxError, match="certificate"):
            les.main()
        upsert.assert_not_called()
