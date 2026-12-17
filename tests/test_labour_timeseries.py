"""Tests for the Labour Force transform fed by the DOSM Time Series workbooks."""

import pandas as pd
import pytest

from pipeline import inbox
from pipeline.transforms import labour_timeseries as lts

NAN = float("nan")


def strata_sheet(title: str, header: list, rows: list[list]) -> pd.DataFrame:
    """A sheet laid out like DOSM's: blank first column, title, header, years, note."""
    width = len(header) + 2

    def pad(cells: list) -> list:
        return [None] + cells + [None] * (width - 1 - len(cells))

    return pd.DataFrame(
        [pad(["Jadual 4: Tenaga buruh"]), pad([title]), pad([]),
         pad(["Tahun Year", "('000)"]), pad([None] + header)]
        + [pad(row) for row in rows]
        + [pad([]), pad(["Nota : Note :"]), pad(["1. Statistik Survei Tenaga Buruh"])]
    )


EDUCATION = ["Jumlah Total", "No formal education", "Primary", "Secondary", "Tertiary"]


def education_book(measure: str, penang_rows: list[list]) -> dict[str, pd.DataFrame]:
    title = f"Table 6: {measure} by educational attainment, Pulau Pinang, 1982–2025"
    return {
        "P.PINANG": strata_sheet(title, EDUCATION, penang_rows),
        "W.P. LABUAN ": strata_sheet(title, EDUCATION, [[2024, 50, 1, 9, 30, 10]]),
    }


class TestParseStrataWorkbook:
    def test_reads_measure_strata_state_and_names(self):
        df = lts.parse_strata_workbook(
            education_book("Labour force", [[1982, 396, 50, 150, 180, 16], [1983, 421, 48, 160, 195, 18]])
        )
        assert set(df["measure"]) == {"labour_force"}
        assert set(df["strata"]) == {"educational attainment"}
        assert set(df["state"]) == {"P.PINANG", "LABUAN"}
        penang_1983 = df[(df["state"] == "P.PINANG") & (df["year"] == 1983)]
        assert dict(zip(penang_1983["name"], penang_1983["value"])) == {
            "Total": 421, "No formal education": 48, "Primary": 160, "Secondary": 195, "Tertiary": 18,
        }

    def test_employed_title_and_minus_sign_as_blank(self):
        df = lts.parse_strata_workbook(education_book("Employed persons", [[1982, 380, "\u2212", 140, 175, 15]]))
        assert set(df["measure"]) == {"employed_persons"}
        blank = df[(df["state"] == "P.PINANG") & (df["name"] == "No formal education")]["value"]
        assert blank.isna().all()

    def test_year_with_footnote_mark_and_note_rows_ignored(self):
        df = lts.parse_strata_workbook(education_book("Labour force", [["2020b", 400, 1, 2, 3, 4]]))
        assert sorted(set(df[df["state"] == "P.PINANG"]["year"])) == [2020]

    def test_moved_column_is_refused(self):
        shuffled = ["Jumlah Total", "Primary", "No formal education", "Secondary", "Tertiary"]
        title = "Table 6: Labour force by educational attainment, Johor, 1982–2025"
        with pytest.raises(ValueError, match="No formal education"):
            lts.parse_strata_workbook({"JOHOR": strata_sheet(title, shuffled, [[1982, 1, 2, 3, 4, 5]])})

    def test_extra_column_is_refused(self):
        title = "Table 6: Labour force by educational attainment, Johor, 1982–2025"
        with pytest.raises(ValueError, match="column"):
            lts.parse_strata_workbook(
                {"JOHOR": strata_sheet(title, EDUCATION + ["New"], [[1982, 1, 2, 3, 4, 5, 6]])}
            )

    def test_sheet_missing_a_spec_column_keeps_the_rest_by_header(self):
        # W.P. Putrajaya's certificate sheet has no "Religious certificate" column.
        title = "Table 6: Labour force by educational attainment, Putrajaya, 2011–2025"
        header = ["Jumlah Total", "Tiada pendidikan rasmi No formal education", "Menengah Secondary", "Tertiari Tertiary"]
        df = lts.parse_strata_workbook({"W.P.PUTRAJAYA": strata_sheet(title, header, [[2011, 41.4, 0.9, 12.1, 28.4]])})
        assert dict(zip(df["name"], df["value"])) == {
            "Total": 41.4, "No formal education": 0.9, "Secondary": 12.1, "Tertiary": 28.4,
        }

    def test_stray_cells_outside_the_table_are_ignored(self):
        sheet = education_book("Labour force", [[1982, 396, 50, 150, 180, 16]])["P.PINANG"]
        sheet = sheet.assign(**{"stray": None, "first": None})
        sheet = sheet[["first", *sheet.columns[:-2], "stray"]].copy()
        sheet.iloc[6, 0] = "x"      # a cell left of the year column
        sheet.iloc[5, -1] = 999     # a headerless cell right of the table
        df = lts.parse_strata_workbook({"P.PINANG": sheet.set_axis(range(sheet.shape[1]), axis=1)})
        assert len(df) == 5 and 999 not in set(df["value"])

    def test_blank_row_with_a_year_label_is_dropped(self):
        df = lts.parse_strata_workbook(
            education_book("Labour force", [[2019, 396, 50, 150, 180, 16], [2020, None, None, None, None, None]])
        )
        assert sorted(set(df[df["state"] == "P.PINANG"]["year"])) == [2019]

    def test_year_repeated_in_a_sheet_is_left_out_not_guessed(self, caplog):
        # DOSM's 2025 release labels two different Labuan rows "2020".
        rows = [[2019, 396, 50, 150, 180, 16], [2020, 32.6, 1, 2, 3, 4], [2020, 42.6, 1, 2, 3, 4]]
        with caplog.at_level("WARNING"):
            df = lts.parse_strata_workbook(education_book("Labour force", rows))
        assert sorted(set(df[df["state"] == "P.PINANG"]["year"])) == [2019]
        assert "2020" in caplog.text and "P.PINANG" in caplog.text

    def test_year_out_of_sequence_is_left_out(self, caplog):
        # A 1995 row mislabelled 2026 would otherwise be published as 2026.
        rows = [[1993, 18.4, 1, 2, 3, 4], [2026, 32.6, 1, 2, 3, 4], [1996, 39.4, 1, 2, 3, 4], [1997, 35.9, 1, 2, 3, 4]]
        with caplog.at_level("WARNING"):
            df = lts.parse_strata_workbook(education_book("Labour force", rows))
        years = set(df[df["state"] == "P.PINANG"]["year"])
        assert 2026 not in years and {1993, 1997} <= years
        assert "2026" in caplog.text

    def test_header_matching_several_names_takes_the_most_specific(self):
        title = "Table 5: Labour force by ethnic group, Pulau Pinang, 1982–2025"
        header = ["Warganegara Malaysia Malaysian citizens Jumlah Total", "Bumiputera", "Cina Chinese"]
        df = lts.parse_strata_workbook({"P.PINANG": strata_sheet(title, header, [[2025, 836.6, 400, 300]])})
        assert dict(zip(df["name"], df["value"])) == {
            "Total Malaysian citizens": 836.6, "Bumiputera": 400, "Chinese": 300,
        }

    def test_headerless_column_with_figures_inside_the_table_is_refused(self):
        sheet = education_book("Labour force", [[1982, 396, 50, 150, 180, 16]])["P.PINANG"].copy()
        sheet.iloc[4, 3] = None     # blank the header of "No formal education"
        with pytest.raises(ValueError, match="no header"):
            lts.parse_strata_workbook({"P.PINANG": sheet})

    def test_text_in_a_value_cell_is_refused(self):
        with pytest.raises(ValueError):
            lts.parse_strata_workbook(education_book("Labour force", [[1982, "n.a.", 1, 2, 3, 4]]))


