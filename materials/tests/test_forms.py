from datetime import datetime

from django.contrib.auth.models import Permission, User
from django.contrib.gis.geos import GEOSGeometry, Point
from django.core.exceptions import ValidationError
from django.db.models.signals import post_save
from django.http import QueryDict
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from django_tomselect.app_settings import TomSelectConfig
from django_tomselect.forms import TomSelectModelChoiceField
from factory.django import mute_signals

from maps.models import GeoPolygon, Location, Region
from utils.forms import CreateEnabledTomSelectModelMultipleChoiceField
from utils.object_management.models import ObjectEditorGrant
from utils.properties.models import Unit

from ..forms import (
    AddCompositionModalForm,
    AnalyticalMethodModelForm,
    ComponentGroupModelForm,
    ComponentMeasurementModelForm,
    ComponentModelForm,
    CompositionModelForm,
    MaterialModelForm,
    MaterialPropertyModelForm,
    MaterialPropertyValueModelForm,
    SampleGroupModelForm,
    SampleMaintenanceForm,
    SampleModelForm,
)
from ..models import (
    Material,
    MaterialCategory,
    MaterialComponent,
    MaterialComponentGroup,
    MaterialProperty,
    Sample,
    SampleGroup,
    SampleSeries,
    get_sample_substrate_category_name,
)


class AnalyticalMethodModelFormTestCase(TestCase):
    def test_form_media_includes_tomselect_library(self):
        """Regression test: the sources widget needs window.TomSelect.

        This form has no django_tomselect field, so without the SourceListWidget
        shipping the library itself, the "add source" UI was dead (issue
        reported for analyticalmethod 397).
        """
        media = str(AnalyticalMethodModelForm().media)
        self.assertIn("django_tomselect/js/django-tomselect", media)
        self.assertIn("utils/js/source_list_widget.js", media)


class AddComponentGroupModalModelFormTestCase(TestCase):
    """Choice querysets are scoped to records readable by the form's
    requester; instantiated without a request only public rows qualify."""

    @classmethod
    def setUpTestData(cls):
        Material.objects.create(name="Test Material")
        MaterialComponentGroup.objects.create(
            name="Test Group 1", publication_status="published"
        )
        MaterialComponentGroup.objects.create(
            name="Test Group 2", publication_status="published"
        )
        cls.material = Material.objects.get(name="Test Material")
        cls.group1 = MaterialComponentGroup.objects.get(name="Test Group 1")
        cls.default_component = MaterialComponent.objects.default()
        cls.default_component.publication_status = "published"
        cls.default_component.save(update_fields=["publication_status"])

    def test_initial_group_queryset_has_only_unused_groups(self):
        sample_series = SampleSeries.objects.create(material=self.material)
        sample_series.add_component_group(self.group1)
        form = AddCompositionModalForm(instance=sample_series)
        self.assertQuerySetEqual(
            form.fields["group"].queryset.order_by("id"),
            MaterialComponentGroup.objects.filter(name="Test Group 2").order_by("id"),
        )

    def test_initial_group_queryset_excludes_unreadable_groups(self):
        MaterialComponentGroup.objects.create(
            name="Private Group", publication_status="private"
        )
        sample_series = SampleSeries.objects.create(material=self.material)
        form = AddCompositionModalForm(instance=sample_series)
        self.assertNotIn(
            "Private Group",
            [group.name for group in form.fields["group"].queryset],
        )

    def test_initial_fractions_of_queryset_has_only_used_components(self):
        sample_series = SampleSeries.objects.create(material=self.material)
        form = AddCompositionModalForm(instance=sample_series)
        self.assertQuerySetEqual(
            form.fields["fractions_of"].queryset.order_by("id"),
            MaterialComponent.objects.filter(
                id=MaterialComponent.objects.default().id
            ).order_by("id"),
        )


class CompositionModelFormTestCase(TestCase):
    def test_blank_basis_defaults_on_create_but_not_on_update(self):
        owner = User.objects.create(username="composition-form-owner")
        material = Material.objects.create(
            owner=owner, name="Composition Form Material"
        )
        sample = Sample.objects.create(
            owner=owner,
            name="Composition Form Sample",
            material=material,
            standalone=True,
            publication_status="published",
        )
        group = MaterialComponentGroup.objects.create(
            owner=owner,
            name="Composition Form Group",
            publication_status="published",
        )
        data = {"sample": sample.pk, "group": group.pk, "fractions_of": ""}

        form = CompositionModelForm(data=data)

        self.assertTrue(form.is_valid(), form.errors)
        form.instance.owner = owner
        composition = form.save()
        self.assertEqual(composition.fractions_of, MaterialComponent.objects.default())

        composition.fractions_of = None
        composition.save(update_fields=["fractions_of"])
        update = CompositionModelForm(data=data, instance=composition)
        self.assertTrue(update.is_valid(), update.errors)
        update.instance.owner = owner
        updated = update.save()
        self.assertIsNone(updated.fractions_of)


