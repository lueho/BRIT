"""Form tests for the processes module."""

from django.contrib.auth import get_user_model
from django.forms import inlineformset_factory
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase

from bibliography.models import Author, Source
from materials.models import Material
from utils.properties.models import Unit

from ..forms import (
    ProcessAuthorSectionForm,
    ProcessCategoryModalModelForm,
    ProcessCategoryModelForm,
    ProcessMaintenanceForm,
    ProcessMaterialInlineForm,
    ProcessModalModelForm,
    ProcessModelForm,
    ProcessOperatingParameterInlineForm,
    ProcessParameterSectionForm,
    ProcessQuickCreateForm,
    ProcessSectionFormSet,
    ProcessSourceSectionForm,
)
from ..models import (
    Process,
    ProcessAuthor,
    ProcessCategory,
    ProcessMaterial,
    ProcessOperatingParameter,
    ProcessSource,
)


class ProcessCategoryFormTestCase(TestCase):
    """Test ProcessCategory forms."""

    def test_valid_form(self):
        """Valid data should create a valid form."""
        form = ProcessCategoryModelForm(
            data={"name": "Test Category", "description": "Test Description"}
        )
        self.assertTrue(form.is_valid())

    def test_category_form_includes_supplementary_document(self):
        """Category form should expose the supplementary PDF upload field."""
        form = ProcessCategoryModelForm()
        self.assertIn("supplementary_document", form.fields)

    def test_invalid_empty_name(self):
        """Empty name should be invalid."""
        form = ProcessCategoryModelForm(data={"name": "", "description": "Test"})
        self.assertFalse(form.is_valid())
        self.assertIn("name", form.errors)

    def test_modal_form_valid(self):
        """Modal form should work with minimal data."""
        form = ProcessCategoryModalModelForm(data={"name": "Test Category"})
        self.assertTrue(form.is_valid())


