"""Abfallatlas 2022 special maps: fixed-2022 collections, 2020–21 raw values."""

import json
import re
from datetime import date

from django.contrib.gis.geos import MultiPolygon, Polygon
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from maps.models import GeoPolygon, Region, RegionProperty
from sources.waste_collection.derived_values import clear_derived_value_config_cache
from sources.waste_collection.models import (
    AggregatedCollectionPropertyValue,
    Collection,
    CollectionCatchment,
    CollectionPropertyValue,
    CollectionSystem,
    WasteCategory,
)
from utils.object_management.models import UserCreatedObject
from utils.properties.models import Property, Unit

BIO_ENDPOINT = (
    "/waste_collection/waste-atlas/api/abfallatlas-2022-biowaste-collection-amount/"
)
RESIDUAL_ENDPOINT = (
    "/waste_collection/waste-atlas/api/abfallatlas-2022-residual-collection-amount/"
)


@override_settings(
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_NAME="specific waste collected [aa22-test]",
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_NAME="total waste collected [aa22-test]",
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_NAME="kg/(cap.*a) [aa22-test]",
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_NAME="Mg/a [aa22-test]",
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_NAME="Population [aa22-test]",
)
class Abfallatlas2022AmountViewSetTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.specific_property = Property.objects.create(
            name="specific waste collected [aa22-test]"
        )
        cls.total_property = Property.objects.create(
            name="total waste collected [aa22-test]"
        )
        cls.specific_unit = Unit.objects.create(name="kg/(cap.*a) [aa22-test]")
        cls.total_unit = Unit.objects.create(name="Mg/a [aa22-test]")
        cls.population_attribute = RegionProperty.objects.create(
            name="Population [aa22-test]",
        )
        cls.biowaste, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.residual, _ = WasteCategory.objects.get_or_create(name="Residual waste")
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.bring_point, _ = CollectionSystem.objects.get_or_create(name="Bring point")
        cls.no_collection, _ = CollectionSystem.objects.get_or_create(
            name="No separate collection"
        )

        cls.catchment_mean = cls._make_catchment("AA22 Mean")
        cls.catchment_zero = cls._make_catchment("AA22 Zero")
        cls.catchment_derived = cls._make_catchment("AA22 Derived")
        cls.catchment_old_version = cls._make_catchment("AA22 Old Version")
        cls.catchment_year2022 = cls._make_catchment("AA22 Year 2022")
        cls.catchment_acpv = cls._make_catchment("AA22 ACPV")
        cls.catchment_none = cls._make_catchment("AA22 None")
        cls.catchment_no_collection = cls._make_catchment("AA22 No Collection")
        cls.catchment_residual = cls._make_catchment("AA22 Residual")
        cls.catchment_private = cls._make_catchment("AA22 Private")
        cls.catchment_jan1 = cls._make_catchment("AA22 Jan 1")
        cls.catchment_secondary = cls._make_catchment("AA22 Secondary")
        cls.catchment_primary_wins = cls._make_catchment("AA22 Primary Wins")
        cls.catchment_primary_acpv = cls._make_catchment("AA22 Primary ACPV")

        mean_col = cls._collection(cls.catchment_mean)
        cls._cpv(mean_col, 2020, 100.0)
        cls._cpv(mean_col, 2021, 120.0)

        zero_col = cls._collection(cls.catchment_zero)
        cls._cpv(zero_col, 2020, 0.0)
        cls._cpv(zero_col, 2021, 80.0)

        derived_col = cls._collection(cls.catchment_derived)
        cls._cpv(derived_col, 2020, 999.0, is_derived=True)
        cls._cpv(derived_col, 2021, 90.0)

        cls._collection(cls.catchment_old_version)
        old_version_col = cls._collection(cls.catchment_old_version, year=2020)
        cls._cpv(old_version_col, 2020, 999.0)

        year2022_col = cls._collection(cls.catchment_year2022)
        cls._cpv(year2022_col, 2022, 130.0)

        acpv_col = cls._collection(cls.catchment_acpv)
        cls._acpv([acpv_col], 2020, 70.0)
        cls._acpv([acpv_col], 2021, 90.0)
        cls._acpv([acpv_col], 2020, 999.0, is_derived=True)

        cls.catchment_derived_acpv = cls._make_catchment("AA22 Derived ACPV")
        derived_acpv_col = cls._collection(cls.catchment_derived_acpv)
        cls._acpv([derived_acpv_col], 2020, 999.0, is_derived=True)

        cls._collection(cls.catchment_none)
        cls._collection(
            cls.catchment_no_collection, collection_system=cls.no_collection
        )

        residual_col = cls._collection(
            cls.catchment_residual, waste_category=cls.residual
        )
        cls._cpv(residual_col, 2020, 300.0)
        cls._cpv(residual_col, 2021, 320.0)

        jan1_col = cls._collection(cls.catchment_jan1, valid_from=date(2022, 1, 1))
        cls._cpv(jan1_col, 2020, 100.0)
        cls._cpv(jan1_col, 2021, 120.0)

        cls._collection(cls.catchment_secondary)
        secondary_col = cls._collection(
            cls.catchment_secondary, collection_system=cls.bring_point
        )
        cls._cpv(secondary_col, 2021, 80.0)

        primary_wins_col = cls._collection(cls.catchment_primary_wins)
        cls._cpv(primary_wins_col, 2021, 100.0)
        secondary_wins_col = cls._collection(
            cls.catchment_primary_wins, collection_system=cls.bring_point
        )
        cls._cpv(secondary_wins_col, 2021, 20.0)

        primary_acpv_col = cls._collection(cls.catchment_primary_acpv)
        cls._acpv([primary_acpv_col], 2021, 60.0)
        secondary_cpv_col = cls._collection(
            cls.catchment_primary_acpv, collection_system=cls.bring_point
        )
        cls._cpv(secondary_cpv_col, 2021, 80.0)

        private_col = cls._collection(cls.catchment_private)
        cls._cpv(
            private_col,
            2020,
            50.0,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )

    def setUp(self):
        clear_derived_value_config_cache()

    def tearDown(self):
        clear_derived_value_config_cache()

    @classmethod
    def _make_catchment(cls, name):
        return CollectionCatchment.objects.create(
            name=name,
            region=Region.objects.create(
                name=f"Region DE {name}",
                country="DE",
                borders=GeoPolygon.objects.create(
                    geom=MultiPolygon(Polygon(((0, 0), (0, 1), (1, 1), (1, 0), (0, 0))))
                ),
            ),
        )

    @classmethod
    def _collection(
        cls,
        catchment,
        *,
        collection_system=None,
        waste_category=None,
        year=2022,
        valid_from=None,
    ):
        return Collection.objects.create(
            name=f"{catchment.name}-{year}",
            catchment=catchment,
            waste_category=waste_category or cls.biowaste,
            collection_system=collection_system or cls.d2d,
            valid_from=valid_from or date(year, 12, 31),
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )

    @classmethod
    def _cpv(cls, collection, year, average, **extra):
        return CollectionPropertyValue.objects.create(
            name=f"CPV {collection.id} {year} {average}",
            collection=collection,
            property=cls.specific_property,
            unit=cls.specific_unit,
            year=year,
            average=average,
            publication_status=extra.pop(
                "publication_status", UserCreatedObject.STATUS_PUBLISHED
            ),
            **extra,
        )

    @classmethod
    def _acpv(cls, collections, year, average, **extra):
        agg = AggregatedCollectionPropertyValue.objects.create(
            name=f"ACPV {year} {average} {extra.get('is_derived')}",
            property=cls.specific_property,
            unit=cls.specific_unit,
            year=year,
            average=average,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
            **extra,
        )
        agg.collections.set(collections)
        return agg

    def _rows(self, endpoint, **params):
        response = self.client.get(endpoint, {"country": "DE", **params})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {row["catchment_id"]: row for row in response.data}

    def test_mean_of_2020_and_2021_cpvs_on_the_2022_collection(self):
        row = self._rows(BIO_ENDPOINT)[self.catchment_mean.id]
        self.assertEqual(row["amount"], 110.0)
        self.assertEqual(row["value_source"], "cpv")
        self.assertIsNone(row["acpv_group_key"])
        self.assertFalse(row["no_collection"])

    def test_a_zero_value_is_ignored(self):
        self.assertEqual(
            self._rows(BIO_ENDPOINT)[self.catchment_zero.id]["amount"], 80.0
        )

    def test_a_derived_cpv_is_ignored(self):
        self.assertEqual(
            self._rows(BIO_ENDPOINT)[self.catchment_derived.id]["amount"], 90.0
        )

    def test_a_cpv_on_another_collection_version_is_ignored(self):
        row = self._rows(BIO_ENDPOINT)[self.catchment_old_version.id]
        self.assertIsNone(row["amount"])
        self.assertFalse(row["no_collection"])

    def test_a_cpv_for_the_collection_year_is_ignored(self):
        self.assertIsNone(
            self._rows(BIO_ENDPOINT)[self.catchment_year2022.id]["amount"]
        )

    def test_a_derived_acpv_is_ignored(self):
        """The reproduced publication predates the derived-aggregate backfill."""
        row = self._rows(BIO_ENDPOINT)[self.catchment_derived_acpv.id]
        self.assertIsNone(row["amount"])

    def test_the_acpv_fallback_supplies_the_amount(self):
        row = self._rows(BIO_ENDPOINT)[self.catchment_acpv.id]
        self.assertEqual(row["amount"], 80.0)
        self.assertEqual(row["value_source"], "acpv")
        self.assertIsNone(row["acpv_group_key"])

    def test_no_value_gives_no_data(self):
        row = self._rows(BIO_ENDPOINT)[self.catchment_none.id]
        self.assertIsNone(row["amount"])
        self.assertIsNone(row["value_source"])
        self.assertFalse(row["no_collection"])

    def test_no_separate_collection_is_flagged(self):
        row = self._rows(BIO_ENDPOINT)[self.catchment_no_collection.id]
        self.assertTrue(row["no_collection"])
        self.assertIsNone(row["amount"])

    def test_the_residual_endpoint_only_reads_residual_collections(self):
        rows = self._rows(RESIDUAL_ENDPOINT)
        self.assertEqual(rows[self.catchment_residual.id]["amount"], 310.0)
        self.assertNotIn(self.catchment_mean.id, rows)

    def test_a_collection_not_dated_31_december_is_absent(self):
        """The published SQL selects exactly the 2022-12-31 collections."""
        self.assertNotIn(self.catchment_jan1.id, self._rows(BIO_ENDPOINT))

    def test_a_secondary_collection_supplies_the_amount_when_the_primary_has_none(
        self,
    ):
        row = self._rows(BIO_ENDPOINT)[self.catchment_secondary.id]
        self.assertEqual(row["amount"], 80.0)
        self.assertEqual(row["value_source"], "cpv")
        self.assertFalse(row["no_collection"])

    def test_the_primary_collection_value_wins_over_a_secondary_value(self):
        row = self._rows(BIO_ENDPOINT)[self.catchment_primary_wins.id]
        self.assertEqual(row["amount"], 100.0)
        self.assertEqual(row["value_source"], "cpv")

    def test_a_primary_aggregate_value_wins_over_a_secondary_cpv(self):
        """Per-collection COALESCE, like the published SQL: values never pool."""
        row = self._rows(BIO_ENDPOINT)[self.catchment_primary_acpv.id]
        self.assertEqual(row["amount"], 60.0)
        self.assertEqual(row["value_source"], "acpv")

    def test_the_year_param_does_not_change_the_collection_year(self):
        rows = self._rows(BIO_ENDPOINT, year=2024)
        self.assertEqual(rows[self.catchment_mean.id]["amount"], 110.0)

    def test_unpublished_values_are_not_visible_anonymously(self):
        row = self._rows(BIO_ENDPOINT)[self.catchment_private.id]
        self.assertIsNone(row["amount"])