class MaterialModelFormTestCase(TestCase):
    def test_form_includes_abbreviation_field(self):
        form = MaterialModelForm()

        self.assertIn("abbreviation", form.fields)


class ComponentModelFormTestCase(TestCase):
    def test_form_includes_comparable_component_field(self):
        form = ComponentModelForm()

        self.assertIn("comparable_component", form.fields)
        self.assertIsInstance(
            form.fields["comparable_component"],
            TomSelectModelChoiceField,
        )

    def test_comparable_component_choices_exclude_materials(self):
        material = Material.objects.create(name="Not a component")
        component = MaterialComponent.objects.create(
            name="Actual component", publication_status="published"
        )

        queryset = ComponentModelForm().fields["comparable_component"].queryset

        self.assertIn(component, queryset)
        self.assertNotIn(material.pk, queryset.values_list("pk", flat=True))

    def test_comparable_component_label_matches_detail_view(self):
        form = ComponentModelForm()

        self.assertEqual(form.fields["comparable_component"].label, "Compared as")

    def test_form_includes_abbreviation_field(self):
        form = ComponentModelForm()

        self.assertIn("abbreviation", form.fields)

    def test_form_includes_categories_field(self):
        form = ComponentModelForm()

        self.assertIn("categories", form.fields)


class MaterialPropertyModelFormTestCase(TestCase):
    def test_form_includes_comparable_property_field(self):
        form = MaterialPropertyModelForm()

        self.assertIn("comparable_property", form.fields)
        self.assertIsInstance(
            form.fields["comparable_property"],
            TomSelectModelChoiceField,
        )

    def test_comparable_property_label_matches_detail_view(self):
        form = MaterialPropertyModelForm()

        self.assertEqual(form.fields["comparable_property"].label, "Compared as")


class MaterialPropertyValueModelFormTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.allowed_unit = Unit.objects.create(
            name="mg/L", publication_status="published"
        )
        cls.disallowed_unit = Unit.objects.create(
            name="g/L", publication_status="published"
        )
        cls.default_basis = MaterialComponent.objects.create(
            name="Dry Matter", publication_status="published"
        )
        cls.property = MaterialProperty.objects.create(
            name="Nitrogen", publication_status="published"
        )
        cls.property.allowed_units.add(cls.allowed_unit)
        cls.property.default_basis_component = cls.default_basis
        cls.property.save(update_fields=["default_basis_component"])

    def test_fk_fields_use_tomselect_autocomplete_fields(self):
        form = MaterialPropertyValueModelForm()

        self.assertIsInstance(form.fields["property"], TomSelectModelChoiceField)
        self.assertIsInstance(form.fields["basis_component"], TomSelectModelChoiceField)
        self.assertIsInstance(form.fields["unit"], TomSelectModelChoiceField)
        self.assertIsInstance(
            form.fields["analytical_method"], TomSelectModelChoiceField
        )

    def test_form_includes_unit_field(self):
        form = MaterialPropertyValueModelForm()
        self.assertIn("unit", form.fields)

    def test_form_includes_basis_component_field(self):
        form = MaterialPropertyValueModelForm()
        self.assertIn("basis_component", form.fields)

    def test_numeric_measurement_fields_use_any_step(self):
        form = MaterialPropertyValueModelForm()

        self.assertEqual(form.fields["average"].widget.attrs.get("step"), "any")
        self.assertEqual(
            form.fields["standard_deviation"].widget.attrs.get("step"), "any"
        )

    def test_standard_deviation_is_optional(self):
        form = MaterialPropertyValueModelForm()

        self.assertFalse(form.fields["standard_deviation"].required)

    def test_standard_deviation_input_is_not_rendered_as_required(self):
        form = MaterialPropertyValueModelForm()

        self.assertNotIn(
            "required",
            str(form["standard_deviation"]),
        )

    def test_form_defaults_unit_from_property_allowed_units(self):
        property_obj = MaterialProperty.objects.create(
            name="Phosphorus", publication_status="published"
        )
        expected_unit = Unit.objects.create(
            name="Kilogram per cubic metre",
            symbol="kg/m³",
            publication_status="published",
        )
        property_obj.allowed_units.add(expected_unit)

        data = QueryDict("", mutable=True)
        data.update(
            {
                "property": property_obj.pk,
                "average": "12.3",
                "standard_deviation": "0.5",
            }
        )
        form = MaterialPropertyValueModelForm(data=data)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["unit"], expected_unit)

    def test_form_rejects_unit_not_in_allowed_units(self):
        data = QueryDict("", mutable=True)
        data.update(
            {
                "property": self.property.pk,
                "unit": self.disallowed_unit.pk,
                "average": "12.3",
                "standard_deviation": "0.5",
            }
        )
        form = MaterialPropertyValueModelForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn("unit", form.errors)

    def test_form_defaults_basis_component_from_property(self):
        data = QueryDict("", mutable=True)
        data.update(
            {
                "property": self.property.pk,
                "unit": self.allowed_unit.pk,
                "average": "12.3",
                "standard_deviation": "0.5",
            }
        )
        form = MaterialPropertyValueModelForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.cleaned_data["basis_component"], self.property.default_basis_component
        )

    def test_form_includes_comment_field(self):
        form = MaterialPropertyValueModelForm()
        self.assertIn("comment", form.fields)

    def test_form_includes_limit_fields(self):
        form = MaterialPropertyValueModelForm()
        for field in ("value_qualifier", "limit_type", "detection_limit"):
            self.assertIn(field, form.fields)