class TestCombine:
    def test_unemployed_is_labour_force_minus_employed(self):
        long = pd.concat([
            lts.parse_strata_workbook(education_book("Labour force", [[1982, 396.0, 50, 150, 180, 16]])),
            lts.parse_strata_workbook(education_book("Employed persons", [[1982, 382.3, "-", 140, 175, 15]])),
        ])
        out = lts.combine(long)
        assert list(out.columns) == list(lts.DEMOGRAPHICS_SPEC.columns)
        total = out[(out["state"] == "P.PINANG") & (out["name"] == "Total")].iloc[0]
        assert (total["labour_force"], total["employed_persons"], total["unemployed_persons"]) == (396.0, 382.3, 13.7)
        blank = out[(out["state"] == "P.PINANG") & (out["name"] == "No formal education")].iloc[0]
        assert pd.isna(blank["unemployed_persons"])
        assert inbox.problems(out, lts.DEMOGRAPHICS_SPEC, this_year=2026) == []

    def test_employed_above_labour_force_is_left_out(self, caplog):
        # DOSM's 2025 release: W.P. Putrajaya, ethnic group, 2023 (84.4 against 58.6).
        long = pd.concat([
            lts.parse_strata_workbook(education_book("Labour force", [[2023, 58.6, 5.7, 10, 30, 12.9]])),
            lts.parse_strata_workbook(education_book("Employed persons", [[2023, 84.4, 5.761, 10, 29, 12]])),
        ])
        with caplog.at_level("WARNING"):
            out = lts.combine(long)
        penang = out[out["state"] == "P.PINANG"]
        assert "Total" not in set(penang["name"])
        # 5.761 against 5.7 is the source's own rounding, not an error.
        assert "No formal education" in set(penang["name"])
        assert "exceeds" in caplog.text

    def test_key_present_in_only_one_measure_is_left_out(self):
        long = pd.concat([
            lts.parse_strata_workbook(education_book("Labour force", [[1982, 396.0, 50, 150, 180, 16]])),
            lts.parse_strata_workbook(education_book(
                "Employed persons", [[1982, 382.3, 45, 140, 175, 15], [1983, 390, 45, 140, 175, 15]])),
        ])
        assert set(lts.combine(long)["year"]) == {1982, 2024}

    def test_missing_measure_is_refused(self):
        only_lf = lts.parse_strata_workbook(education_book("Labour force", [[1982, 396, 50, 150, 180, 16]]))
        with pytest.raises(ValueError, match="employed_persons"):
            lts.combine(only_lf)


