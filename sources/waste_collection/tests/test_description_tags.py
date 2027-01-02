from django.test import SimpleTestCase

from sources.waste_collection.templatetags.collection_tags import (
    collection_description_to_html,
)


class CollectionDescriptionTests(SimpleTestCase):
    def test_collection_description_filter_normalizes_legacy_double_semicolons(self):
        rendered = collection_description_to_html("First comment ;; Second comment")

        self.assertIn("<p>First comment</p>", rendered)
        self.assertIn("<p>Second comment</p>", rendered)
        self.assertNotIn(";;", rendered)

    def test_collection_description_filter_normalizes_spaced_legacy_semicolons(self):
        rendered = collection_description_to_html("First comment ; ; Second comment")

        self.assertIn("<p>First comment</p>", rendered)
        self.assertIn("<p>Second comment</p>", rendered)
        self.assertNotIn("; ;", rendered)

    def test_normalized_description_escapes_html_and_keeps_markdown(self):
        rendered = collection_description_to_html("**First** ;; <script>")

        self.assertIn("<strong>First</strong>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
