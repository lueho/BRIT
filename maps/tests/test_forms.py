from django.contrib import admin
from django.contrib.auth.models import User
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.forms import formset_factory
from django.http import QueryDict
from django.test import RequestFactory, TestCase

from bibliography.models import Source
from utils.properties.models import Unit

from ..forms import (
    GeoDataSetModelForm,
    RegionAttributeValueModelForm,
    RegionMergeForm,
    RegionMergeFormSet,
    RegionModelForm,
)
from ..models import GeoDataset, GeoPolygon, LauRegion, Region, RegionProperty


def lau_borders():
    return GeoPolygon.objects.create(
        geom=MultiPolygon(Polygon(((0, 0), (0, 1), (1, 1), (1, 0), (0, 0))))
    )


class GeoDataSetModelFormTestCase(TestCase):
    def test_edit_preserves_legacy_model_while_provider_is_disabled(self):
        region = Region.objects.create(
            name="Region", country="DE", publication_status="published"
        )
        dataset = GeoDataset.objects.create(
            name="Dataset", model_name="DisabledProvider", region=region
        )
        form = GeoDataSetModelForm(
            instance=dataset,
            data={
                "name": "Updated name",
                "region": str(region.pk),
                "model_name": "",
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        dataset.refresh_from_db()
        self.assertEqual(dataset.name, "Updated name")
        self.assertEqual(dataset.model_name, "DisabledProvider")

        model_admin = admin.site.get_model_admin(GeoDataset)
        self.assertIn("model_name", model_admin.get_readonly_fields(None, dataset))
        dataset.model_name = "NutsRegion"
        self.assertNotIn("model_name", model_admin.get_readonly_fields(None, dataset))
        self.assertIn("model_name", GeoDataSetModelForm(instance=dataset).fields)

    def test_form_includes_required_region_field(self):
        form = GeoDataSetModelForm()

        self.assertIn("region", form.fields)
        self.assertEqual(form.fields["region"].config.url, "region-autocomplete")
        self.assertEqual(form.fields["region"].config.label_field, "display_name")

    def test_form_saves_region_for_local_relation_dataset(self):
        region = Region.objects.create(
            name="Berlin",
            country="DE",
            publication_status="published",
        )
        data = QueryDict("", mutable=True)
        data.update(
            {
                "name": "Baumkataster Berlin 2024",
                "region": str(region.pk),
                "backend_type": "local_relation",
                "schema_name": "raw_data",
                "relation_name": "baumkataster_berlin_2024",
                "geometry_column": "geom",
                "primary_key_column": "objectid",
                "label_field": "baum_id",
            }
        )

        form = GeoDataSetModelForm(data=data)

        self.assertTrue(form.is_valid(), form.errors)
        dataset = form.save()

        self.assertEqual(dataset.region, region)
        self.assertEqual(dataset.runtime_configuration.backend_type, "local_relation")
        self.assertEqual(dataset.runtime_configuration.schema_name, "raw_data")
        self.assertEqual(
            dataset.runtime_configuration.relation_name,
            "baumkataster_berlin_2024",
        )
        self.assertTrue(GeoDataset.objects.filter(pk=dataset.pk).exists())

    def test_non_integer_submitted_source_id_is_a_validation_error(self):
        for malformed in ("not-a-number", "\u00b2", "9" * 5000, "9" * 30):
            with self.subTest(malformed=malformed[:20]):
                data = QueryDict("", mutable=True)
                data.update({"name": "Dataset", "backend_type": "local_relation"})
                data.setlist("sources", [malformed])

                form = GeoDataSetModelForm(data=data)

                self.assertFalse(form.is_valid())
                self.assertIn("sources", form.errors)


class RegionModelFormTestCase(TestCase):
    def test_valid_form_submission(self):
        poly = MultiPolygon(Polygon(((0, 0), (1, 1), (1, 0), (0, 0))))

        form_data = {
            "name": "Test Region",
            "country": "TE",
            "description": "Test Description",
            "geom": poly,
        }

        form = RegionModelForm(data=form_data)

        self.assertTrue(form.is_valid())

        region = form.save()
        self.assertEqual(region.borders.geom, poly)

    def test_invalid_form_submission(self):
        form_data = {
            "name": "Test Region",
            # 'country' is required but missing
            "description": "Test Description",
            "geom": "invalid_geometry",
        }

        with self.assertLogs("django.contrib.gis", level="ERROR") as captured_logs:
            form = RegionModelForm(data=form_data)
            self.assertFalse(form.is_valid())

        self.assertIn("Error creating geometry", captured_logs.output[0])
        self.assertIn("country", form.errors)
        self.assertIn("geom", form.errors)

    def test_save_method_with_commit_false(self):
        poly = MultiPolygon(Polygon(((0, 0), (1, 1), (1, 0), (0, 0))))

        form_data = {
            "name": "Test Region Without Commit",
            "country": "Test Country",
            "description": "Test Description",
            "geom": poly,
        }

        form = RegionModelForm(data=form_data)
        self.assertTrue(form.is_valid())

        region = form.save(commit=False)

        self.assertIsNone(region.pk)

        region.save()
        self.assertIsNotNone(region.pk)
        self.assertEqual(region.borders.geom, poly)

    def test_edit_form_prepopulates_geom_initial(self):
        poly = MultiPolygon(Polygon(((0, 0), (1, 1), (1, 0), (0, 0))))
        region = Region.objects.create(
            name="Existing Region",
            country="DE",
            borders=Region._meta.get_field("borders").related_model.objects.create(
                geom=poly
            ),
        )

        form = RegionModelForm(instance=region)

        self.assertIn("geom", form.initial)
        self.assertEqual(form.initial["geom"], poly)

    def test_save_updates_existing_region_geometry(self):
        original_poly = MultiPolygon(Polygon(((0, 0), (1, 1), (1, 0), (0, 0))))
        updated_poly = MultiPolygon(Polygon(((0, 0), (2, 2), (2, 0), (0, 0))))
        region = Region.objects.create(
            name="Existing Region",
            country="DE",
            borders=Region._meta.get_field("borders").related_model.objects.create(
                geom=original_poly
            ),
        )
        original_borders_pk = region.borders_id

        form = RegionModelForm(
            data={
                "name": region.name,
                "country": region.country,
                "description": region.description,
                "geom": updated_poly,
            },
            instance=region,
        )

        self.assertTrue(form.is_valid(), form.errors)
        updated_region = form.save()

        self.assertEqual(updated_region.borders_id, original_borders_pk)
        self.assertEqual(updated_region.borders.geom, updated_poly)


class TestRegionMergeFormset(TestCase):
    @classmethod
    def setUpTestData(cls):
        lau = LauRegion.objects.create(
            name="Test Region 1",
            publication_status="published",
            borders=lau_borders(),
        )
        cls.region_1 = lau.region_ptr
        lau = LauRegion.objects.create(
            name="Test Region 2",
            publication_status="published",
            borders=lau_borders(),
        )
        cls.region_2 = lau.region_ptr
        cls.region_3 = Region.objects.create(
            name="Not In Queryset", publication_status="published"
        )

    def test_formset_excludes_older_vintage_lau_rows(self):
        old = LauRegion.objects.create(
            name="Twin 2021",
            lau_id="03102000",
            cntr_code="DE",
            year=2021,
            publication_status="published",
            borders=lau_borders(),
        )
        new = LauRegion.objects.create(
            name="Twin 2025",
            lau_id="03102000",
            cntr_code="DE",
            year=2025,
            publication_status="published",
            borders=lau_borders(),
        )
        FormSet = formset_factory(RegionMergeForm, formset=RegionMergeFormSet)
        qs = FormSet().forms[0].fields["region"].queryset
        ids = list(qs.values_list("pk", flat=True))
        self.assertIn(new.region_ptr_id, ids)
        self.assertNotIn(old.region_ptr_id, ids)

    def test_private_newer_vintage_does_not_hide_published_row(self):
        published = LauRegion.objects.create(
            name="Hidden Twin 2021",
            lau_id="03104000",
            cntr_code="DE",
            year=2021,
            publication_status="published",
            borders=lau_borders(),
        )
        private = LauRegion.objects.create(
            name="Hidden Twin 2025",
            lau_id="03104000",
            cntr_code="DE",
            year=2025,
            publication_status="private",
            borders=lau_borders(),
        )
        FormSet = formset_factory(RegionMergeForm, formset=RegionMergeFormSet)
        qs = FormSet().forms[0].fields["region"].queryset
        ids = list(qs.values_list("pk", flat=True))
        self.assertIn(published.region_ptr_id, ids)
        self.assertNotIn(private.region_ptr_id, ids)

    def test_owner_sees_own_newer_private_vintage(self):
        owner = User.objects.create_user(username="lau_vintage_owner")
        published = LauRegion.objects.create(
            name="Owned Twin 2021",
            lau_id="03105000",
            cntr_code="DE",
            year=2021,
            publication_status="published",
            borders=lau_borders(),
        )
        private = LauRegion.objects.create(
            name="Owned Twin 2025",
            lau_id="03105000",
            cntr_code="DE",
            year=2025,
            owner=owner,
            publication_status="private",
            borders=lau_borders(),
        )
        FormSet = formset_factory(RegionMergeForm, formset=RegionMergeFormSet)
        qs = FormSet(form_kwargs={"user": owner}).forms[0].fields["region"].queryset
        ids = list(qs.values_list("pk", flat=True))
        self.assertIn(private.region_ptr_id, ids)
        self.assertNotIn(published.region_ptr_id, ids)

    def test_a_borderless_newest_vintage_yields_to_the_bordered_row(self):
        old = LauRegion.objects.create(
            name="Bordered 2021",
            lau_id="03106000",
            cntr_code="DE",
            year=2021,
            publication_status="published",
            borders=lau_borders(),
        )
        new = LauRegion.objects.create(
            name="Borderless 2025",
            lau_id="03106000",
            cntr_code="DE",
            year=2025,
            publication_status="published",
        )
        FormSet = formset_factory(RegionMergeForm, formset=RegionMergeFormSet)
        qs = FormSet().forms[0].fields["region"].queryset
        ids = list(qs.values_list("pk", flat=True))
        self.assertIn(old.region_ptr_id, ids)
        self.assertNotIn(new.region_ptr_id, ids)
        form = RegionMergeForm(data={"region": old.region_ptr_id})
        self.assertTrue(form.is_valid(), form.errors)

    def test_a_code_with_only_a_borderless_row_is_not_selectable(self):
        borderless = LauRegion.objects.create(
            name="Borderless Only",
            lau_id="03107000",
            cntr_code="DE",
            year=2025,
            publication_status="published",
        )
        FormSet = formset_factory(RegionMergeForm, formset=RegionMergeFormSet)
        qs = FormSet().forms[0].fields["region"].queryset
        self.assertNotIn(
            borderless.region_ptr_id, list(qs.values_list("pk", flat=True))
        )
        form = RegionMergeForm(data={"region": borderless.region_ptr_id})
        self.assertFalse(form.is_valid())

    def test_formset_has_lauregions_as_queryset(self):
        data = {
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 2,
            "form-0-region": self.region_1,
            "form-1-region": self.region_2,
        }
        FormSet = formset_factory(RegionMergeForm, formset=RegionMergeFormSet)
        formset = FormSet(data)
        for form in formset:
            self.assertIn(self.region_1, form.fields["region"].queryset)
            self.assertIn(self.region_2, form.fields["region"].queryset)
            self.assertNotIn(self.region_3, form.fields["region"].queryset)

    def test_validated_with_valid_data(self):
        data = {
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 2,
            "form-0-region": self.region_1,
            "form-1-region": self.region_2,
        }
        FormSet = formset_factory(RegionMergeForm, formset=RegionMergeFormSet)
        formset = FormSet(data)
        self.assertTrue(formset.is_valid())

    def test_clean_enforces_at_least_one_valid_region(self):
        data = {
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 2,
            "form-0-region": "",
            "form-1-region": "",
        }
        FormSet = formset_factory(RegionMergeForm, formset=RegionMergeFormSet)
        formset = FormSet(data)
        self.assertFalse(formset.is_valid())
        self.assertIn("You must select at least one region.", formset.non_form_errors())


class RegionAttributeValueModelFormTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.region = Region.objects.create(name="Test Region")
        cls.property = RegionProperty.objects.create(name="Population density")

    def test_numeric_measurement_fields_use_any_step(self):
        form = RegionAttributeValueModelForm()

        self.assertEqual(form.fields["value"].widget.attrs.get("step"), "any")
        self.assertEqual(
            form.fields["standard_deviation"].widget.attrs.get("step"), "any"
        )

    def test_unit_uses_visibility_filtered_autocomplete(self):
        """Regression test for #666: a plain <select> widget enumerated all
        units, including private objects of other users."""
        from django_tomselect.widgets import TomSelectModelWidget

        form = RegionAttributeValueModelForm()

        self.assertIsInstance(form.fields["unit"].widget, TomSelectModelWidget)

    def test_clean_assigns_matching_unit_from_property_when_available(self):
        expected_unit = Unit.objects.create(name="1/km²", symbol="1/km²")
        self.property.allowed_units.add(expected_unit)

        form = RegionAttributeValueModelForm()
        form.cleaned_data = {
            "region": self.region,
            "property": self.property,
            "unit": None,
            "date": None,
            "value": 123.321,
            "standard_deviation": 1.25,
        }

        cleaned_data = form.clean()

        self.assertEqual(cleaned_data["unit"], expected_unit)

    def test_clean_keeps_submitted_unit_over_allowed_units_default(self):
        self.property.allowed_units.add(
            Unit.objects.create(name="People per square kilometre", symbol="1/km²")
        )
        submitted_unit = Unit.objects.create(name="hectare", symbol="ha")

        form = RegionAttributeValueModelForm()
        form.cleaned_data = {
            "region": self.region,
            "property": self.property,
            "unit": submitted_unit,
            "date": None,
            "value": 123.321,
            "standard_deviation": 1.25,
        }

        cleaned_data = form.clean()

        self.assertEqual(cleaned_data["unit"], submitted_unit)

    def test_clean_keeps_unit_empty_when_property_has_no_allowed_units(self):
        unresolved_property = RegionProperty.objects.create(name="Area")

        form = RegionAttributeValueModelForm()
        form.cleaned_data = {
            "region": self.region,
            "property": unresolved_property,
            "unit": None,
            "date": None,
            "value": 123.321,
            "standard_deviation": 1.25,
        }

        cleaned_data = form.clean()

        self.assertIsNone(cleaned_data["unit"])

    def test_form_saves_selected_sources(self):
        region = Region.objects.create(
            name="Published Region", publication_status="published"
        )
        region_property = RegionProperty.objects.create(
            name="Population density", publication_status="published"
        )
        source = Source.objects.create(
            title="Regional statistics yearbook", publication_status="published"
        )
        data = QueryDict("", mutable=True)
        data.update(
            {
                "region": str(region.pk),
                "property": str(region_property.pk),
                "date": "2024-01-01",
                "value": "123.321",
            }
        )
        data.setlist("sources", [str(source.pk)])

        form = RegionAttributeValueModelForm(data=data)

        self.assertTrue(form.is_valid(), form.errors)
        value = form.save()
        self.assertQuerySetEqual(value.sources.all(), [source])

    def test_form_rejects_private_source_from_other_user(self):
        owner = User.objects.create_user(username="source-owner")
        other = User.objects.create_user(username="other-user")
        private_source = Source.objects.create(
            owner=owner, title="Private source", publication_status="private"
        )
        region = Region.objects.create(
            name="Published Region", publication_status="published"
        )
        region_property = RegionProperty.objects.create(
            name="Population density", publication_status="published"
        )
        request = RequestFactory().post("/")
        request.user = other
        data = QueryDict("", mutable=True)
        data.update(
            {
                "region": str(region.pk),
                "property": str(region_property.pk),
                "date": "2024-01-01",
                "value": "123.321",
            }
        )
        data.setlist("sources", [str(private_source.pk)])

        form = RegionAttributeValueModelForm(data=data, request=request)

        self.assertFalse(form.is_valid())
        self.assertIn("sources", form.errors)
