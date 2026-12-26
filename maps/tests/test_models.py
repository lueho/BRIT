import contextlib
import logging

from django.contrib.gis.geos import GEOSGeometry, Point
from django.db import connection, models
from django.db.models import QuerySet
from django.test import TestCase
from django.urls import reverse

from bibliography.models import Source
from maps.models import GeoPolygon
from utils.properties.models import PropertyBase, Unit

from ..models import (
    Catchment,
    CategoricalAttribute,
    GeoDataset,
    GeoDatasetColumnPolicy,
    GeoDatasetRuntimeConfiguration,
    LauRegion,
    NutsRegion,
    NutsVintage,
    Region,
    RegionAttributeTextValue,
    RegionAttributeValue,
    RegionProperty,
    region_for_point,
)


@contextlib.contextmanager
def assert_no_warning(logger_name, msg_contains):
    """Assert that no warning containing msg_contains is logged."""
    logger = logging.getLogger(logger_name)
    handler = logging.StreamHandler()
    handler.setLevel(logging.WARNING)
    records = []
    handler.handle = lambda record: records.append(record)
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        for record in records:
            if msg_contains in record.getMessage():
                raise AssertionError(
                    f"Unexpected warning logged: {record.getMessage()}"
                )


class RegionTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        country_wkt = "MULTIPOLYGON(((0 0, 0 1, 1 1, 1 0, 0 0)))"
        cls.country_borders = GeoPolygon.objects.create(
            geom=GEOSGeometry(country_wkt, srid=4326)
        )
        cls.country_region = NutsRegion.objects.create(
            name="Country", levl_code=0, cntr_code="DE", borders=cls.country_borders
        )

        # Create a catchment polygon that is almost entirely within the country.
        # Its coordinates are chosen so that without the buffer it might not be strictly contained,
        # but with the buffer (0.001°) the geometry becomes fully contained.
        catchment_wkt = (
            "MULTIPOLYGON((("
            "0 0, "  # bottom left
            "0 1, "  # top left
            "1 1, "  # top right (inside)
            "1.004 0.5, "  # tiny bump to the right (outside)
            "1 0, "  # bottom right (inside)
            "0 0"  # close the ring
            ")))"
        )
        cls.catchment_borders = GeoPolygon.objects.create(
            geom=GEOSGeometry(catchment_wkt, srid=4326)
        )

    def test_region_geom(self):
        self.assertEqual(self.country_borders.geom, self.country_region.geom)

    def test_publication_status_name_index_preserves_region_ordering(self):
        self.assertEqual(Region._meta.ordering, ["name", "id"])
        indexes = [
            index
            for index in Region._meta.indexes
            if index.fields == ["publication_status", "name"]
        ]
        self.assertEqual(len(indexes), 1)
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT indexdef
                FROM pg_indexes
                WHERE schemaname = current_schema()
                    AND tablename = 'maps_region'
                    AND indexname = %s
                """,
                [indexes[0].name],
            )
            index_definition = cursor.fetchone()
        self.assertIsNotNone(index_definition)
        self.assertTrue(index_definition[0].endswith("(publication_status, name)"))

    def test_country_field_automatically_set(self):
        catchment_region = Region.objects.create(
            name="Catchment Region", borders=self.catchment_borders
        )
        self.assertEqual(
            "DE",
            catchment_region.country,
        )


class RegionForPointTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.inner_borders = GeoPolygon.objects.create(
            geom=GEOSGeometry("MULTIPOLYGON(((0 0, 0 1, 1 1, 1 0, 0 0)))", srid=4326)
        )
        cls.outer_borders = GeoPolygon.objects.create(
            geom=GEOSGeometry(
                "MULTIPOLYGON(((-1 -1, -1 2, 2 2, 2 -1, -1 -1)))", srid=4326
            )
        )
        cls.lau_borders = GeoPolygon.objects.create(
            geom=GEOSGeometry(
                "MULTIPOLYGON(((0.1 0.1, 0.1 0.4, 0.4 0.4, 0.4 0.1, 0.1 0.1)))",
                srid=4326,
            )
        )
        cls.nuts3 = NutsRegion.objects.create(
            name="Inner NUTS",
            levl_code=3,
            cntr_code="DE",
            nuts_id="DEZZZ",
            borders=cls.inner_borders,
        )
        cls.lau = LauRegion.objects.create(
            name="Inner LAU",
            cntr_code="DE",
            lau_id="00999999",
            borders=cls.lau_borders,
        )

    def test_returns_none_for_none_geometry(self):
        self.assertIsNone(region_for_point(None))

    def test_returns_none_when_nothing_covers_the_point(self):
        self.assertIsNone(region_for_point(Point(50, 50, srid=4326)))

    def test_prefers_lau_over_nuts(self):
        self.assertEqual(region_for_point(Point(0.2, 0.2, srid=4326)).pk, self.lau.pk)

    def test_falls_back_to_nuts_when_no_lau_covers(self):
        self.assertEqual(region_for_point(Point(0.8, 0.8, srid=4326)).pk, self.nuts3.pk)

    def test_resolves_point_on_region_boundary(self):
        self.assertEqual(region_for_point(Point(0, 0.5, srid=4326)).pk, self.nuts3.pk)

    def test_resolves_point_on_lau_boundary(self):
        self.assertEqual(region_for_point(Point(0.1, 0.2, srid=4326)).pk, self.lau.pk)

    def test_prefers_deepest_nuts_level(self):
        nuts0 = NutsRegion.objects.create(
            name="Country",
            levl_code=0,
            cntr_code="DE",
            nuts_id="DEZ",
            borders=self.outer_borders,
        )
        result = region_for_point(Point(0.8, 0.8, srid=4326))
        self.assertEqual(result.pk, self.nuts3.pk)
        self.assertNotEqual(result.pk, nuts0.pk)

    def test_ignores_regions_outside_the_default_vintage(self):
        other_vintage = NutsVintage.objects.create(year=2016)
        NutsRegion.objects.create(
            name="Old Inner NUTS",
            levl_code=3,
            cntr_code="DE",
            nuts_id="DEYYY",
            version=other_vintage,
            borders=self.inner_borders,
        )
        # Still resolves to the default-vintage LAU/NUTS, not the 2016 one.
        result = region_for_point(Point(0.8, 0.8, srid=4326))
        self.assertEqual(result.pk, self.nuts3.pk)


class CatchmentPostDeleteTestCase(TestCase):
    def setUp(self):
        self.region = Region.objects.create(name="Test Region To Delete")
        self.fix_region = Region.objects.create(name="Test Region To Stay")
        self.catchment = Catchment.objects.create(
            name="Test Catchment", type="custom", region=self.region
        )
        self.catchment_2 = Catchment.objects.create(
            name="Test Catchment 2", type="administrative", region=self.fix_region
        )

    def test_after_deleting_catchment_unused_custom_region_is_also_deleted(self):
        self.catchment.delete()
        with self.assertRaises(Region.DoesNotExist):
            Region.objects.get(name="Test Region To Delete")

    def test_non_custom_regions_are_exempted_from_deletion(self):
        self.catchment_2.delete()
        Region.objects.get(name="Test Region To Stay")


class GeoDatasetModelTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.region = Region.objects.create(name="Test Region")

    def test_get_map_url_uses_dataset_scoped_map_route(self):
        dataset = GeoDataset.objects.create(name="Dataset", region=self.region)

        self.assertEqual(
            dataset.get_map_url(),
            reverse("geodataset-map", kwargs={"pk": dataset.pk}),
        )

    def test_get_features_api_basename_prefers_explicit_field(self):
        dataset = GeoDataset.objects.create(
            name="Dataset",
            region=self.region,
            model_name="NutsRegion",
        )
        GeoDatasetRuntimeConfiguration.objects.create(
            dataset=dataset,
            features_api_basename="api-custom-dataset",
        )

        self.assertEqual(dataset.get_features_api_basename(), "api-custom-dataset")

    def test_get_features_api_basename_falls_back_to_runtime_model_name(self):
        dataset = GeoDataset.objects.create(name="Dataset", region=self.region)
        GeoDatasetRuntimeConfiguration.objects.create(
            dataset=dataset,
            backend_type="django_model",
            runtime_model_name="NutsRegion",
        )

        self.assertEqual(dataset.get_features_api_basename(), "api-nuts-region")

    def test_column_policy_helpers_return_allowlisted_columns(self):
        dataset = GeoDataset.objects.create(name="Dataset", region=self.region)
        GeoDatasetColumnPolicy.objects.create(
            dataset=dataset,
            column_name="name",
            is_visible=True,
            is_searchable=True,
        )
        GeoDatasetColumnPolicy.objects.create(
            dataset=dataset,
            column_name="category",
            is_visible=True,
            is_filterable=True,
            is_exportable=True,
        )

        self.assertEqual(dataset.get_visible_columns(), ["category", "name"])
        self.assertEqual(dataset.get_filterable_columns(), ["category"])
        self.assertEqual(dataset.get_searchable_columns(), ["name"])
        self.assertEqual(dataset.get_exportable_columns(), ["category"])


class CatchmentPedigreeTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        region = Region.objects.create(name="Test Region")
        cls.catchment = Catchment.objects.create(name="Test Catchment", region=region)
        cls.child_catchment_1 = Catchment.objects.create(
            name="Child 1", parent=cls.catchment
        )
        cls.child_catchment_2 = Catchment.objects.create(
            name="Child 2", parent=cls.catchment
        )
        cls.grandchild_catchment_1_1 = Catchment.objects.create(
            name="Grandchild 1 1", parent=cls.child_catchment_1
        )
        cls.grandchild_catchment_1_2 = Catchment.objects.create(
            name="Grandchild 1 2", parent=cls.child_catchment_1
        )
        cls.grandchild_catchment_2_1 = Catchment.objects.create(
            name="Grandchild 2 1", parent=cls.child_catchment_2
        )
        cls.great_grandchild_catchment_1_1_1 = Catchment.objects.create(
            name="Great Grandchild 1 1 1", parent=cls.grandchild_catchment_1_1
        )
        cls.great_grandchild_catchment_2_1_1 = Catchment.objects.create(
            name="Great Grandchild 2 1 1", parent=cls.grandchild_catchment_2_1
        )
        cls.unrelated_catchment = Catchment.objects.create(
            name="Unrelated Catchment", region=region
        )

    def test_downstream_pedigree_returns_catchment_queryset(self):
        pedigree = self.catchment.descendants(include_self=True)
        self.assertIsInstance(pedigree, QuerySet)
        self.assertEqual(pedigree.model, Catchment)

    def test_downstream_pedigree_includes_self(self):
        pedigree = self.catchment.descendants(include_self=True)
        self.assertIn(self.catchment, pedigree)

    def test_downstream_pedigree_includes_children(self):
        pedigree = self.catchment.descendants(include_self=True)
        self.assertIn(self.child_catchment_1, pedigree)
        self.assertIn(self.child_catchment_2, pedigree)

    def test_downstream_pedigree_includes_grandchildren_of_all_children(self):
        pedigree = self.catchment.descendants(include_self=True)
        self.assertIn(self.grandchild_catchment_1_1, pedigree)
        self.assertIn(self.grandchild_catchment_1_2, pedigree)
        self.assertIn(self.grandchild_catchment_2_1, pedigree)

    def test_downstream_pedigree_includes_great_grandchildren_of_all_grandchildren(
        self,
    ):
        pedigree = self.catchment.descendants(include_self=True)
        self.assertIn(self.great_grandchild_catchment_1_1_1, pedigree)
        self.assertIn(self.great_grandchild_catchment_2_1_1, pedigree)

    def test_downstream_pedigree_excludes_unrelated_catchment(self):
        pedigree = self.catchment.descendants(include_self=True)
        self.assertNotIn(self.unrelated_catchment, pedigree)


class RegionAttributeValueMeasurementTestCase(TestCase):
    def test_shared_numeric_measurement_properties_are_available(self):
        region = Region.objects.create(name="Test Region")
        region_property = RegionProperty.objects.create(
            name="Population density",
        )
        value = RegionAttributeValue.objects.create(
            region=region,
            property=region_property,
            value=123.321,
            standard_deviation=1.25,
        )

        self.assertEqual(value.measurement_name, region_property.name)
        self.assertIsNone(value.measurement_unit_label)
        self.assertEqual(value.display_average, value.value)
        self.assertEqual(value.display_standard_deviation, value.standard_deviation)

    def test_save_assigns_matching_unit_from_property(self):
        region = Region.objects.create(name="Test Region")
        region_property = RegionProperty.objects.create(
            name="Population density",
        )
        unit = Unit.objects.create(
            name="People per square kilometre",
            symbol="1/km²",
        )
        region_property.allowed_units.add(unit)

        value = RegionAttributeValue.objects.create(
            region=region,
            property=region_property,
            value=123.321,
        )

        self.assertEqual(value.unit, unit)
        self.assertEqual(value.measurement_unit_label, unit.name)

    def test_save_leaves_unit_empty_when_property_has_no_allowed_units(self):
        value = RegionAttributeValue.objects.create(
            region=Region.objects.create(name="Test Region"),
            property=RegionProperty.objects.create(name="Area"),
            value=123.321,
        )

        self.assertIsNone(value.unit)

    def test_value_level_unit_takes_precedence_over_property_unit(self):
        region = Region.objects.create(name="Test Region")
        region_property = RegionProperty.objects.create(
            name="Population density",
        )
        region_property.allowed_units.add(
            Unit.objects.create(name="inhabitants", symbol="cap")
        )
        unit = Unit.objects.create(name="1/km²", symbol="1/km²")
        value = RegionAttributeValue.objects.create(
            region=region,
            property=region_property,
            unit=unit,
            value=123.321,
        )

        self.assertEqual(value.measurement_unit_label, unit.name)

    def test_sources_m2m_is_available_for_provenance(self):
        source = Source.objects.create(title="Regional statistics yearbook")
        value = RegionAttributeValue.objects.create(
            region=Region.objects.create(name="Test Region"),
            property=RegionProperty.objects.create(name="Population density"),
            value=123.321,
        )

        value.sources.add(source)

        self.assertQuerySetEqual(value.sources.all(), [source])


class PropertyBaseUnitContractTestCase(TestCase):
    def test_no_property_base_subclass_uses_unit_charfield(self):
        offenders = [
            subclass.__name__
            for subclass in PropertyBase.__subclasses__()
            if any(
                field.name == "unit" and isinstance(field, models.CharField)
                for field in subclass._meta.get_fields()
            )
        ]

        self.assertEqual(offenders, [])


class RegionPropertyBaseContractTestCase(TestCase):
    def test_region_property_uses_shared_property_base_contract(self):
        region_property = RegionProperty.objects.create(
            name="Population density",
        )

        self.assertIsInstance(region_property, PropertyBase)

    def test_str_of_unsaved_region_property_returns_name(self):
        region_property = RegionProperty(name="Population density")

        self.assertEqual(str(region_property), "Population density")

    def test_str_lists_allowed_units(self):
        region_property = RegionProperty.objects.create(name="Population density")
        unit = Unit.objects.create(name="1/km²", symbol="1/km²")
        region_property.allowed_units.add(unit)

        self.assertEqual(str(region_property), "Population density [1/km²]")


class RegionAttributeTextValueCategoricalAttributeTestCase(TestCase):
    def test_text_values_use_separate_categorical_attribute_definition(self):
        region = Region.objects.create(name="Test Region")
        categorical_attribute = CategoricalAttribute.objects.create(
            name="Urban rural remoteness"
        )
        value = RegionAttributeTextValue.objects.create(
            region=region,
            categorical_attribute=categorical_attribute,
            value="intermediate, close to a city",
        )

        self.assertEqual(value.categorical_attribute.name, "Urban rural remoteness")


class LauCatchmentParentSignalTestCase(TestCase):
    """Regression test: LAU catchments must get the correct tree parent on creation.

    When a LAU catchment is created its ``parent_id`` must point to the
    *Catchment* wrapping the NUTS parent region, not to the NutsRegion row PK
    (which lives in a separate ID space and may coincide with an unrelated
    Catchment PK).
    """

    @classmethod
    def setUpTestData(cls):
        nuts0 = NutsRegion.objects.create(
            nuts_id="ZZ", levl_code=0, name_latn="Test Country"
        )
        nuts1 = NutsRegion.objects.create(
            nuts_id="ZZ1", levl_code=1, name_latn="Test Region 1", parent=nuts0
        )
        nuts3 = NutsRegion.objects.create(
            nuts_id="ZZ123", levl_code=3, name_latn="Test Region 3", parent=nuts1
        )
        cls.nuts3_catchment = Catchment.objects.create(
            name="NUTS3 Catchment", region=nuts3.region_ptr, type="nuts"
        )
        lau = LauRegion.objects.create(
            lau_id="ZZ00001", lau_name="Test Municipality", nuts_parent=nuts3
        )
        cls.lau_catchment = Catchment.objects.create(region=lau.region_ptr, type="lau")

    def test_lau_catchment_parent_is_nuts3_catchment(self):
        self.lau_catchment.refresh_from_db()
        self.assertEqual(self.lau_catchment.parent_id, self.nuts3_catchment.pk)

    def test_lau_catchment_is_descendant_of_nuts3_catchment(self):
        self.lau_catchment.refresh_from_db()
        descendants = list(self.nuts3_catchment.descendants(include_self=True))
        self.assertIn(self.lau_catchment, descendants)


class CustomCatchmentParentMismatchSignalTestCase(TestCase):
    """A warning is logged when a custom catchment has negligible spatial
    overlap (< 1% of the smaller geometry's area) with its tree parent.

    Custom catchments (e.g. waste-management associations) may legitimately
    partially overlap their parent, but a sliver-level overlap means the
    parent assignment is wrong.  The signal warns non-blocking so the save
    still succeeds.
    """

    @classmethod
    def setUpTestData(cls):
        cls.parent_region = Region.objects.create(
            name="Parent Region",
            country="DE",
            type="nuts",
            borders=GeoPolygon.objects.create(
                geom=GEOSGeometry(
                    "MULTIPOLYGON(((0 0, 0 1, 1 1, 1 0, 0 0)))", srid=4326
                )
            ),
        )
        cls.parent_catchment = Catchment.objects.create(
            name="Parent NUTS",
            type="nuts",
            region=cls.parent_region,
        )

    def test_warning_logged_when_custom_catchment_has_negligible_overlap(self):
        outside_region = Region.objects.create(
            name="Outside Region",
            country="DE",
            type="custom",
            borders=GeoPolygon.objects.create(
                geom=GEOSGeometry(
                    "MULTIPOLYGON(((2 2, 2 3, 3 3, 3 2, 2 2)))", srid=4326
                )
            ),
        )
        with self.assertLogs("maps.signals", level="WARNING") as cm:
            Catchment.objects.create(
                name="Outside Custom",
                type="custom",
                parent=self.parent_catchment,
                region=outside_region,
            )
        self.assertIn("spatial overlap with", "\n".join(cm.output))

    def test_no_warning_when_custom_catchment_substantially_overlaps_parent(self):
        inside_region = Region.objects.create(
            name="Inside Region",
            country="DE",
            type="custom",
            borders=GeoPolygon.objects.create(
                geom=GEOSGeometry(
                    "MULTIPOLYGON(((0.1 0.1, 0.1 0.9, 0.9 0.9, 0.9 0.1, 0.1 0.1)))",
                    srid=4326,
                )
            ),
        )
        with assert_no_warning("maps.signals", "spatial overlap with"):
            Catchment.objects.create(
                name="Inside Custom",
                type="custom",
                parent=self.parent_catchment,
                region=inside_region,
            )

    def test_no_warning_for_non_custom_catchment(self):
        admin_region = Region.objects.create(
            name="Admin Region",
            country="DE",
            type="administrative",
            borders=GeoPolygon.objects.create(
                geom=GEOSGeometry(
                    "MULTIPOLYGON(((2 2, 2 3, 3 3, 3 2, 2 2)))", srid=4326
                )
            ),
        )
        with assert_no_warning("maps.signals", "spatial overlap with"):
            Catchment.objects.create(
                name="Admin Child",
                type="administrative",
                parent=self.parent_catchment,
                region=admin_region,
            )


class NutsRegionTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        nuts0 = NutsRegion.objects.create(
            nuts_id="UK", levl_code=0, name_latn="United Kingdom"
        )
        nuts1 = NutsRegion.objects.create(
            nuts_id="UKH", levl_code=1, name_latn="East of England", parent=nuts0
        )
        nuts2 = NutsRegion.objects.create(
            nuts_id="UKH1", levl_code=2, name_latn="East Anglia", parent=nuts1
        )
        NutsRegion.objects.create(
            nuts_id="UKH2",
            levl_code=2,
            name_latn="Bedfordshire and Hertfordshire",
            parent=nuts1,
        )
        NutsRegion.objects.create(
            nuts_id="UKH11", levl_code=3, name_latn="Peterborough", parent=nuts2
        )
        nuts3 = NutsRegion.objects.create(
            nuts_id="UKH14", levl_code=3, name_latn="Suffolk", parent=nuts2
        )
        LauRegion.objects.create(
            lau_id="E07000200", lau_name="Babergh", nuts_parent=nuts3
        )
        LauRegion.objects.create(
            lau_id="E07000202", lau_name="Ipswich", nuts_parent=nuts3
        )

    def setUp(self):
        pass

    def test_pedigree_starting_from_lvl_0(self):
        region = NutsRegion.objects.get(levl_code=0)
        expected = {
            "qs_0": NutsRegion.objects.filter(levl_code=0),
            "qs_1": NutsRegion.objects.filter(levl_code=1),
            "qs_2": NutsRegion.objects.filter(levl_code=2),
            "qs_3": NutsRegion.objects.filter(levl_code=3),
        }
        pedigree = region.pedigree
        self.assertEqual(set(pedigree.keys()), set(expected.keys()))
        for key, value in pedigree.items():
            self.assertIsInstance(value, QuerySet)
            self.assertEqual(set(pedigree[key]), set(expected[key]))

    def test_pedigree_starting_from_lvl_1(self):
        region = NutsRegion.objects.get(levl_code=1)
        expected = {
            "qs_0": NutsRegion.objects.filter(levl_code=0),
            "qs_1": NutsRegion.objects.filter(levl_code=1),
            "qs_2": NutsRegion.objects.filter(levl_code=2),
            "qs_3": NutsRegion.objects.filter(levl_code=3),
        }
        pedigree = region.pedigree
        self.assertEqual(set(pedigree.keys()), set(expected.keys()))
        for key, value in pedigree.items():
            self.assertIsInstance(value, QuerySet)
            self.assertEqual(set(pedigree[key]), set(expected[key]))

    def test_pedigree_starting_from_lvl_2(self):
        region = NutsRegion.objects.get(nuts_id="UKH1")
        expected = {
            "qs_0": NutsRegion.objects.filter(nuts_id="UK"),
            "qs_1": NutsRegion.objects.filter(nuts_id="UKH"),
            "qs_2": NutsRegion.objects.filter(nuts_id="UKH1"),
            "qs_3": NutsRegion.objects.filter(levl_code=3),
        }
        pedigree = region.pedigree
        self.assertEqual(set(pedigree.keys()), set(expected.keys()))
        for key, value in pedigree.items():
            self.assertIsInstance(value, QuerySet)
            self.assertEqual(set(pedigree[key]), set(expected[key]))

    def test_pedigree_starting_from_lvl_3(self):
        region = NutsRegion.objects.get(nuts_id="UKH14")
        expected = {
            "qs_0": NutsRegion.objects.filter(nuts_id="UK"),
            "qs_1": NutsRegion.objects.filter(nuts_id="UKH"),
            "qs_2": NutsRegion.objects.filter(nuts_id="UKH1"),
            "qs_3": NutsRegion.objects.filter(nuts_id="UKH14"),
            "qs_4": LauRegion.objects.all(),
        }
        pedigree = region.pedigree
        self.assertEqual(set(pedigree.keys()), set(expected.keys()))
        for key, value in pedigree.items():
            self.assertIsInstance(value, QuerySet)
            self.assertEqual(set(pedigree[key]), set(expected[key]))


class RegionEnglishNameTestCase(TestCase):
    """display_name prefers an English name where one is held (#60)."""

    def test_nuts_region_display_name_prefers_english(self):
        region = NutsRegion.objects.create(
            nuts_id="DE2",
            levl_code=1,
            name_latn="Bayern",
            nuts_name="Bayern",
            name_en="Bavaria",
        )
        self.assertEqual(region.display_name, "Bavaria")
        self.assertEqual(str(region), "Bavaria (DE2)")

    def test_nuts_region_display_name_falls_back_to_latin_transcription(self):
        """Latin script beats native script for an English-language UI."""
        region = NutsRegion.objects.create(
            nuts_id="EL3",
            levl_code=1,
            name_latn="Attiki",
            nuts_name="Αττική",
        )
        self.assertEqual(region.display_name, "Attiki")
        self.assertEqual(str(region), "Attiki (EL3)")

    def test_lau_region_display_name_prefers_english(self):
        region = LauRegion.objects.create(
            lau_id="123", lau_name="München", name_en="Munich"
        )
        self.assertEqual(region.display_name, "Munich")
        self.assertEqual(str(region), "Munich (123)")

    def test_lau_region_display_name_falls_back_to_lau_name(self):
        region = LauRegion.objects.create(lau_id="234", lau_name="Freising")
        self.assertEqual(region.display_name, "Freising")
        self.assertEqual(str(region), "Freising (234)")

    def test_custom_region_display_name_prefers_english(self):
        region = Region.objects.create(
            name="Meine Region", country="DE", name_en="My Region"
        )
        self.assertEqual(region.display_name, "My Region")

    def test_custom_region_display_name_falls_back_to_name(self):
        region = Region.objects.create(name="Meine Region", country="DE")
        self.assertEqual(region.display_name, "Meine Region")

    def test_current_among_excludes_null_lau_id_rows_outside_candidates(self):
        public_region = LauRegion.objects.create(
            name="Selectable LAU",
            lau_id="SELECTABLE",
            publication_status="published",
        )
        private_null_region = LauRegion.objects.create(
            name="Private NULL LAU",
            lau_id=None,
            publication_status="private",
        )

        current = LauRegion.objects.current(
            among=LauRegion.objects.filter(
                pk=public_region.pk,
                publication_status="published",
            )
        )

        self.assertIn(public_region, current)
        self.assertNotIn(private_null_region, current)