class Abfallatlas2022GeojsonTests(APITestCase):
    """The Abfallatlas maps open the 2022-12-31 collection on click."""

    GEOJSON_URL = "/waste_collection/waste-atlas/api/catchment/geojson/"
    AA22_GEOJSON_URL = (
        "/waste_collection/waste-atlas/api/catchment/abfallatlas-2022-geojson/"
    )

    @classmethod
    def setUpTestData(cls):
        cls.biowaste, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.bring_point, _ = CollectionSystem.objects.get_or_create(name="Bring point")
        cls.catchment = CollectionCatchment.objects.create(
            name="AA22 Geojson Catchment",
            region=Region.objects.create(
                name="Region DE AA22 Geojson",
                country="DE",
                borders=GeoPolygon.objects.create(
                    geom=MultiPolygon(Polygon(((0, 0), (0, 1), (1, 1), (1, 0), (0, 0))))
                ),
            ),
        )
        cls.jan_collection = Collection.objects.create(
            name="AA22 Geojson Jan",
            catchment=cls.catchment,
            waste_category=cls.biowaste,
            collection_system=cls.d2d,
            valid_from=date(2022, 1, 1),
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        cls.dec_collection = Collection.objects.create(
            name="AA22 Geojson Dec",
            catchment=cls.catchment,
            waste_category=cls.biowaste,
            collection_system=cls.bring_point,
            valid_from=date(2022, 12, 31),
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )

    def _click_target(self, url):
        response = self.client.get(
            url,
            {
                "country": "DE",
                "year": "2022",
                "collection_detail_category": "biowaste",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return next(
            feature["properties"]["collection_detail_url"]
            for feature in response.data["features"]
            if feature["properties"]["catchment_id"] == self.catchment.id
        )

    def test_the_abfallatlas_geojson_targets_the_1231_collection(self):
        self.assertEqual(
            self._click_target(self.AA22_GEOJSON_URL),
            reverse("collection-detail", kwargs={"pk": self.dec_collection.id}),
        )

    def test_the_regular_geojson_still_targets_the_whole_year_primary(self):
        self.assertEqual(
            self._click_target(self.GEOJSON_URL),
            reverse("collection-detail", kwargs={"pk": self.jan_collection.id}),
        )


class Abfallatlas2022PageTests(TestCase):
    biowaste_url = (
        "/waste_collection/waste-atlas/map/abfallatlas-2022/biowaste-collection-amount/"
    )
    residual_url = (
        "/waste_collection/waste-atlas/map/abfallatlas-2022/residual-collection-amount/"
    )

    def _atlas_config(self, response):
        match = re.search(
            r'<script[^>]*id="atlas-config"[^>]*>(.*?)</script>',
            response.content.decode(),
            re.S,
        )
        self.assertIsNotNone(match)
        return json.loads(match.group(1))

    def test_pages_render_with_the_fixed_year_regardless_of_year_param(self):
        for url in (self.biowaste_url, self.residual_url):
            with self.subTest(url=url):
                response = self.client.get(url, {"year": "2024"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["year"], "2022")

    def test_the_config_points_at_the_special_endpoints_without_overlay(self):
        config = self._atlas_config(self.client.get(self.biowaste_url))
        self.assertEqual(
            config["dataUrl"],
            "/waste_collection/waste-atlas/api/abfallatlas-2022-biowaste-collection-amount/",
        )
        self.assertEqual(
            config["catchmentDataUrl"],
            "/waste_collection/waste-atlas/api/catchment/abfallatlas-2022-geojson/",
        )
        self.assertIsNone(config["outlineGeoJsonUrl"])
        self.assertIsNone(config["overlayPatternField"])
        self.assertIsNone(config["overlayPatternLegendLabel"])

        config = self._atlas_config(self.client.get(self.residual_url))
        self.assertEqual(
            config["dataUrl"],
            "/waste_collection/waste-atlas/api/abfallatlas-2022-residual-collection-amount/",
        )
        self.assertEqual(
            config["catchmentDataUrl"],
            "/waste_collection/waste-atlas/api/catchment/abfallatlas-2022-geojson/",
        )
        self.assertIsNone(config["outlineGeoJsonUrl"])
        self.assertIsNone(config["overlayPatternField"])

    def test_the_selector_offers_the_set_with_only_2022(self):
        response = self.client.get(self.biowaste_url)
        content = response.content.decode()
        self.assertIn('value="DE-AA2022"', content)
        year_select = re.search(r'id="sel-year">(.*?)</select>', content, re.S).group(1)
        self.assertIn('value="2022"', year_select)
        self.assertNotIn('value="2024"', year_select)
        self.assertNotIn('value="2021"', year_select)

    def test_no_change_map_is_offered_for_the_set(self):
        response = self.client.get(self.biowaste_url)
        self.assertEqual(response.context["map_toggle_url"], "")

    def test_the_permalink_only_works_for_2022(self):
        prefix = "/waste_collection/waste-atlas/p/DE-AA2022/biowaste_collection_amount/"
        response = self.client.get(f"{prefix}2022/")
        self.assertRedirects(
            response,
            f"{self.biowaste_url}?year=2022",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.get(f"{prefix}2024/").status_code, 404)

    def test_the_page_appears_in_the_overview_directory(self):
        response = self.client.get(reverse("waste-atlas-overview"))
        self.assertContains(response, "Abfallatlas 2022")
        self.assertContains(response, self.biowaste_url)

    def test_the_overview_directory_lists_only_the_two_maps_unscoped(self):
        from sources.waste_collection.waste_atlas.map_selection import (
            build_overview_directory_context,
        )

        ctx = build_overview_directory_context(reverse)
        region = next(
            region
            for group in ctx["directory_region_groups"]
            for region in group["regions"]
            if region["value"] == "DE-AA2022"
        )
        urls = {
            entry["url"] for section in region["sections"] for entry in section["maps"]
        }
        self.assertEqual(
            urls,
            {
                reverse("waste-atlas-abfallatlas-2022-biowaste-collection-amount-map"),
                reverse("waste-atlas-abfallatlas-2022-residual-collection-amount-map"),
            },
        )

    def test_the_selector_offers_only_the_two_themes_for_the_set(self):
        from sources.waste_collection.waste_atlas.map_selection import (
            build_map_selection_context,
        )

        ctx = build_map_selection_context(reverse, selected_map_set="DE-AA2022")
        themes = ctx["map_selection_themes_by_map_set"]["DE-AA2022"]
        self.assertEqual(
            {theme["value"] for theme in themes},
            {"biowaste_collection_amount", "residual_collection_amount"},
        )


@override_settings(
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_NAME="specific waste collected [aa22-reg]",
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_NAME="total waste collected [aa22-reg]",
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_NAME="kg/(cap.*a) [aa22-reg]",
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_NAME="Mg/a [aa22-reg]",
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_NAME="Population [aa22-reg]",
)
class RegularAmountMapsRegressionTests(APITestCase):
    """The regular amount endpoint keeps consulting all collection versions."""

    endpoint = "/waste_collection/waste-atlas/api/biowaste-collection-amount/"

    @classmethod
    def setUpTestData(cls):
        cls.specific_property = Property.objects.create(
            name="specific waste collected [aa22-reg]"
        )
        cls.total_property = Property.objects.create(
            name="total waste collected [aa22-reg]"
        )
        cls.specific_unit = Unit.objects.create(name="kg/(cap.*a) [aa22-reg]")
        cls.total_unit = Unit.objects.create(name="Mg/a [aa22-reg]")
        cls.population_attribute = RegionProperty.objects.create(
            name="Population [aa22-reg]",
        )
        cls.biowaste, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")

    def setUp(self):
        clear_derived_value_config_cache()

    def tearDown(self):
        clear_derived_value_config_cache()

    def test_regular_endpoint_still_answers_for_other_years(self):
        region = Region.objects.create(
            name="Region DE Regression",
            country="DE",
            borders=GeoPolygon.objects.create(
                geom=MultiPolygon(Polygon(((0, 0), (0, 1), (1, 1), (1, 0), (0, 0))))
            ),
        )
        catchment = CollectionCatchment.objects.create(
            name="Regression Catchment", region=region
        )
        collection = Collection.objects.create(
            name="Regression Collection",
            catchment=catchment,
            waste_category=self.biowaste,
            collection_system=self.d2d,
            valid_from=date(2024, 1, 1),
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        CollectionPropertyValue.objects.create(
            name="Regression CPV",
            collection=collection,
            property=self.specific_property,
            unit=self.specific_unit,
            year=2024,
            average=42.0,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        response = self.client.get(self.endpoint, {"country": "DE", "year": 2024})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = {row["catchment_id"]: row for row in response.data}
        self.assertEqual(rows[catchment.id]["amount"], 42.0)