def principal_sheet(sex: str, rows: list[list]) -> pd.DataFrame:
    def pad(cells: list) -> list:
        return [None] + cells + [None] * (7 - len(cells))

    return pd.DataFrame(
        [pad(["Table 2: Principal statistics of labour force by sex, Pulau Pinang"]), pad([sex]),
         pad(["Tahun Year", "('000)", None, None, None, "(%)"]),
         pad([None, "Tenaga buruh", "Bekerja", "Penganggur", "Luar tenaga buruh", "Kadar", "Kadar"]),
         pad([None, "Labour force", "Employed", "Unemployed", "Outside labour force",
              "Labour force participation rate", "Unemployment rate"])]
        + [pad(row) for row in rows] + [pad(["Nota : Note :"])]
    )


class TestParsePrincipal:
    def test_four_categories_by_sex_including_outside_labour_force(self):
        df = lts.parse_principal({
            "P.PINANG(M)": principal_sheet("Lelaki/Male", [[1982, 261.1, 253.116, 7.984, 45.507, 85.2, 3.1]]),
            "P.PINANG(F)": principal_sheet("Perempuan/Female", [[1982, 134.9, 129.2, 5.7, 150.0, 47.3, 4.2]]),
            "JOHOR(M)": principal_sheet("Lelaki/Male", [[1982, 1, 1, 0, 1, 1, 1]]),
        })
        assert list(df.columns) == ["Category", "Gender", "Year", "Value"]
        assert set(df["Category"]) == {"Labour force", "Employed", "Unemployed", "Outside labour force"}
        assert len(df) == 8
        male = df[df["Gender"] == "Male"]
        assert dict(zip(male["Category"], male["Value"])) == {
            "Labour force": 261100, "Employed": 253116, "Unemployed": 7984, "Outside labour force": 45507,
        }
        assert inbox.problems(df, lts.PRINCIPAL_SPEC, this_year=2026) == []

    def test_missing_penang_sheet_is_refused(self):
        with pytest.raises(ValueError, match="P.PINANG"):
            lts.parse_principal({"JOHOR(M)": principal_sheet("Lelaki/Male", [[1982, 1, 1, 0, 1, 1, 1]])})


class TestFindLinks:
    PAGE = """
    <tr><td>4.</td><td>Labour force by age group and sex, Malaysia/states</td>
      <td><a href="/admin/x/contentdoc_excel_9.xlsx"></a></td></tr>
    <tr><td>9.</td><td>Labour force by age group, Malaysia/states, 1982 - 2025</td>
      <td><a href="/admin/x/contentdoc_pdf_1.pdf"></a><a href="/admin/x/contentdoc_excel_1.xlsx"></a></td></tr>
    <tr><td>1.</td><td>Employed persons by age group,
        Malaysia/states, 1982 - 2026</td><td><a href="/admin/x/contentdoc_excel_2.xlsx"></a></td></tr>
    <tr><td>5.</td><td>Employed persons by industry, Malaysia/states</td>
      <td><a href="/admin/x/contentdoc_excel_3.xlsx"></a></td></tr>
    """

    def test_links_are_found_by_title_not_by_file_name_or_year(self):
        links = lts.find_links(self.PAGE, ["Labour force by age group", "Employed persons by age group"])
        assert links == {
            "Labour force by age group": "https://www.dosm.gov.my/admin/x/contentdoc_excel_1.xlsx",
            "Employed persons by age group": "https://www.dosm.gov.my/admin/x/contentdoc_excel_2.xlsx",
        }

    def test_missing_title_is_refused(self):
        with pytest.raises(ValueError, match="marital"):
            lts.find_links(self.PAGE, ["Labour force by marital status"])


class TestMatchesTheLiveTabs:
    """Found by comparing with the live tabs on 17 December 2026."""

    def test_strata_tab_spells_pt3_as_the_live_tab_does(self):
        # The live tab has a stray space; any other spelling would add rows instead of replacing them.
        names = lts.DEMOGRAPHICS_SPEC.categories["name"]
        assert "PT3/PMR/SRP/LCE/ SRA or equivalent" in names
        assert "PT3/PMR/SRP/LCE/SRA or equivalent" not in names

    def test_to_persons_gives_whole_numbers_and_keeps_blanks(self):
        out = lts.to_persons(pd.Series([272.003, 0.3, float("nan")]))
        assert out.tolist()[:2] == [272003, 300] and pd.isna(out[2])
        assert [str(value) for value in out[:2]] == ["272003", "300"]     # the text the Sheet receives