class ProcessFormTestCase(TestCase):
    """Test Process forms."""

    @classmethod
    def setUpTestData(cls):
        cls.author_1 = Author.objects.create(
            first_names="Ada",
            last_names="Lovelace",
        )
        cls.author_2 = Author.objects.create(
            first_names="Grace",
            last_names="Hopper",
        )
        cls.source_1 = Source.objects.create(
            title="Source One",
            abbreviation="S1",
            publication_status="published",
        )
        cls.source_2 = Source.objects.create(
            title="Source Two",
            abbreviation="S2",
            publication_status="published",
        )

    def setUp(self):
        # test_multiple_categories_are_saved saves the category, so it is
        # created per test instead of shared via setUpTestData.
        self.category = ProcessCategory.objects.create(name="Test Category")

    def test_valid_form(self):
        """Valid data should create a valid form."""
        form = ProcessModelForm(
            data={
                "name": "Test Process",
                "short_description": "Short desc",
                "mechanism": "Test mechanism",
                "categories": [self.category.pk],
            }
        )
        self.assertTrue(form.is_valid())

    def test_author_formset_assigns_explicit_order(self):
        process = Process.objects.create(name="Test Process")
        formset_class = inlineformset_factory(
            Process,
            ProcessAuthor,
            form=ProcessAuthorSectionForm,
            formset=ProcessSectionFormSet,
            extra=0,
            can_delete=True,
        )
        formset = formset_class(
            data={
                "process_authors-TOTAL_FORMS": "2",
                "process_authors-INITIAL_FORMS": "0",
                "process_authors-MIN_NUM_FORMS": "0",
                "process_authors-MAX_NUM_FORMS": "1000",
                "process_authors-0-author": str(self.author_2.pk),
                "process_authors-1-author": str(self.author_1.pk),
            },
            instance=process,
            prefix="process_authors",
        )

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(
            list(
                ProcessAuthor.objects.filter(process=process).values_list(
                    "author", "position"
                )
            ),
            [(self.author_2.pk, 1), (self.author_1.pk, 2)],
        )

    def test_author_formset_saves_corresponding_flag(self):
        process = Process.objects.create(name="Test Process")
        formset_class = inlineformset_factory(
            Process,
            ProcessAuthor,
            form=ProcessAuthorSectionForm,
            formset=ProcessSectionFormSet,
            extra=0,
            can_delete=True,
        )
        formset = formset_class(
            data={
                "process_authors-TOTAL_FORMS": "2",
                "process_authors-INITIAL_FORMS": "0",
                "process_authors-MIN_NUM_FORMS": "0",
                "process_authors-MAX_NUM_FORMS": "1000",
                "process_authors-0-author": str(self.author_1.pk),
                "process_authors-0-is_corresponding": "on",
                "process_authors-1-author": str(self.author_2.pk),
            },
            instance=process,
            prefix="process_authors",
        )

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertTrue(
            ProcessAuthor.objects.get(author=self.author_1).is_corresponding
        )
        self.assertFalse(
            ProcessAuthor.objects.get(author=self.author_2).is_corresponding
        )

    def test_source_formset_rejects_duplicate_sources(self):
        process = Process.objects.create(name="Test Process")
        formset_class = inlineformset_factory(
            Process,
            ProcessSource,
            form=ProcessSourceSectionForm,
            formset=ProcessSectionFormSet,
            extra=0,
            can_delete=True,
        )
        formset = formset_class(
            data={
                "process_sources-TOTAL_FORMS": "2",
                "process_sources-INITIAL_FORMS": "0",
                "process_sources-MIN_NUM_FORMS": "0",
                "process_sources-MAX_NUM_FORMS": "1000",
                "process_sources-0-source": str(self.source_1.pk),
                "process_sources-1-source": str(self.source_1.pk),
            },
            instance=process,
            prefix="process_sources",
        )

        self.assertFalse(formset.is_valid())

    def test_invalid_empty_name(self):
        """Empty name should be invalid."""
        form = ProcessModelForm(
            data={
                "name": "",
                "short_description": "Short desc",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("name", form.errors)

    def test_process_forms_have_no_parent_field(self):
        """Processes are grouped by categories; forms must not offer a parent."""
        self.assertNotIn("parent", ProcessModelForm().fields)
        self.assertNotIn("parent", ProcessModelForm.Meta.fields)
        self.assertNotIn("parent", ProcessMaintenanceForm().fields)
        self.assertNotIn("parent", ProcessMaintenanceForm.Meta.fields)
        self.assertNotIn("parent", ProcessModalModelForm().fields)

    def test_multiple_categories_are_saved(self):
        """A process can be saved with more than one category."""
        owner = get_user_model().objects.create(username="multi_owner")
        self.category.publication_status = "published"
        self.category.owner = owner
        self.category.save()
        second_category = ProcessCategory.objects.create(
            name="Second Category",
            owner=owner,
            publication_status="published",
        )
        request = RequestFactory().post("/")
        request.user = owner
        form = ProcessMaintenanceForm(
            data={
                "name": "Multi Category Process",
                "categories": [self.category.pk, second_category.pk],
            },
            request=request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        process = form.save()
        self.assertEqual(
            {self.category, second_category}, set(process.categories.all())
        )

    def test_modal_form_valid(self):
        """Modal form should work with minimal data."""
        form = ProcessModalModelForm(
            data={
                "name": "Test Process",
                "categories": [self.category.pk],
                "short_description": "Test description",
            }
        )
        self.assertTrue(form.is_valid())

    def test_categories_queryset_is_scoped_to_request_user(self):
        """Request-bound forms must not offer categories the user cannot see."""
        category_owner = get_user_model().objects.create(username="category_owner")
        viewer = get_user_model().objects.create(username="viewer")
        published_category = ProcessCategory.objects.create(
            name="Published Category",
            owner=category_owner,
            publication_status="published",
        )
        private_category = ProcessCategory.objects.create(
            name="Private Category", owner=category_owner
        )
        request = RequestFactory().post("/")
        request.user = viewer

        valid_form = ProcessModalModelForm(
            data={
                "name": "Test Process",
                "short_description": "Test description",
                "categories": [published_category.pk],
            },
            request=request,
        )
        self.assertTrue(valid_form.is_valid(), valid_form.errors)
        self.assertEqual(
            [published_category],
            list(valid_form.cleaned_data["categories"]),
        )

        invalid_form = ProcessModalModelForm(
            data={
                "name": "Test Process",
                "short_description": "Test description",
                "categories": [private_category.pk],
            },
            request=request,
        )
        self.assertTrue(invalid_form.is_valid(), invalid_form.errors)
        self.assertEqual([], list(invalid_form.cleaned_data["categories"]))

    def test_archived_categories_are_not_newly_assignable_but_stay_on_edit(self):
        """Owners see archived categories, but they must not become new selections."""
        owner = get_user_model().objects.create(username="archived_owner")
        archived_category = ProcessCategory.objects.create(
            name="Archived Category",
            owner=owner,
            publication_status=ProcessCategory.STATUS_ARCHIVED,
        )
        request = RequestFactory().post("/")
        request.user = owner

        create_form = ProcessModalModelForm(
            data={
                "name": "Test Process",
                "short_description": "Test description",
                "categories": [archived_category.pk],
            },
            request=request,
        )
        self.assertTrue(create_form.is_valid(), create_form.errors)
        self.assertEqual([], list(create_form.cleaned_data["categories"]))

        process = Process.objects.create(name="Existing Process", owner=owner)
        process.categories.add(archived_category)
        edit_form = ProcessModalModelForm(
            data={
                "name": "Existing Process",
                "short_description": "Test description",
                "categories": [archived_category.pk],
            },
            instance=process,
            request=request,
        )
        self.assertTrue(edit_form.is_valid(), edit_form.errors)
        self.assertEqual(
            [archived_category], list(edit_form.cleaned_data["categories"])
        )

    def test_archived_categories_rejected_in_maintenance_and_quick_create(self):
        """Workspace maintenance and quick-create forms share the archived rule."""
        owner = get_user_model().objects.create(username="workspace_owner")
        archived_category = ProcessCategory.objects.create(
            name="Archived Category",
            owner=owner,
            publication_status=ProcessCategory.STATUS_ARCHIVED,
        )
        request = RequestFactory().post("/")
        request.user = owner

        quick_create_form = ProcessQuickCreateForm(
            data={
                "name": "Quick Process",
                "short_description": "Quick description",
                "categories": [archived_category.pk],
            },
            request=request,
        )
        self.assertFalse(quick_create_form.is_valid())
        self.assertIn("categories", quick_create_form.errors)

        maintenance_form = ProcessMaintenanceForm(
            data={
                "name": "Maintained Process",
                "categories": [archived_category.pk],
            },
            request=request,
        )
        self.assertFalse(maintenance_form.is_valid())
        self.assertIn("categories", maintenance_form.errors)


class ProcessMaterialFormSetTestCase(TestCase):
    """Test ProcessMaterial inline formset."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create(username="test_user")
        cls.process = Process.objects.create(name="Test Process", owner=cls.owner)
        cls.material = Material.objects.create(
            name="Test Material",
            owner=cls.owner,
            publication_status="published",
        )
        cls.unit = Unit.objects.create(
            name="kg",
            owner=cls.owner,
            publication_status="published",
        )
        cls.formset_class = inlineformset_factory(
            Process,
            ProcessMaterial,
            form=ProcessMaterialInlineForm,
            extra=1,
            can_delete=True,
        )

    def test_valid_formset(self):
        """Valid formset data should be valid."""
        formset = self.formset_class(
            data={
                "process_materials-TOTAL_FORMS": "1",
                "process_materials-INITIAL_FORMS": "0",
                "process_materials-MIN_NUM_FORMS": "0",
                "process_materials-MAX_NUM_FORMS": "1000",
                "process_materials-0-material": str(self.material.pk),
                "process_materials-0-role": ProcessMaterial.Role.INPUT,
                "process_materials-0-order": "0",
                "process_materials-0-quantity_value": "2.5",
                "process_materials-0-quantity_unit": str(self.unit.pk),
            },
            instance=self.process,
            prefix="process_materials",
        )

        self.assertTrue(formset.is_valid(), formset.errors)

    def test_quantity_requires_unit(self):
        """Quantity value should require a unit."""
        formset = self.formset_class(
            data={
                "process_materials-TOTAL_FORMS": "1",
                "process_materials-INITIAL_FORMS": "0",
                "process_materials-MIN_NUM_FORMS": "0",
                "process_materials-MAX_NUM_FORMS": "1000",
                "process_materials-0-material": str(self.material.pk),
                "process_materials-0-role": ProcessMaterial.Role.INPUT,
                "process_materials-0-order": "0",
                "process_materials-0-quantity_value": "2.5",
                "process_materials-0-quantity_unit": "",
            },
            instance=self.process,
            prefix="process_materials",
        )

        self.assertFalse(formset.is_valid())
        self.assertIn("quantity_unit", formset.forms[0].errors)


class ProcessOperatingParameterFormSetTestCase(TestCase):
    """Test ProcessOperatingParameter inline formset."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create(username="test_user")
        cls.process = Process.objects.create(name="Test Process", owner=cls.owner)
        cls.unit = Unit.objects.create(
            name="°C",
            owner=cls.owner,
            publication_status="published",
        )
        cls.formset_class = inlineformset_factory(
            Process,
            ProcessOperatingParameter,
            form=ProcessOperatingParameterInlineForm,
            extra=1,
            can_delete=True,
        )

    def test_inline_unit_widget_uses_the_prefixed_parameter_field(self):
        row = self.formset_class(instance=self.process, prefix="operating_parameters")[
            0
        ]
        self.assertEqual(
            row.fields["unit"].widget.filter_by, ("parameter", "operating_parameter")
        )
        self.assertIn('id="id_operating_parameters-0-parameter"', str(row["parameter"]))
        self.assertIn("operating_parameters\\u002D0\\u002Dunit", str(row["unit"]))
        self.assertIn("lookup: 'operating_parameter'", str(row["unit"]))

    def test_section_unit_widget_exposes_its_parameter_dependency(self):
        row = ProcessParameterSectionForm(prefix="operating_parameters-0")
        self.assertEqual(
            row.fields["unit"].widget.filter_by, ("parameter", "operating_parameter")
        )
        html = render_to_string(
            "utils/includes/workspace_field.html", {"field": row["unit"]}
        )
        self.assertIn('name="operating_parameters-0-unit"', html)
        self.assertIn('data-filter-source="id_operating_parameters-0-parameter"', html)
        self.assertIn('data-filter-lookup="parameter__operating_parameter"', html)

    def test_valid_formset(self):
        """Valid formset data should be valid."""
        formset = self.formset_class(
            data={
                "operating_parameters-TOTAL_FORMS": "1",
                "operating_parameters-INITIAL_FORMS": "0",
                "operating_parameters-MIN_NUM_FORMS": "0",
                "operating_parameters-MAX_NUM_FORMS": "1000",
                "operating_parameters-0-parameter": ProcessOperatingParameter.Parameter.TEMPERATURE,
                "operating_parameters-0-order": "0",
                "operating_parameters-0-nominal_value": "150",
                "operating_parameters-0-unit": str(self.unit.pk),
            },
            instance=self.process,
            prefix="operating_parameters",
        )

        self.assertTrue(formset.is_valid(), formset.errors)

    def test_custom_parameter_with_name(self):
        """Custom parameters should allow custom names."""
        formset = self.formset_class(
            data={
                "operating_parameters-TOTAL_FORMS": "1",
                "operating_parameters-INITIAL_FORMS": "0",
                "operating_parameters-MIN_NUM_FORMS": "0",
                "operating_parameters-MAX_NUM_FORMS": "1000",
                "operating_parameters-0-parameter": ProcessOperatingParameter.Parameter.CUSTOM,
                "operating_parameters-0-name": "Residence time at peak load",
                "operating_parameters-0-order": "0",
                "operating_parameters-0-nominal_value": "42",
                "operating_parameters-0-unit": str(self.unit.pk),
            },
            instance=self.process,
            prefix="operating_parameters",
        )

        self.assertTrue(formset.is_valid(), formset.errors)