class ComponentMeasurementModelFormTestCase(TestCase):
    def test_form_includes_limit_fields(self):
        form = ComponentMeasurementModelForm()
        for field in ("value_qualifier", "limit_type", "detection_limit"):
            self.assertIn(field, form.fields)
        self.assertEqual(form.fields["detection_limit"].label, "Limit value")

    def test_form_includes_excluded_from_normalization_field(self):
        form = ComponentMeasurementModelForm()

        self.assertIn("excluded_from_normalization", form.fields)

    def test_below_detection_limit_rejects_quantification_and_reporting_limits(self):
        for limit_type in ("loq", "rl"):
            with self.subTest(limit_type=limit_type):
                form = ComponentMeasurementModelForm(
                    data=MultiValueDict(
                        {
                            "value_qualifier": ["below_detection_limit"],
                            "limit_type": [limit_type],
                        }
                    )
                )
                form.is_valid()
                self.assertTrue(form.has_error("limit_type"))

    def test_standard_deviation_is_optional(self):
        form = ComponentMeasurementModelForm()

        self.assertFalse(form.fields["standard_deviation"].required)

    def test_standard_deviation_input_is_not_rendered_as_required(self):
        form = ComponentMeasurementModelForm()

        self.assertNotIn(
            "required",
            str(form["standard_deviation"]),
        )

    def test_unit_choices_are_limited_to_weight_fraction_units(self):
        percent, _ = Unit.objects.update_or_create(
            name="%",
            defaults={"symbol": "percent", "publication_status": "published"},
        )
        g_per_kg = Unit.objects.create(
            name="g/kg", symbol="g/kg", publication_status="published"
        )
        mg_per_l = Unit.objects.create(
            name="mg/L", symbol="mg/L", publication_status="published"
        )
        volume_percent, _ = Unit.objects.update_or_create(
            name="vol%",
            defaults={
                "symbol": "volume_percent",
                "publication_status": "published",
            },
        )

        queryset = ComponentMeasurementModelForm().fields["unit"].queryset

        self.assertIn(percent, queryset)
        self.assertIn(g_per_kg, queryset)
        self.assertNotIn(mg_per_l, queryset)
        self.assertNotIn(volume_percent, queryset)

    def test_bound_form_rejects_submitted_unit_outside_weight_fraction_units(self):
        user = User.objects.create_user(username="unit-submitter")
        mg_per_l = Unit.objects.create(
            name="mg/L", symbol="mg/L", publication_status="published"
        )
        request = RequestFactory().post("/")
        request.user = user
        data = QueryDict(mutable=True)
        data.update({"unit": str(mg_per_l.pk)})

        form = ComponentMeasurementModelForm(data=data, request=request)

        self.assertFalse(form.is_valid())
        self.assertTrue(form.has_error("unit", code="invalid_choice"))


class SampleModelFormTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner")
        cls.owner.user_permissions.add(Permission.objects.get(codename="add_material"))
        substrate_category_name = get_sample_substrate_category_name()
        cls.substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=substrate_category_name,
        )
        cls.other_category, _ = MaterialCategory.objects.get_or_create(
            name="Simple component"
        )

        cls.substrate_material = Material.objects.create(
            name="Food waste mix", owner=cls.owner, publication_status="published"
        )
        cls.substrate_material.categories.add(cls.substrate_category)

        cls.non_substrate_material = Material.objects.create(name="Amino Acids")
        cls.non_substrate_material.categories.add(cls.other_category)

    def setUp(self):
        self.factory = RequestFactory()

    def _build_request(self, user):
        request = self.factory.get("/")
        request.user = user
        return request

    def _sampling_form(self, value, instance=None):
        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Dated sample",
                "material": str(self.substrate_material.pk),
                "standalone": "on",
                "datetime": value,
            }
        )
        return SampleModelForm(
            data=data,
            instance=instance or Sample(owner=self.owner),
            request=self._build_request(self.owner),
        )

    @override_settings(TIME_ZONE="Europe/Berlin", USE_TZ=True)
    def test_sampling_date_input_preserves_supplied_precision_in_default_timezone(self):
        cases = (
            ("2024", "year", datetime(2024, 1, 1)),
            ("2024-08-27", "date", datetime(2024, 8, 27)),
            ("2024-08-27 14:30", "time", datetime(2024, 8, 27, 14, 30)),
            ("2024-08-27T00:00", "time", datetime(2024, 8, 27)),
            ("2024-08-27 14:30:15", "time", datetime(2024, 8, 27, 14, 30, 15)),
        )
        with timezone.override("America/Los_Angeles"):
            for value, precision, expected in cases:
                with self.subTest(value=value):
                    form = self._sampling_form(value)
                    self.assertTrue(form.is_valid(), form.errors)
                    sample = form.save()
                    sample.refresh_from_db()
                    self.assertEqual(sample.datetime_precision, precision)
                    self.assertEqual(
                        sample.datetime,
                        timezone.make_aware(expected, timezone.get_default_timezone()),
                    )
                    edit_form = SampleModelForm(instance=sample)
                    round_trip = self._sampling_form(
                        edit_form.initial["datetime"], sample
                    )
                    self.assertTrue(round_trip.is_valid(), round_trip.errors)
                    self.assertEqual(round_trip.save().datetime_precision, precision)

    def test_sampling_date_rejects_invalid_or_ambiguous_input(self):
        for value in ("2024-08", "27/08/2024", "2024-02-30", "0000", "unknown"):
            with self.subTest(value=value):
                form = self._sampling_form(value)
                self.assertFalse(form.is_valid())
                self.assertIn("datetime", form.errors)

    def _geo_form(self, data_extra=None, instance=None):
        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Geo sample",
                "material": str(self.substrate_material.pk),
                "standalone": "on",
            }
        )
        if data_extra:
            data.update(data_extra)
        return SampleModelForm(
            data=data,
            instance=instance or Sample(owner=self.owner),
            request=self._build_request(self.owner),
        )

    def test_form_has_region_and_site_fields(self):
        form = SampleModelForm(request=self._build_request(self.owner))
        self.assertIn("region", form.fields)
        self.assertIn("site", form.fields)
        self.assertEqual(form.fields["region"].config.url, "region-autocomplete")
        self.assertEqual(form.fields["site"].config.url, "location-autocomplete")
        self.assertFalse(form.fields["region"].required)
        self.assertFalse(form.fields["site"].required)

    def test_form_saves_region_and_site(self):
        region = Region.objects.create(
            name="Brittany", country="FR", publication_status="published"
        )
        site = Location.objects.create(name="Orchard", publication_status="published")
        form = self._geo_form({"region": str(region.pk), "site": str(site.pk)})
        self.assertTrue(form.is_valid(), form.errors)
        sample = form.save()
        self.assertEqual(sample.region_id, region.pk)
        self.assertEqual(sample.site_id, site.pk)

    def test_form_rejects_private_region_and_site_owned_by_others(self):
        other = User.objects.create_user(username="other")
        region = Region.objects.create(name="Hidden region", country="FR", owner=other)
        site = Location.objects.create(name="Hidden site", owner=other)
        form = self._geo_form({"region": str(region.pk), "site": str(site.pk)})
        self.assertFalse(form.is_valid())
        self.assertIn("region", form.errors)
        self.assertIn("site", form.errors)

    def test_form_rejects_site_outside_region(self):
        region = Region.objects.create(
            name="Small region",
            country="DE",
            publication_status="published",
            borders=GeoPolygon.objects.create(
                geom=GEOSGeometry(
                    "MULTIPOLYGON(((0 0, 0 1, 1 1, 1 0, 0 0)))", srid=4326
                )
            ),
        )
        site = Location.objects.create(
            name="Elsewhere",
            geom=Point(5, 5, srid=4326),
            publication_status="published",
        )
        form = self._geo_form({"region": str(region.pk), "site": str(site.pk)})
        self.assertFalse(form.is_valid())
        self.assertIn("site", form.errors)

    def test_maintenance_form_sampling_section_includes_geo_fields(self):
        form = SampleMaintenanceForm(
            fields=["location", "region", "site"],
            instance=Sample(owner=self.owner),
            request=self._build_request(self.owner),
        )
        self.assertIn("location", form.fields)
        self.assertIn("region", form.fields)
        self.assertIn("site", form.fields)

    def test_maintenance_form_drops_site_error_when_section_cannot_edit_geo(self):
        form = SampleMaintenanceForm(
            fields=["name"],
            instance=Sample(owner=self.owner),
            request=self._build_request(self.owner),
        )
        errors = ValidationError({"site": ["outside region"]})
        form._update_errors(errors)
        self.assertFalse(form.errors)

    def test_unchanged_sampling_date_preserves_legacy_timestamp(self):
        for value in (datetime(2024, 8, 27), datetime(2024, 8, 27, 14, 30, 12, 123456)):
            with self.subTest(value=value):
                sample = Sample.objects.create(
                    owner=self.owner,
                    material=self.substrate_material,
                    datetime=timezone.make_aware(
                        value, timezone.get_default_timezone()
                    ),
                )
                original_datetime = sample.datetime
                form = self._sampling_form(
                    SampleModelForm(instance=sample).initial["datetime"], sample
                )
                self.assertTrue(form.is_valid(), form.errors)
                saved = form.save()
                saved.refresh_from_db()
                self.assertEqual(saved.datetime, original_datetime)
                self.assertEqual(saved.datetime_precision, "")

    def test_sampling_date_can_be_cleared(self):
        sample = Sample.objects.create(
            owner=self.owner,
            material=self.substrate_material,
            datetime=timezone.make_aware(datetime(2024, 1, 1)),
            datetime_precision="year",
        )
        form = self._sampling_form("", sample)
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        saved.refresh_from_db()
        self.assertIsNone(saved.datetime)
        self.assertEqual(saved.datetime_precision, "")

    def test_supplied_initial_sampling_datetime_is_not_overridden(self):
        sample = Sample(
            owner=self.owner,
            material=self.substrate_material,
            datetime=timezone.make_aware(datetime(2024, 1, 1)),
            datetime_precision="year",
        )
        for value in ("2025-08-27", "", datetime(2025, 8, 27, 14, 30)):
            with self.subTest(value=value):
                form = SampleModelForm(instance=sample, initial={"datetime": value})
                self.assertEqual(form.initial["datetime"], value)

    def test_distinguishes_sampling_and_analysis_time(self):
        form = SampleModelForm(request=self._build_request(self.owner))

        self.assertEqual(form.fields["datetime"].label, "Sampling date/time")
        self.assertIn("analysis_date", form.fields)
        self.assertEqual(form.fields["analysis_date"].label, "Analysis date/time")
        self.assertEqual(
            form.fields["analysis_date"].widget.input_type, "datetime-local"
        )
        self.assertIn("analysis_laboratory", form.fields)

    def test_sampling_and_analysis_widgets_render_existing_values_in_iso_format(self):
        sample = Sample.objects.create(
            name="Timed sample",
            material=self.substrate_material,
            owner=self.owner,
            datetime=timezone.make_aware(datetime(2024, 3, 5, 9, 30)),
            analysis_date=timezone.make_aware(datetime(2024, 4, 12, 14, 0)),
        )
        form = SampleModelForm(instance=sample, request=self._build_request(self.owner))

        self.assertIn('value="2024-03-05 09:30"', str(form["datetime"]))
        self.assertIn('value="2024-04-12T14:00"', str(form["analysis_date"]))

    def test_material_field_uses_substrate_autocomplete(self):
        form = SampleModelForm(request=self._build_request(self.owner))

        self.assertEqual(
            form.fields["material"].widget.url,
            "sample-substrate-material-autocomplete",
        )
        self.assertEqual(form.fields["material"].label, "Substrate")

    def test_material_is_derived_from_selected_series(self):
        series_material = Material.objects.create(
            name="Series material", owner=self.owner
        )
        with mute_signals(post_save):
            series = SampleSeries.objects.create(
                name="Test series",
                material=series_material,
                owner=self.owner,
                publication_status="published",
            )
        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Series sample",
                "material": str(self.substrate_material.pk),
                "series": str(series.pk),
            }
        )
        form = SampleModelForm(
            data=data,
            instance=Sample(owner=self.owner),
            request=self._build_request(self.owner),
        )

        self.assertTrue(form.is_valid(), form.errors)
        sample = form.save()
        self.assertEqual(sample.material, series_material)

    def test_section_without_series_field_keeps_material_of_existing_series(self):
        series_material = Material.objects.create(
            name="Series material", owner=self.owner
        )
        with mute_signals(post_save):
            series = SampleSeries.objects.create(
                name="Test series", material=series_material, owner=self.owner
            )
            sample = Sample.objects.create(
                name="Series sample",
                owner=self.owner,
                material=series_material,
                series=series,
                standalone=False,
            )
        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Renamed sample",
                "material": str(self.substrate_material.pk),
                "description": "",
            }
        )
        form = SampleMaintenanceForm(
            data=data,
            instance=sample,
            fields=("name", "material", "description"),
            request=self._build_request(self.owner),
        )

        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.name, "Renamed sample")
        self.assertEqual(saved.material, series_material)

    def test_section_without_material_field_adopts_material_of_new_series(self):
        series_material = Material.objects.create(
            name="Series material", owner=self.owner
        )
        with mute_signals(post_save):
            series = SampleSeries.objects.create(
                name="Test series", material=series_material, owner=self.owner
            )
            sample = Sample.objects.create(
                name="Standalone sample",
                owner=self.owner,
                material=self.substrate_material,
                standalone=True,
            )
        data = QueryDict(mutable=True)
        data.update({"series": str(series.pk)})
        form = SampleMaintenanceForm(
            data=data,
            instance=sample,
            fields=("datetime", "location", "standalone", "series", "timestep"),
            request=self._build_request(self.owner),
        )

        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual(saved.series, series)
        self.assertEqual(saved.material, series_material)

    def test_sampling_section_rejects_foreign_published_sample_group(self):
        other = User.objects.create_user(username="sg-other")
        foreign = SampleGroup.objects.create(
            name="Foreign group", owner=other, publication_status="published"
        )
        with mute_signals(post_save):
            sample = Sample.objects.create(
                name="Grouped sample",
                owner=self.owner,
                material=self.substrate_material,
                standalone=True,
            )
        data = QueryDict(mutable=True)
        data.update({"standalone": "on"})
        data.setlist("sample_groups", [str(foreign.pk)])
        form = SampleMaintenanceForm(
            data=data,
            instance=sample,
            fields=("standalone", "sample_groups"),
            request=self._build_request(self.owner),
        )

        self.assertFalse(form.is_valid())
        self.assertIn("sample_groups", form.errors)

    def test_material_field_sets_help_text_and_quick_create_url(self):
        form = SampleModelForm(request=self._build_request(self.owner))

        self.assertEqual(
            form.fields["material"].help_text,
            "Select an existing substrate. If it is not listed, type a new name and press Enter to create it automatically.",
        )
        self.assertEqual(
            form.fields["material"].widget.attrs["data-tomselect-create-url"],
            "/materials/materials/substrates/quick-create/",
        )
        self.assertEqual(
            form.fields["material"].widget.attrs["data-tomselect-create-payload-key"],
            "name",
        )
        self.assertIn("js/tomselect_inline_create.min.js", str(form.media))

    def test_create_enabled_multiple_choice_field_includes_inline_create_media(self):
        field = CreateEnabledTomSelectModelMultipleChoiceField(
            config=TomSelectConfig(url="sampleseries-autocomplete", create=True),
            required=False,
        )

        self.assertIn("js/tomselect_inline_create.min.js", str(field.widget.media))

    def test_material_queryset_only_contains_substrate_materials(self):
        form = SampleModelForm(request=self._build_request(self.owner))
        material_queryset = form.fields["material"].queryset

        self.assertIn(self.substrate_material, material_queryset)
        self.assertNotIn(self.non_substrate_material, material_queryset)

    def test_material_queryset_preserves_existing_material_on_edit(self):
        sample = Sample.objects.create(
            owner=self.owner, material=self.non_substrate_material
        )

        form = SampleModelForm(
            instance=sample,
            request=self._build_request(self.owner),
        )
        material_queryset = form.fields["material"].queryset

        self.assertIn(self.substrate_material, material_queryset)
        self.assertIn(self.non_substrate_material, material_queryset)


class SampleGroupModelFormTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="group-form-owner")
        cls.owner.user_permissions.add(Permission.objects.get(codename="change_sample"))
        cls.other = User.objects.create_user(username="group-form-other")
        cls.material = Material.objects.create(
            name="Group member material", owner=cls.owner
        )
        cls.sample1 = Sample.objects.create(
            name="Member one",
            material=cls.material,
            owner=cls.owner,
            publication_status="private",
        )
        cls.sample2 = Sample.objects.create(
            name="Member two", material=cls.material, owner=cls.owner
        )
        cls.foreign_private_sample = Sample.objects.create(
            name="Foreign member",
            material=cls.material,
            owner=cls.other,
            publication_status="private",
        )
        cls.foreign_published_sample = Sample.objects.create(
            name="Foreign published member",
            material=cls.material,
            owner=cls.other,
            publication_status="published",
        )

    def setUp(self):
        self.factory = RequestFactory()

    def _form(self, data=None, user=None, **kwargs):
        request = self.factory.get("/")
        request.user = user or self.owner
        return SampleGroupModelForm(data=data, request=request, **kwargs)

    def test_exposes_exact_editable_fields(self):
        form = self._form()

        self.assertEqual(
            list(form.Meta.fields), ["name", "kind", "description", "sources"]
        )
        self.assertEqual(
            set(form.fields),
            {"name", "kind", "samples", "description", "sources"},
        )

    def test_saves_samples_on_create(self):
        data = QueryDict(mutable=True)
        data.update({"name": "Populated group", "kind": "study"})
        data.setlist("samples", [str(self.sample1.pk), str(self.sample2.pk)])
        form = self._form(data=data)

        self.assertTrue(form.is_valid(), form.errors)
        group = form.save()

        self.assertCountEqual(group.samples.all(), [self.sample1, self.sample2])

    def test_update_replaces_samples(self):
        group = SampleGroup.objects.create(name="Editable group", owner=self.owner)
        self.sample1.sample_groups.add(group)
        data = QueryDict(mutable=True)
        data.update({"name": "Editable group", "kind": "study"})
        data.setlist("samples", [str(self.sample2.pk)])
        form = self._form(data=data, instance=group)

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertCountEqual(group.samples.all(), [self.sample2])

    def test_initial_contains_current_members(self):
        group = SampleGroup.objects.create(name="Editable group", owner=self.owner)
        self.sample1.sample_groups.add(group)

        form = self._form(instance=group)

        self.assertIn(self.sample1, form.initial["samples"])

    def test_rejects_other_users_private_sample(self):
        data = QueryDict(mutable=True)
        data.update({"name": "Bad group", "kind": "study"})
        data.setlist("samples", [str(self.foreign_private_sample.pk)])
        form = self._form(data=data)

        self.assertFalse(form.is_valid())
        self.assertIn("samples", form.errors)

    def test_choices_exclude_foreign_private_samples(self):
        form = self._form()

        queryset = form.fields["samples"].queryset
        self.assertIn(self.sample1, queryset)
        self.assertNotIn(self.foreign_private_sample, queryset)

    def test_choices_exclude_foreign_published_samples(self):
        form = self._form()

        self.assertNotIn(self.foreign_published_sample, form.fields["samples"].queryset)

    def test_rejects_other_users_published_sample(self):
        data = QueryDict(mutable=True)
        data.update({"name": "Bad group", "kind": "study"})
        data.setlist("samples", [str(self.foreign_published_sample.pk)])
        form = self._form(data=data)

        self.assertFalse(form.is_valid())
        self.assertIn("samples", form.errors)

    def test_admin_staff_may_add_other_users_private_sample(self):
        staff = User.objects.create_user(username="group-form-staff", is_staff=True)
        staff.user_permissions.add(
            Permission.objects.get(codename="administer_objects"),
            Permission.objects.get(codename="change_sample"),
        )
        data = QueryDict(mutable=True)
        data.update({"name": "Staff group", "kind": "study"})
        data.setlist("samples", [str(self.foreign_private_sample.pk)])
        form = self._form(data=data, user=staff)

        self.assertTrue(form.is_valid(), form.errors)
        group = form.save()

        self.assertCountEqual(group.samples.all(), [self.foreign_private_sample])

    def test_staff_editor_cannot_attach_foreign_published_sample(self):
        """A staff user with a group editor grant and only the group change
        capability gets no editable-sample choices and cannot submit a
        foreign published sample."""
        staff = User.objects.create_user(username="group-form-staff", is_staff=True)
        staff.user_permissions.add(
            Permission.objects.get(codename="change_samplegroup")
        )
        group = SampleGroup.objects.create(name="Staff group", owner=self.owner)
        ObjectEditorGrant.objects.create(content_object=group, editor=staff)
        staff = User.objects.get(pk=staff.pk)

        form = self._form(user=staff, instance=group)
        self.assertNotIn(self.foreign_published_sample, form.fields["samples"].queryset)

        data = QueryDict(mutable=True)
        data.update({"name": "Staff group", "kind": "study"})
        data.setlist("samples", [str(self.foreign_published_sample.pk)])
        bound = self._form(data=data, user=staff, instance=group)

        self.assertFalse(bound.is_valid())
        self.assertIn("samples", bound.errors)

    def test_update_preserves_members_editor_cannot_manage(self):
        group = SampleGroup.objects.create(name="Editable group", owner=self.owner)
        self.foreign_published_sample.sample_groups.add(group)
        self.sample1.sample_groups.add(group)
        data = QueryDict(mutable=True)
        data.update({"name": "Editable group", "kind": "study"})
        data.setlist("samples", [str(self.sample2.pk)])
        form = self._form(data=data, instance=group)

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertCountEqual(
            group.samples.all(), [self.sample2, self.foreign_published_sample]
        )

    def test_update_preselects_only_editable_members(self):
        group = SampleGroup.objects.create(name="Editable group", owner=self.owner)
        self.foreign_published_sample.sample_groups.add(group)
        self.sample1.sample_groups.add(group)
        form = self._form(instance=group)

        self.assertCountEqual(form.initial["samples"], [self.sample1])


class SampleModelFormSampleGroupsTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="group-form-owner")
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="change_samplegroup")
        )
        cls.other = User.objects.create_user(username="group-form-other")
        cls.substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=get_sample_substrate_category_name()
        )
        cls.material = Material.objects.create(
            name="Group form substrate",
            owner=cls.owner,
            publication_status="published",
        )
        cls.material.categories.add(cls.substrate_category)
        cls.group1 = SampleGroup.objects.create(name="Group One", owner=cls.owner)
        cls.group2 = SampleGroup.objects.create(name="Group Two", owner=cls.owner)
        cls.inaccessible_group = SampleGroup.objects.create(
            name="Other private group",
            owner=cls.other,
            publication_status="private",
        )
        cls.foreign_published_group = SampleGroup.objects.create(
            name="Other published group",
            owner=cls.other,
            publication_status="published",
        )

    def setUp(self):
        self.factory = RequestFactory()

    def _request(self, user):
        request = self.factory.get("/")
        request.user = user
        return request

    def _form(self, data, **kwargs):
        return SampleModelForm(data=data, request=self._request(self.owner), **kwargs)

    def test_saves_multiple_sample_groups_independently_of_series(self):
        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Grouped sample",
                "material": str(self.material.pk),
                "standalone": "on",
            }
        )
        data.setlist("sample_groups", [str(self.group1.pk), str(self.group2.pk)])
        form = self._form(data=data)

        self.assertTrue(form.is_valid(), form.errors)
        sample = form.save()

        self.assertCountEqual(sample.sample_groups.all(), [self.group1, self.group2])
        self.assertIsNone(sample.series)

    def test_sample_groups_saved_alongside_series(self):
        series = SampleSeries.objects.create(
            material=self.material,
            owner=self.owner,
            publication_status="published",
        )
        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Grouped series sample",
                "material": str(self.material.pk),
                "series": str(series.pk),
            }
        )
        data.setlist("sample_groups", [str(self.group1.pk)])
        form = self._form(data=data)

        self.assertTrue(form.is_valid(), form.errors)
        sample = form.save()

        self.assertEqual(sample.series, series)
        self.assertCountEqual(sample.sample_groups.all(), [self.group1])

    def test_inaccessible_private_groups_are_absent_from_choices(self):
        form = self._form(data=None)

        queryset = form.fields["sample_groups"].queryset
        self.assertIn(self.group1, queryset)
        self.assertNotIn(self.inaccessible_group, queryset)

    def test_staff_with_only_change_sample_cannot_add_foreign_group(self):
        """A staff user holding only the sample change capability sees no
        editable group choices and cannot attach a foreign group."""
        staff = User.objects.create_user(username="group-form-staff", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="change_sample"))
        form = SampleModelForm(request=self._request(staff))

        queryset = form.fields["sample_groups"].queryset
        self.assertNotIn(self.group1, queryset)
        self.assertNotIn(self.foreign_published_group, queryset)

        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Staff grouped sample",
                "material": str(self.material.pk),
                "standalone": "on",
            }
        )
        data.setlist("sample_groups", [str(self.foreign_published_group.pk)])
        bound = SampleModelForm(data=data, request=self._request(staff))

        self.assertFalse(bound.is_valid())
        self.assertIn("sample_groups", bound.errors)

    def test_visible_but_not_editable_groups_are_absent_from_choices(self):
        form = self._form(data=None)

        queryset = form.fields["sample_groups"].queryset
        self.assertNotIn(self.foreign_published_group, queryset)

    def test_form_without_request_exposes_no_group_choices(self):
        form = SampleModelForm()

        self.assertFalse(form.fields["sample_groups"].queryset.exists())

    def test_submitted_foreign_published_group_is_rejected(self):
        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Grouped sample",
                "material": str(self.material.pk),
                "standalone": "on",
            }
        )
        data.setlist("sample_groups", [str(self.foreign_published_group.pk)])
        form = self._form(data=data)

        self.assertFalse(form.is_valid())
        self.assertIn("sample_groups", form.errors)

    def test_update_preselects_only_editable_groups(self):
        sample = Sample.objects.create(
            name="Grouped sample",
            material=self.material,
            owner=self.owner,
            standalone=True,
        )
        sample.sample_groups.add(self.group1, self.foreign_published_group)
        form = self._form(data=None, instance=sample)

        self.assertCountEqual(form.initial["sample_groups"], [self.group1])

    def test_update_preserves_memberships_editor_cannot_manage(self):
        sample = Sample.objects.create(
            name="Grouped sample",
            material=self.material,
            owner=self.owner,
            standalone=True,
        )
        sample.sample_groups.add(self.group1, self.foreign_published_group)
        data = QueryDict(mutable=True)
        data.update(
            {
                "name": "Grouped sample",
                "material": str(self.material.pk),
                "standalone": "on",
            }
        )
        data.setlist("sample_groups", [str(self.group2.pk)])
        form = self._form(data=data, instance=sample)

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertCountEqual(
            sample.sample_groups.all(), [self.group2, self.foreign_published_group]
        )

    def test_maintenance_form_preselects_editable_groups_on_reopen(self):
        sample = Sample.objects.create(
            name="Grouped sample",
            material=self.material,
            owner=self.owner,
            standalone=True,
        )
        sample.sample_groups.add(self.group1, self.foreign_published_group)
        form = SampleMaintenanceForm(
            instance=sample,
            fields=("standalone", "sample_groups"),
            request=self._request(self.owner),
        )

        self.assertCountEqual(form.initial["sample_groups"], [self.group1])
        self.assertEqual(
            form.fields["sample_groups"].workspace_options,
            [{"value": str(self.group1.pk), "label": self.group1.name}],
        )


class ComponentGroupModelFormTestCase(TestCase):
    def test_is_compositional_field_can_be_disabled(self):
        form = ComponentGroupModelForm(
            data={
                "name": "Non-compositional group",
                "description": "",
                "is_compositional": False,
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        group = form.save()

        self.assertFalse(group.is_compositional)
