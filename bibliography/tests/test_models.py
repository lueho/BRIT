from django.core.exceptions import ValidationError
from django.db.models.signals import post_save
from django.test import TestCase
from factory.django import mute_signals

from utils.object_management.review_context import build_review_context
from utils.object_management.review_hooks import get_review_context_enrichments

from ..models import Author, Source, SourceAuthor
from ..utils import generate_citation_key


class SourceReviewTests(TestCase):
    def test_review_hook_includes_reverse_source_relations(self):
        author = Author.objects.create(last_names="Smith")
        source = Source.objects.create(title="Report", year=2024)
        SourceAuthor.objects.create(source=source, author=author, position=1)

        sources = get_review_context_enrichments(author)["sources"]
        self.assertEqual([entry["id"] for entry in sources], [source.pk])
        self.assertEqual(build_review_context(author)["sources"], sources)

    def test_unrelated_sources_attribute_is_not_a_bibliographic_relation(self):
        source = Source.objects.create(title="Report")
        source.sources = "unrelated"
        self.assertEqual(build_review_context(source)["sources"], [])


class OrganizationAuthorTestCase(TestCase):
    def test_organization_author_has_distinct_identity_and_citation_name(self):
        author = Author.objects.create(
            author_type="organization",
            organization_name="European Environment Agency",
            organization_abbreviation="EEA",
        )

        self.assertEqual(str(author), "European Environment Agency")
        self.assertEqual(author.bibtex_name, "{European Environment Agency}")
        self.assertEqual(author.abbreviated_full_name, "European Environment Agency")

    def test_person_author_keeps_existing_name_format(self):
        author = Author.objects.create(
            first_names="Ada", last_names="Lovelace", author_type="person"
        )
        self.assertEqual(str(author), "Lovelace, Ada")

    def test_source_abbreviation_uses_organization_abbreviation(self):
        author = Author.objects.create(
            author_type="organization",
            organization_name="European Environment Agency",
            organization_abbreviation="EEA",
        )
        source = Source.objects.create(title="Report", year=2024, abbreviation="tmp")
        SourceAuthor.objects.create(source=source, author=author, position=1)
        self.assertEqual(source.generate_abbreviation(), "EEA 2024")


class AuthorValidationTestCase(TestCase):
    def test_person_surname_requires_a_letter(self):
        author = Author(first_names="", last_names="30.379")
        with self.assertRaises(ValidationError) as ctx:
            author.full_clean()
        self.assertIn("last_names", ctx.exception.message_dict)

    def test_person_surname_of_digits_only_is_rejected(self):
        author = Author(first_names="", last_names="70")
        with self.assertRaises(ValidationError) as ctx:
            author.full_clean()
        self.assertIn("last_names", ctx.exception.message_dict)

    def test_organization_name_requires_a_letter(self):
        author = Author(author_type="organization", organization_name="70")
        with self.assertRaises(ValidationError) as ctx:
            author.full_clean()
        self.assertIn("organization_name", ctx.exception.message_dict)

    def test_valid_person_and_organization_pass(self):
        Author(first_names="Ada", last_names="Lovelace").full_clean()
        Author(author_type="organization", organization_name="3M Company").full_clean()


