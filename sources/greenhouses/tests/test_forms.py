from django.test import TestCase

from materials.models import MaterialComponent

from ..forms import PlainTextComponentWidget


class PlainTextComponentWidgetTestCase(TestCase):
    def test_component_name_is_escaped(self):
        component = MaterialComponent.objects.create(name="<script>x</script>")

        html = PlainTextComponentWidget().render("form-0-component", component.pk)

        self.assertIn("&lt;script&gt;x&lt;/script&gt;", html)
        self.assertNotIn("<script>", html)

    def test_field_name_and_value_are_escaped(self):
        html = PlainTextComponentWidget().render("a' onfocus='x", "1' onclick='y")

        self.assertNotIn("onfocus='x", html)
        self.assertNotIn("onclick='y", html)

    def test_missing_component_renders_placeholder(self):
        html = PlainTextComponentWidget().render("form-0-component", 999999)

        self.assertIn(">-</div>", html)

    def test_none_value_renders_placeholder(self):
        html = PlainTextComponentWidget().render("form-0-component", None)

        self.assertIn(">-</div>", html)
