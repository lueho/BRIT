from django.test import TestCase

from ..bibtex import (
    BibtexArticleParseError,
    parse_bibtex_article_entries,
    parse_bibtex_article_entry,
)


class ParseBibtexArticleEntryTestCase(TestCase):
    def test_parses_supported_article_fields(self):
        entry = """
        @article{Lovelace1843,
            author = {Lovelace, Ada and Hopper, Grace},
            title = {Notes on the Analytical Engine},
            journal = {Scientific Memoirs},
            year = {1843},
            volume = {3},
            issue = {4},
            pages = {666--699},
            month = {Dec},
            doi = {10.1000/test-doi},
            url = {https://example.com/article},
            abstract = {Annotated translation.}
        }
        """

        parsed = parse_bibtex_article_entry(entry)

        self.assertEqual(parsed["entry_type"], "article")
        self.assertEqual(parsed["citation_key"], "Lovelace1843")
        self.assertEqual(parsed["title"], "Notes on the Analytical Engine")
        self.assertEqual(parsed["journal"], "Scientific Memoirs")
        self.assertEqual(parsed["year"], 1843)
        self.assertEqual(parsed["volume"], "3")
        self.assertEqual(parsed["number"], "4")
        self.assertEqual(parsed["pages"], "666--699")
        self.assertEqual(parsed["month"], "dec")
        self.assertEqual(parsed["doi"], "10.1000/test-doi")
        self.assertEqual(parsed["url"], "https://example.com/article")
        self.assertEqual(parsed["abstract"], "Annotated translation.")
        self.assertEqual(
            parsed["authors"],
            [
                {"first_names": "Ada", "last_names": "Lovelace", "suffix": ""},
                {"first_names": "Grace", "last_names": "Hopper", "suffix": ""},
            ],
        )

    def test_parses_article_number_field(self):
        entry = """
        @Article{molecules25092165,
        AUTHOR = {Hagel, Sebastian and Saake, Bodo},
        TITLE = {Fractionation of Waste MDF by Steam Refining},
        JOURNAL = {Molecules},
        VOLUME = {25},
        YEAR = {2020},
        NUMBER = {9},
        EID = {2165},
        URL = {https://www.mdpi.com/1420-3049/25/9/2165},
        PubMedID = {32380784},
        ISSN = {1420-3049},
        ABSTRACT = {In view ... in MDF fractionation.},
        DOI = {10.3390/molecules25092165}
        }
        """

        parsed = parse_bibtex_article_entry(entry)

        self.assertEqual(parsed["citation_key"], "molecules25092165")
        self.assertEqual(parsed["journal"], "Molecules")
        self.assertEqual(parsed["volume"], "25")
        self.assertEqual(parsed["number"], "9")
        self.assertEqual(parsed["eid"], "2165")
        self.assertIsNone(parsed["pages"])
        self.assertEqual(parsed["doi"], "10.3390/molecules25092165")
        self.assertEqual(
            parsed["authors"],
            [
                {"first_names": "Sebastian", "last_names": "Hagel", "suffix": ""},
                {"first_names": "Bodo", "last_names": "Saake", "suffix": ""},
            ],
        )

    def test_parses_literal_quote_inside_braced_value(self):
        entry = r"""@article{example,
            title={A {12"} ruler}, journal="A \"quoted\" journal", year=2020,
            author={{The 12" Ruler Society} and Lovelace, Ada}
        }"""

        parsed = parse_bibtex_article_entry(entry)

        self.assertEqual(parsed["title"], 'A 12" ruler')
        self.assertEqual(parsed["journal"], 'A "quoted" journal')
        self.assertEqual(
            parsed["authors"][0]["organization_name"], 'The 12" Ruler Society'
        )
        self.assertEqual(parsed["authors"][1]["last_names"], "Lovelace")

    def test_parses_authors_after_literal_quote_in_braced_author_list(self):
        entry = """@article{example,
            title={Notes}, journal={Memoirs}, year=2020,
            author={Lovelace, Ada "A and Hopper, Grace}
        }"""

        parsed = parse_bibtex_article_entry(entry)

        self.assertEqual(
            [
                (author["first_names"], author["last_names"])
                for author in parsed["authors"]
            ],
            [('Ada "A', "Lovelace"), ("Grace", "Hopper")],
        )

    def test_parses_concatenated_values(self):
        entry = """@article{example,
            title="Issue #" # 42
                # {} # { of } # "{A 12" Study}",
            journal={Scientific Memoirs}, year=20 # 20, month=jan # ""
        }"""

        parsed = parse_bibtex_article_entry(entry)

        self.assertEqual(parsed["title"], 'Issue #42 of A 12" Study')
        self.assertEqual(parsed["year"], 2020)
        self.assertEqual(parsed["month"], "jan")

    def test_parses_parenthesis_delimited_entry_alongside_brace_delimited_entry(self):
        entries = """@article(first,
            title={A closing ) parenthesis}, journal="A closing ) parenthesis", year=2020
        )
        @article{second, title={Another article}, journal={Memoirs}, year=2021}"""

        parsed = parse_bibtex_article_entries(entries)

        self.assertEqual(
            [entry["citation_key"] for entry in parsed], ["first", "second"]
        )
        self.assertEqual(parsed[0]["title"], "A closing ) parenthesis")
        self.assertEqual(parsed[0]["journal"], "A closing ) parenthesis")

    def test_rejects_missing_concatenation_part(self):
        for title in ('# "Notes"', '"Notes" #', '"Notes" # # "More"'):
            with self.subTest(title=title), self.assertRaises(BibtexArticleParseError):
                parse_bibtex_article_entry(
                    f"@article{{example, title={title}, journal={{Memoirs}}, year=2020}}"
                )

    def test_rejects_field_assignment_after_concatenation_operator(self):
        entry = """@article{example,
            title={Notes}, journal={Memoirs}, year=2020,
            abstract="Summary" #
            volume = 42
        }"""

        with self.assertRaisesMessage(
            BibtexArticleParseError, "Missing BibTeX value after '#'."
        ):
            parse_bibtex_article_entry(entry)

    def test_rejects_mismatched_entry_delimiters(self):
        for opener, closer in [("(", "}"), ("{", ")")]:
            with (
                self.subTest(opener=opener),
                self.assertRaises(BibtexArticleParseError),
            ):
                parse_bibtex_article_entry(
                    f"@article{opener}example, title={{Notes}}, journal={{Memoirs}}, "
                    f"year=2020{closer}"
                )

    def test_rejects_non_article_entries(self):
        with self.assertRaisesMessage(
            BibtexArticleParseError,
            "Only BibTeX @article entries are supported.",
        ):
            parse_bibtex_article_entry(
                "@book{Lovelace1843, title={Notes}, year={1843}}"
            )