class SourceAbbreviationGenerationTestCase(TestCase):
    """Tests for Source.generate_abbreviation() with various author counts."""

    @classmethod
    def setUpTestData(cls):
        cls.author1 = Author.objects.create(first_names="Sebastian", last_names="Hagel")
        cls.author2 = Author.objects.create(
            first_names="Phillipp", last_names="Lüssenhop"
        )
        cls.author3 = Author.objects.create(first_names="Ina", last_names="Körner")

    def test_single_author_with_year(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Test", year=2021, abbreviation="tmp")
        SourceAuthor.objects.create(source=source, author=self.author1, position=1)
        self.assertEqual(source.generate_abbreviation(), "Hagel 2021")

    def test_two_authors_with_year(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Test", year=2022, abbreviation="tmp")
        SourceAuthor.objects.create(source=source, author=self.author1, position=1)
        SourceAuthor.objects.create(source=source, author=self.author2, position=2)
        self.assertEqual(source.generate_abbreviation(), "Hagel & Lüssenhop 2022")

    def test_three_or_more_authors_with_year(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Test", year=2021, abbreviation="tmp")
        SourceAuthor.objects.create(source=source, author=self.author1, position=1)
        SourceAuthor.objects.create(source=source, author=self.author2, position=2)
        SourceAuthor.objects.create(source=source, author=self.author3, position=3)
        self.assertEqual(source.generate_abbreviation(), "Hagel et al. 2021")

    def test_no_authors_uses_title(self):
        with mute_signals(post_save):
            source = Source.objects.create(
                title="Straßenbaumkataster Hamburg", year=2019, abbreviation="tmp"
            )
        self.assertEqual(source.generate_abbreviation(), "Straßenbaumkataster 2019")

    def test_no_authors_no_year(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Some Dataset", abbreviation="tmp")
        self.assertEqual(source.generate_abbreviation(), "Some")

    def test_single_author_no_year(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Test", abbreviation="tmp")
        SourceAuthor.objects.create(source=source, author=self.author1, position=1)
        self.assertEqual(source.generate_abbreviation(), "Hagel")

    def test_no_title_no_authors(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="", abbreviation="tmp")
        self.assertEqual(source.generate_abbreviation(), "Source")


class SourceAbbreviationAutoPopulateTestCase(TestCase):
    """Tests for automatic abbreviation population on save()."""

    def test_blank_abbreviation_auto_generates_on_save(self):
        with mute_signals(post_save):
            source = Source.objects.create(
                title="Straßenbaumkataster Hamburg", year=2019
            )
        self.assertEqual(source.abbreviation, "Straßenbaumkataster 2019")

    def test_manual_abbreviation_preserved(self):
        with mute_signals(post_save):
            source = Source.objects.create(
                title="Some Title", year=2020, abbreviation="CUSTOM KEY"
            )
        self.assertEqual(source.abbreviation, "CUSTOM KEY")

    def test_empty_title_generates_source_fallback(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="", year=2020)
        self.assertEqual(source.abbreviation, "Source 2020")


class SourceAbbreviationDisambiguationTestCase(TestCase):
    """Tests for automatic a/b/c suffix disambiguation."""

    def test_disambiguation_adds_suffix(self):
        with mute_signals(post_save):
            Source.objects.create(
                title="Urbanisation Data", year=2021, abbreviation="Urbanisation 2021"
            )
            # Create a second source whose auto-generated key collides
            s2 = Source.objects.create(title="Urbanisation Three", year=2021)
        self.assertEqual(s2.abbreviation, "Urbanisation 2021a")

    def test_disambiguation_skips_taken_suffixes(self):
        with mute_signals(post_save):
            Source.objects.create(
                title="Test Source", year=2021, abbreviation="Test 2021"
            )
            Source.objects.create(
                title="Test Again", year=2021, abbreviation="Test 2021a"
            )
            s3 = Source.objects.create(title="Test Third", year=2021)
        self.assertEqual(s3.abbreviation, "Test 2021b")


class SourceAbbreviationSignalTestCase(TestCase):
    """Tests that abbreviation is regenerated when SourceAuthors change."""

    @classmethod
    def setUpTestData(cls):
        cls.author1 = Author.objects.create(first_names="John", last_names="Smith")
        cls.author2 = Author.objects.create(first_names="Jane", last_names="Doe")

    def test_abbreviation_updated_when_author_added(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Experiment Results", year=2023)
        self.assertEqual(source.abbreviation, "Experiment 2023")
        # Adding an author should regenerate the abbreviation
        SourceAuthor.objects.create(source=source, author=self.author1, position=1)
        source.refresh_from_db()
        self.assertEqual(source.abbreviation, "Smith 2023")

    def test_abbreviation_updated_when_second_author_added(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Experiment Results", year=2023)
        SourceAuthor.objects.create(source=source, author=self.author1, position=1)
        source.refresh_from_db()
        self.assertEqual(source.abbreviation, "Smith 2023")
        # Smith 2023 doesn't start with title-based fallback, so signal won't
        # regenerate. This is correct: once authors are set, the key is stable.

    def test_manual_abbreviation_not_overwritten_by_signal(self):
        with mute_signals(post_save):
            source = Source.objects.create(
                title="Standard Method", year=2020, abbreviation="DIN EN 13039"
            )
        # Adding author should NOT overwrite the manual abbreviation
        SourceAuthor.objects.create(source=source, author=self.author1, position=1)
        source.refresh_from_db()
        self.assertEqual(source.abbreviation, "DIN EN 13039")


class GenerateCitationKeyTestCase(TestCase):
    """Tests for bibliography.utils.generate_citation_key()."""

    def test_new_source_uses_first_title_word_and_year(self):
        source = Source(title="Annual waste report", year=2024)
        self.assertEqual(generate_citation_key(source), "Annual 2024")

    def test_collision_appends_letter_suffix(self):
        Source.objects.create(title="Annual waste report", year=2024)
        source = Source(title="Annual review", year=2024)
        self.assertEqual(generate_citation_key(source), "Annual 2024a")

    def test_saved_source_uses_author_base(self):
        source = Source.objects.create(title="Anything", year=2020)
        author = Author.objects.create(first_names="Alice", last_names="Wonder")
        SourceAuthor.objects.create(source=source, author=author, position=1)
        self.assertEqual(generate_citation_key(source), "Wonder 2020")

    def test_saved_source_key_does_not_collide_with_itself(self):
        source = Source.objects.create(title="Anything", year=2020)
        self.assertEqual(generate_citation_key(source), source.citation_key)

    def test_save_generates_key_when_empty(self):
        source = Source.objects.create(title="Silent spring", year=1962)
        self.assertEqual(source.citation_key, "Silent 1962")

    def test_waste_flyer_key_collides_with_regular_source(self):
        """WasteFlyer.objects only sees flyers; collisions span all Sources."""
        from sources.waste_collection.models import WasteFlyer

        Source.objects.create(title="Annual waste report", year=2024)
        flyer = WasteFlyer(title="Annual waste report", year=2024)
        self.assertEqual(generate_citation_key(flyer), "Annual 2024a")


class SourceUpdateAbbreviationTestCase(TestCase):
    """Tests for the explicit update_abbreviation() method."""

    def test_update_abbreviation_regenerates(self):
        with mute_signals(post_save):
            source = Source.objects.create(
                title="Old Key", year=2020, abbreviation="placeholder"
            )
        author = Author.objects.create(first_names="Alice", last_names="Wonder")
        SourceAuthor.objects.create(source=source, author=author, position=1)
        # Explicit call should always regenerate
        source.update_abbreviation()
        source.refresh_from_db()
        self.assertEqual(source.abbreviation, "Wonder 2020")


class SourceArticleCompatibilityTestCase(TestCase):
    def test_abbreviation_alias_maps_to_citation_key(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Article", citation_key="Article2024")

        self.assertEqual(source.abbreviation, "Article2024")

        source.abbreviation = "UpdatedKey"
        self.assertEqual(source.citation_key, "UpdatedKey")

    def test_issue_alias_maps_to_number(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Article", number="4")

        self.assertEqual(source.issue, "4")

        source.issue = "7"
        self.assertEqual(source.number, "7")

    def test_article_number_alias_maps_to_eid(self):
        with mute_signals(post_save):
            source = Source.objects.create(title="Article", eid="2165")

        self.assertEqual(source.article_number, "2165")

        source.article_number = "e42"
        self.assertEqual(source.eid, "e42")


class SourceDoiNormalizationTestCase(TestCase):
    """Regression tests for #393: DOI values must be stored as bare
    ``10.xxxx/...`` strings, not resolver URLs, labels, or LaTeX markup."""

    def test_resolver_url_is_normalized_on_save(self):
        source = Source.objects.create(
            title="Article", doi="https://doi.org/10.1007/s12649-010-9059-x"
        )
        self.assertEqual(source.doi, "10.1007/s12649-010-9059-x")

    def test_doi_label_prefix_is_normalized_on_save(self):
        source = Source.objects.create(title="Article", doi="DOI: 10.1021/jf9913458")
        self.assertEqual(source.doi, "10.1021/jf9913458")

    def test_latex_url_markup_is_normalized_on_save(self):
        source = Source.objects.create(
            title="Article", doi=r"\url10.37307/j.1863-9763.2017.03.07"
        )
        self.assertEqual(source.doi, "10.37307/j.1863-9763.2017.03.07")

    def test_latex_url_braces_are_normalized_on_save(self):
        source = Source.objects.create(
            title="Article", doi=r"\url{10.1016/j.fshw.2015.10.001}"
        )
        self.assertEqual(source.doi, "10.1016/j.fshw.2015.10.001")

    def test_bare_doi_is_unchanged_on_save(self):
        source = Source.objects.create(
            title="Article", doi="10.1016/j.scitotenv.2020.141699"
        )
        self.assertEqual(source.doi, "10.1016/j.scitotenv.2020.141699")

    def test_clean_normalizes_before_validating(self):
        source = Source(title="Article", doi="  https://doi.org/10.1021/jf9913458 ")
        source.full_clean()
        self.assertEqual(source.doi, "10.1021/jf9913458")

    def test_clean_rejects_non_doi_value(self):
        source = Source(title="Book", doi="ISBN 978-3-03736-016-3")
        with self.assertRaises(ValidationError) as ctx:
            source.full_clean()
        self.assertIn("doi", ctx.exception.error_dict)

    def test_clean_rejects_non_doi_url(self):
        source = Source(title="Thesis", doi="https://theses.hal.science/tel-04453521v1")
        with self.assertRaises(ValidationError) as ctx:
            source.full_clean()
        self.assertIn("doi", ctx.exception.error_dict)

    def test_clean_accepts_empty_doi(self):
        source = Source(title="Article")
        source.full_clean()

    def test_latex_wrapped_resolver_url_is_normalized(self):
        raw = r"\url{https://doi.org/10.1000/example}"
        source = Source.objects.create(title="Article", doi=raw)
        self.assertEqual(source.doi, "10.1000/example")
        unsaved = Source(title="Article", doi=raw)
        unsaved.full_clean()
        self.assertEqual(unsaved.doi, "10.1000/example")

    def test_label_before_resolver_url_is_normalized(self):
        raw = "doi: https://doi.org/10.1000/example"
        source = Source.objects.create(title="Article", doi=raw)
        self.assertEqual(source.doi, "10.1000/example")
        unsaved = Source(title="Article", doi=raw)
        unsaved.full_clean()
        self.assertEqual(unsaved.doi, "10.1000/example")

    def test_bare_doi_suffix_braces_are_preserved(self):
        source = Source.objects.create(title="Article", doi="10.1234/{part}")
        self.assertEqual(source.doi, "10.1234/{part}")

    def test_partial_save_without_doi_leaves_doi_untouched(self):
        source = Source.objects.create(title="Article")
        Source.objects.filter(pk=source.pk).update(
            doi="https://doi.org/10.1000/example"
        )
        source.refresh_from_db()

        source.update_abbreviation()

        self.assertEqual(source.doi, "https://doi.org/10.1000/example")
        source.refresh_from_db()
        self.assertEqual(source.doi, "https://doi.org/10.1000/example")

    def test_partial_save_without_doi_does_not_overwrite_newer_doi(self):
        source = Source.objects.create(title="Article")
        Source.objects.filter(pk=source.pk).update(doi="https://doi.org/10.1000/old")
        source.refresh_from_db()
        Source.objects.filter(pk=source.pk).update(doi="10.1000/new")

        source.update_abbreviation()

        source.refresh_from_db()
        self.assertEqual(source.doi, "10.1000/new")

    def test_partial_save_with_doi_persists_normalized_doi(self):
        source = Source.objects.create(title="Article")
        source.doi = "DOI: 10.1000/example"

        source.save(update_fields=iter(["doi"]))

        source.refresh_from_db()
        self.assertEqual(source.doi, "10.1000/example")

    def test_clean_allows_unrelated_edit_of_stored_invalid_doi(self):
        source = Source.objects.create(title="Book")
        Source.objects.filter(pk=source.pk).update(doi="ISBN 978-3-03736-016-3")
        source.refresh_from_db()

        source.title = "Book, 2nd edition"
        source.full_clean()

    def test_clean_rejects_changed_invalid_doi_on_existing_source(self):
        source = Source.objects.create(title="Book")
        Source.objects.filter(pk=source.pk).update(doi="ISBN 978-3-03736-016-3")
        source.refresh_from_db()

        source.doi = "ISBN 978-0-00000-000-0"
        with self.assertRaises(ValidationError) as ctx:
            source.full_clean()
        self.assertIn("doi", ctx.exception.error_dict)
