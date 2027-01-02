import json
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from rest_framework.authtoken.models import Token

from bibliography.models import Source
from maps.admin import GeoDatasetModelAdmin
from maps.models import (
    GeoDataset,
    GeoDatasetColumnPolicy,
    GeoDatasetRuntimeConfiguration,
    NutsRegion,
    Region,
)
from maps.runtime_adapters import (
    LocalRelationDatasetRuntimeAdapter,
    get_dataset_runtime_adapter,
)


class GeoDataSetRuntimeRouteTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.region = Region.objects.create(
            name="Runtime region",
            country="DE",
            publication_status="published",
        )
        cls.source = Source.objects.create(
            title="Runtime source",
            publication_status="published",
        )
        cls.dataset = GeoDataset.objects.create(
            name="Runtime dataset",
            publication_status="published",
            region=cls.region,
        )
        cls.dataset.sources.add(cls.source)
        GeoDatasetRuntimeConfiguration.objects.create(
            dataset=cls.dataset,
            backend_type="django_model",
            runtime_model_name="NutsRegion",
        )
        GeoDatasetColumnPolicy.objects.create(
            dataset=cls.dataset,
            column_name="nuts_id",
            display_label="NUTS ID",
            is_visible=True,
        )
        GeoDatasetColumnPolicy.objects.create(
            dataset=cls.dataset,
            column_name="cntr_code",
            display_label="Country code",
            is_visible=False,
        )
        cls.feature = NutsRegion.objects.create(
            name="Hamburg",
            country="DE",
            publication_status="published",
            nuts_id="DE6",
            name_latn="Hamburg",
            nuts_name="Hamburg",
            cntr_code="DE",
            levl_code=1,
        )

    def test_dataset_detail_links_to_table_route(self):
        response = self.client.get(
            reverse("geodataset-detail", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk}),
        )
        self.assertContains(response, self.dataset.get_map_url())
        self.assertContains(response, 'aria-label="View toggle"')

    def test_disabled_provider_keeps_dataset_metadata_without_runtime_links(self):
        runtime = self.dataset.runtime_configuration
        runtime.runtime_model_name = "DisabledProvider"
        runtime.save(update_fields=["runtime_model_name"])
        for url in (
            self.dataset.get_absolute_url(),
            reverse("geodataset-gallery"),
            reverse("geodataset-list"),
        ):
            with self.subTest(url=url):
                response = self.client.get(url, {"scope": "published"})
                self.assertContains(response, self.dataset.name)
                self.assertNotContains(response, self.dataset.get_map_url())
                self.assertNotContains(
                    response, reverse("geodataset-table", args=[self.dataset.pk])
                )

    def test_saved_runtime_urls_return_404_when_provider_is_disabled(self):
        self.dataset.runtime_configuration.delete()
        self.dataset.model_name = "DisabledProvider"
        self.dataset.save(update_fields=["model_name"])
        for name in (
            "geodataset-map",
            "geodataset-table",
            "geodataset-features-geojson",
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse(name, args=[self.dataset.pk]))
                self.assertEqual(response.status_code, 404)

    def test_dataset_detail_shows_attribution_without_a_description(self):
        self.dataset.description = ""
        self.dataset.display_attribution = "Survey office, data modified"
        self.dataset.save()
        response = self.client.get(self.dataset.get_absolute_url())
        self.assertContains(response, self.dataset.display_attribution)

    def test_dataset_detail_renders_source_modal_links(self):
        response = self.client.get(
            reverse("geodataset-detail", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sources:")
        self.assertContains(
            response,
            reverse("source-detail-modal", kwargs={"pk": self.source.pk}),
        )
        self.assertContains(response, "Runtime source")

    def test_dataset_detail_hides_private_sources_from_anonymous(self):
        private_source = Source.objects.create(
            title="Private runtime source",
            publication_status="private",
        )
        self.dataset.sources.add(private_source)

        response = self.client.get(
            reverse("geodataset-detail", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Runtime source")
        self.assertNotContains(response, "Private runtime source")
        self.assertNotContains(
            response,
            reverse("source-detail-modal", kwargs={"pk": private_source.pk}),
        )

    def test_dataset_table_route_renders_visible_columns(self):
        response = self.client.get(
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Runtime dataset features")
        self.assertContains(response, "NUTS ID")
        self.assertContains(response, "DE6")
        self.assertNotContains(response, "Country code")
        self.assertContains(
            response,
            reverse(
                "geodataset-feature-detail",
                kwargs={"pk": self.dataset.pk, "feature_pk": self.feature.pk},
            ),
        )

    def test_runtime_adapter_resolves_compatibility_runtime(self):
        adapter = get_dataset_runtime_adapter(self.dataset)

        self.assertEqual(adapter.runtime_model_name, "NutsRegion")
        self.assertIs(adapter.model, NutsRegion)
        self.assertEqual(adapter.features_api_basename, "api-nuts-region")
        self.assertEqual(
            [policy.column_name for policy in adapter.get_visible_column_policies()],
            ["nuts_id"],
        )

    def test_dataset_feature_detail_route_renders_visible_columns(self):
        response = self.client.get(
            reverse(
                "geodataset-feature-detail",
                kwargs={"pk": self.dataset.pk, "feature_pk": self.feature.pk},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Feature from Runtime dataset")
        self.assertContains(response, "NUTS ID")
        self.assertContains(response, "DE6")
        self.assertNotContains(response, "Country code")
        self.assertContains(
            response,
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk}),
        )


class GeoDataSetLocalRelationRuntimeRouteTestCase(TestCase):
    relation_name = "dataset_runtime_test_features"

    @classmethod
    def setUpTestData(cls):
        cls.region = Region.objects.create(
            name="Local relation runtime region",
            country="DE",
            publication_status="published",
        )
        cls.dataset = GeoDataset.objects.create(
            name="Local relation dataset",
            publication_status="published",
            region=cls.region,
        )
        GeoDatasetRuntimeConfiguration.objects.create(
            dataset=cls.dataset,
            backend_type="local_relation",
            schema_name="public",
            relation_name=cls.relation_name,
            geometry_column="geom",
            primary_key_column="feature_id",
            label_field="name",
        )
        GeoDatasetColumnPolicy.objects.create(
            dataset=cls.dataset,
            column_name="nuts_id",
            display_label="NUTS ID",
            is_visible=True,
            is_filterable=True,
        )
        GeoDatasetColumnPolicy.objects.create(
            dataset=cls.dataset,
            column_name="hidden_code",
            display_label="Hidden code",
            is_visible=False,
        )

    def setUp(self):
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS public.{self.relation_name}")
            cursor.execute(
                f"""
                CREATE TABLE public.{self.relation_name} (
                    feature_id integer PRIMARY KEY,
                    name varchar(100),
                    nuts_id varchar(20),
                    hidden_code varchar(20),
                    geom geometry(Point, 3857)
                )
                """
            )
            cursor.execute(
                f"""
                INSERT INTO public.{self.relation_name}
                    (feature_id, name, nuts_id, hidden_code, geom)
                VALUES
                    (1, 'Local feature A', 'DE-A', 'hidden-a', ST_Transform(ST_SetSRID(ST_Point(10, 53), 4326), 3857)),
                    (2, 'Local feature B', 'DE-B', 'hidden-b', ST_Transform(ST_SetSRID(ST_Point(11, 54), 4326), 3857))
                """
            )

    def tearDown(self):
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS public.{self.relation_name}")

    def _get_features_with_geojson_rate(self, rate, *remote_addrs, **extra):
        cache.clear()
        self.addCleanup(cache.clear)
        url = reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk})
        with patch(
            "rest_framework.throttling.SimpleRateThrottle.THROTTLE_RATES",
            {"geojson_anon": rate},
        ):
            return [
                self.client.get(url, REMOTE_ADDR=addr, **extra) for addr in remote_addrs
            ]

    def test_feature_geojson_throttles_anonymous_subnet_together(self):
        first, second = self._get_features_with_geojson_rate(
            "1/minute", "202.46.62.65", "202.46.62.117"
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)

    def test_feature_geojson_throttle_skips_session_users(self):
        user = User.objects.create_user(username="geodataset-map-user")
        self.client.force_login(user)

        responses = self._get_features_with_geojson_rate(
            "1/minute", "202.46.62.65", "202.46.62.65"
        )

        self.assertEqual([r.status_code for r in responses], [200, 200])

    def test_feature_geojson_throttle_skips_valid_token_clients(self):
        token = Token.objects.create(
            user=User.objects.create_user(username="geodataset-token-user")
        )

        responses = self._get_features_with_geojson_rate(
            "1/minute",
            "202.46.62.65",
            "202.46.62.65",
            HTTP_AUTHORIZATION=f"Token {token.key}",
        )

        self.assertEqual([r.status_code for r in responses], [200, 200])

    def test_feature_geojson_invalid_token_is_throttled_not_rejected(self):
        responses = self._get_features_with_geojson_rate(
            "1/minute",
            "202.46.62.65",
            "202.46.62.65",
            HTTP_AUTHORIZATION="Token invalid",
        )

        self.assertEqual([r.status_code for r in responses], [200, 429])

    def _make_private_dataset_owned_by(self, owner):
        self.dataset.publication_status = "private"
        self.dataset.owner = owner
        self.dataset.save(update_fields=["publication_status", "owner"])

    def _get_private_features(self, **extra):
        cache.clear()
        self.addCleanup(cache.clear)
        return self.client.get(
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk}),
            **extra,
        )

    def test_feature_geojson_serves_private_dataset_to_owner_token(self):
        owner = User.objects.create_user(username="geodataset-private-owner")
        token = Token.objects.create(user=owner)
        self._make_private_dataset_owned_by(owner)

        response = self._get_private_features(HTTP_AUTHORIZATION=f"Token {token.key}")

        self.assertEqual(response.status_code, 200)
        names = {
            feature["properties"]["name"]
            for feature in json.loads(b"".join(response.streaming_content))["features"]
        }
        self.assertEqual(names, {"Local feature A", "Local feature B"})

    def test_feature_geojson_hides_private_dataset_from_other_token(self):
        self._make_private_dataset_owned_by(
            User.objects.create_user(username="geodataset-private-owner")
        )
        token = Token.objects.create(
            user=User.objects.create_user(username="geodataset-other-user")
        )

        response = self._get_private_features(HTTP_AUTHORIZATION=f"Token {token.key}")

        self.assertEqual(response.status_code, 403)

    def test_feature_geojson_hides_private_dataset_from_invalid_token(self):
        self._make_private_dataset_owned_by(
            User.objects.create_user(username="geodataset-private-owner")
        )

        response = self._get_private_features(HTTP_AUTHORIZATION="Token invalid")

        self.assertNotEqual(response.status_code, 200)

    def test_runtime_adapter_resolves_local_relation_runtime(self):
        adapter = get_dataset_runtime_adapter(self.dataset)

        self.assertIsInstance(adapter, LocalRelationDatasetRuntimeAdapter)
        self.assertTrue(adapter.uses_local_relation)
        self.assertEqual(
            adapter.relation_identifier,
            '"public"."dataset_runtime_test_features"',
        )

    def test_local_relation_adapter_introspects_columns_without_exposing_them(self):
        adapter = get_dataset_runtime_adapter(self.dataset)

        columns = {column["name"]: column for column in adapter.get_relation_columns()}

        self.assertTrue(columns["feature_id"]["is_primary_key"])
        self.assertTrue(columns["name"]["is_label"])
        self.assertTrue(columns["geom"]["is_geometry"])
        self.assertTrue(columns["nuts_id"]["is_configured"])
        self.assertTrue(columns["nuts_id"]["is_visible"])
        self.assertTrue(columns["nuts_id"]["is_filterable"])
        self.assertTrue(columns["hidden_code"]["is_configured"])
        self.assertFalse(columns["hidden_code"]["is_visible"])
        self.assertFalse(columns["name"]["is_configured"])

    def test_local_relation_admin_review_shows_introspection_flags(self):
        model_admin = GeoDatasetModelAdmin(GeoDataset, AdminSite())

        review = str(model_admin.relation_column_review(self.dataset))

        self.assertIn("feature_id", review)
        self.assertIn("primary key", review)
        self.assertIn("geom", review)
        self.assertIn("geometry", review)
        self.assertIn("nuts_id", review)
        self.assertIn("visible", review)
        self.assertIn("filterable", review)
        self.assertIn("hidden_code", review)
        self.assertNotIn("hidden-a", review)

    def test_local_relation_adapter_reports_missing_configured_columns(self):
        GeoDatasetColumnPolicy.objects.create(
            dataset=self.dataset,
            column_name="missing_column",
            display_label="Missing column",
            is_visible=True,
        )
        adapter = get_dataset_runtime_adapter(self.dataset)

        with self.assertRaisesMessage(
            ImproperlyConfigured,
            "Local relation dataset references missing columns: missing_column.",
        ):
            adapter.get_records()

    def test_local_relation_adapter_reports_missing_required_metadata(self):
        runtime_configuration = self.dataset.runtime_configuration
        runtime_configuration.primary_key_column = ""
        runtime_configuration.save(update_fields=["primary_key_column"])

        with self.assertRaisesMessage(
            ImproperlyConfigured,
            "Local relation dataset runtime configuration is missing: "
            "primary_key_column.",
        ):
            get_dataset_runtime_adapter(self.dataset)

    def test_local_relation_adapter_reports_missing_primary_key_column(self):
        runtime_configuration = self.dataset.runtime_configuration
        runtime_configuration.primary_key_column = "missing_pk"
        runtime_configuration.save(update_fields=["primary_key_column"])
        adapter = get_dataset_runtime_adapter(self.dataset)

        with self.assertRaisesMessage(
            ImproperlyConfigured,
            "Local relation dataset references missing columns: missing_pk.",
        ):
            adapter.get_records()

    def test_local_relation_adapter_rejects_invalid_policy_identifier(self):
        GeoDatasetColumnPolicy.objects.create(
            dataset=self.dataset,
            column_name="unsafe;column",
            display_label="Unsafe column",
            is_visible=True,
        )
        adapter = get_dataset_runtime_adapter(self.dataset)

        with self.assertRaisesMessage(
            ImproperlyConfigured,
            "Invalid local relation identifier: unsafe;column.",
        ):
            adapter.get_records()

    def test_local_relation_adapter_reports_non_geometry_column(self):
        runtime_configuration = self.dataset.runtime_configuration
        runtime_configuration.geometry_column = "nuts_id"
        runtime_configuration.save(update_fields=["geometry_column"])
        adapter = get_dataset_runtime_adapter(self.dataset)

        with self.assertRaisesMessage(
            ImproperlyConfigured,
            "Local relation dataset geometry column is not a geometry column: nuts_id.",
        ):
            adapter.get_records()

    def test_local_relation_table_route_renders_visible_columns(self):
        response = self.client.get(
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Local relation dataset features")
        self.assertContains(response, "NUTS ID")
        self.assertContains(response, "DE-A")
        self.assertContains(response, "DE-B")
        self.assertNotContains(response, "Hidden code")
        self.assertNotContains(response, "hidden-a")
        self.assertEqual(response.context["result_count"], 2)
        self.assertEqual(response.context["displayed_result_count"], 2)
        self.assertContains(response, "Showing 2 of 2 matching features")
        self.assertIn("nuts_id", response.context["filter"].form.fields)
        self.assertNotIn("hidden_code", response.context["filter"].form.fields)
        self.assertFalse(response.context["filter"].form.helper.form_tag)
        self.assertContains(response, 'name="nuts_id"')
        self.assertContains(response, 'type="submit"')

    def test_local_relation_table_route_renders_filter_labels_and_options(self):
        GeoDatasetColumnPolicy.objects.create(
            dataset=self.dataset,
            column_name="name",
            is_visible=True,
            is_filterable=True,
        )

        response = self.client.get(
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "NUTS ID")
        self.assertContains(response, "Name")
        self.assertContains(response, 'data-geodataset-filter="choice"', count=2)
        self.assertContains(response, '<option value="DE-A">DE-A</option>', html=True)
        self.assertContains(response, '<option value="DE-B">DE-B</option>', html=True)
        self.assertContains(
            response,
            '<option value="Local feature A">Local feature A</option>',
            html=True,
        )
        self.assertContains(
            response,
            '<option value="Local feature B">Local feature B</option>',
            html=True,
        )

    def test_local_relation_table_route_applies_filterable_column(self):
        response = self.client.get(
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk}),
            {"nuts_id": "DE-B"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "DE-B")
        table_values = [
            value for row in response.context["table_rows"] for value in row["values"]
        ]
        self.assertIn("DE-B", table_values)
        self.assertNotIn("DE-A", table_values)
        self.assertEqual(response.context["result_count"], 1)
        self.assertEqual(response.context["displayed_result_count"], 1)
        self.assertContains(response, "Showing 1 of 1 matching features")
        self.assertEqual(response.context["filter"].form["nuts_id"].value(), ["DE-B"])
        self.assertEqual(
            response.context["map_url"],
            f"{self.dataset.get_map_url()}?nuts_id=DE-B",
        )

    def test_local_relation_filterable_only_column_gets_filter_field(self):
        GeoDatasetColumnPolicy.objects.create(
            dataset=self.dataset,
            column_name="name",
            display_label="Name",
            is_visible=False,
            is_filterable=True,
        )

        map_response = self.client.get(
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(map_response.status_code, 200)
        self.assertIn("name", map_response.context["filter"].form.fields)
        self.assertContains(map_response, 'data-geodataset-filter="choice"')
        self.assertContains(
            map_response,
            '<option value="Local feature A">Local feature A</option>',
            html=True,
        )

        table_response = self.client.get(
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk}),
            {"name": "Local feature B"},
        )

        self.assertEqual(table_response.status_code, 200)
        self.assertIn("name", table_response.context["filter"].form.fields)
        self.assertEqual(table_response.context["result_count"], 1)
        table_values = [
            value
            for row in table_response.context["table_rows"]
            for value in row["values"]
        ]
        self.assertNotIn("Local feature A", table_values)
        self.assertNotIn("Local feature B", table_values)

    def test_local_relation_table_pages_past_the_preview_cap(self):
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO public.{self.relation_name}
                    (feature_id, name, nuts_id, hidden_code, geom)
                SELECT
                    generated_id,
                    'Local feature ' || generated_id,
                    'DE-' || generated_id,
                    'hidden-' || generated_id,
                    ST_Transform(ST_SetSRID(ST_Point(10, 53), 4326), 3857)
                FROM generate_series(3, 1002) AS generated_id
                """
            )

        response = self.client.get(
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk})
        )
        adapter = get_dataset_runtime_adapter(self.dataset)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["result_count"], 1002)
        self.assertEqual(response.context["displayed_result_count"], 50)
        self.assertEqual(len(adapter.get_records()), 1000)
        self.assertContains(response, "Showing 50 of 1002 matching features")
        last = self.client.get(
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk}),
            {"page": "last"},
        )
        self.assertEqual(last.context["page_obj"].number, 21)
        self.assertEqual(
            [row["object"].pk for row in last.context["table_rows"]], [1001, 1002]
        )
        self.assertEqual(last.context["result_count"], 1002)

    def test_local_relation_table_route_ignores_hidden_column_filter(self):
        response = self.client.get(
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk}),
            {"hidden_code": "hidden-b"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "DE-A")
        self.assertContains(response, "DE-B")
        self.assertEqual(len(response.context["table_rows"]), 2)
        for row in response.context["table_rows"]:
            self.assertNotIn("hidden-a", row["values"])
            self.assertNotIn("hidden-b", row["values"])

    def test_local_relation_feature_detail_route_renders_visible_columns(self):
        response = self.client.get(
            reverse(
                "geodataset-feature-detail",
                kwargs={"pk": self.dataset.pk, "feature_pk": 1},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Local feature A")
        self.assertContains(response, "NUTS ID")
        self.assertContains(response, "DE-A")
        self.assertNotContains(response, "hidden-a")
        self.assertContains(response, 'aria-label="View toggle"')
        self.assertContains(response, "Open feature on map")
        self.assertContains(response, "Dataset detail")
        self.assertEqual(response.context["map_config"]["featuresId"], 1)
        self.assertTrue(response.context["map_config"]["loadFeatures"])
        self.assertEqual(
            response.context["map_config"]["featuresLayerGeometriesUrl"],
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk}),
        )
        self.assertContains(response, "mapConfig")

    def test_local_relation_geojson_route_returns_feature_collection(self):
        response = self.client.get(
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Cache-Status"], "STREAM")
        self.assertEqual(response["X-Total-Count"], "2")
        self.assertEqual(len(response["X-Data-Version"]), 12)
        data = self._streaming_json(response)
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertEqual(len(data["features"]), 2)
        self.assertEqual(data["features"][0]["geometry"]["type"], "Point")
        self.assertEqual(
            data["features"][0]["geometry"]["coordinates"],
            [10, 53],
        )
        self.assertEqual(data["features"][0]["properties"]["nuts_id"], "DE-A")
        self.assertNotIn("hidden_code", data["features"][0]["properties"])

    def _add_visible_decimal_and_datetime_columns(self):
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                ALTER TABLE public.{self.relation_name}
                    ADD COLUMN height_m numeric(6, 2),
                    ADD COLUMN surveyed_at timestamp with time zone
                """
            )
            cursor.execute(
                f"""
                UPDATE public.{self.relation_name}
                SET height_m = 12.50, surveyed_at = '2025-06-01T08:30:00+00:00'
                WHERE feature_id = 1
                """
            )
        for column_name in ("height_m", "surveyed_at"):
            GeoDatasetColumnPolicy.objects.create(
                dataset=self.dataset,
                column_name=column_name,
                display_label=column_name,
                is_visible=True,
            )

    def test_local_relation_geojson_route_serializes_decimal_and_datetime_values(
        self,
    ):
        self._add_visible_decimal_and_datetime_columns()

        response = self.client.get(
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk}),
            {"id": 1},
        )

        self.assertEqual(response.status_code, 200)
        properties = self._streaming_json(response)["features"][0]["properties"]
        self.assertEqual(properties["height_m"], "12.50")
        self.assertEqual(properties["surveyed_at"], "2025-06-01T08:30:00Z")

    def _geojson_data_version(self):
        response = self.client.get(
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk})
        )
        self.assertEqual(response.status_code, 200)
        self._streaming_json(response)
        return response["X-Data-Version"]

    def test_local_relation_data_version_changes_when_visible_value_changes(self):
        before = self._geojson_data_version()
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE public.{self.relation_name} SET nuts_id = 'DE-C' "
                "WHERE feature_id = 1"
            )

        self.assertNotEqual(self._geojson_data_version(), before)

    def test_local_relation_data_version_changes_when_geometry_changes(self):
        before = self._geojson_data_version()
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE public.{self.relation_name} "
                "SET geom = ST_Transform(ST_SetSRID(ST_Point(12, 55), 4326), 3857) "
                "WHERE feature_id = 1"
            )

        self.assertNotEqual(self._geojson_data_version(), before)

    def test_local_relation_data_version_changes_when_decimal_value_changes(self):
        self._add_visible_decimal_and_datetime_columns()
        before = self._geojson_data_version()
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE public.{self.relation_name} SET height_m = 13.00 "
                "WHERE feature_id = 1"
            )

        self.assertNotEqual(self._geojson_data_version(), before)

    def test_local_relation_data_version_changes_when_timestamp_value_changes(self):
        self._add_visible_decimal_and_datetime_columns()
        before = self._geojson_data_version()
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE public.{self.relation_name} "
                "SET surveyed_at = '2025-06-01T08:30:01+00:00' WHERE feature_id = 1"
            )

        self.assertNotEqual(self._geojson_data_version(), before)

    def test_local_relation_data_version_changes_when_column_policy_changes(self):
        before = self._geojson_data_version()
        GeoDatasetColumnPolicy.objects.filter(
            dataset=self.dataset, column_name="hidden_code"
        ).update(is_visible=True)

        self.assertNotEqual(self._geojson_data_version(), before)

    def test_local_relation_data_version_is_stable_without_changes(self):
        self.assertEqual(self._geojson_data_version(), self._geojson_data_version())

    def test_local_relation_geojson_route_streams_past_table_cap(self):
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO public.{self.relation_name}
                    (feature_id, name, nuts_id, hidden_code, geom)
                SELECT
                    generated_id,
                    'Local feature ' || generated_id,
                    'DE-' || generated_id,
                    'hidden-' || generated_id,
                    ST_Transform(ST_SetSRID(ST_Point(10, 53), 4326), 3857)
                FROM generate_series(3, 1002) AS generated_id
                """
            )

        response = self.client.get(
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Total-Count"], "1002")
        self.assertEqual(len(response["X-Data-Version"]), 12)
        with patch.object(
            connection, "chunked_cursor", wraps=connection.chunked_cursor
        ) as chunked_cursor:
            self.assertEqual(len(self._streaming_json(response)["features"]), 1002)
            chunked_cursor.assert_called_once()

    def test_local_relation_geojson_route_rejects_large_unbounded_request(self):
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO public.{self.relation_name}
                    (feature_id, name, nuts_id, hidden_code, geom)
                SELECT
                    generated_id,
                    'Local feature ' || generated_id,
                    'DE-' || generated_id,
                    'hidden-' || generated_id,
                    ST_Transform(ST_SetSRID(ST_Point(10, 53), 4326), 3857)
                FROM generate_series(3, 102) AS generated_id
                """
            )

        with patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 100):
            response = self.client.get(
                reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk})
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response["X-Cache-Status"], "REJECT")
        self.assertEqual(response["X-Total-Count"], "102")

    def test_local_relation_geojson_route_allows_filterable_bound(self):
        with patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 0):
            response = self.client.get(
                reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk}),
                {"nuts_id": "DE-B"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self._streaming_json(response)["features"]), 1)

    def test_local_relation_geojson_route_ignores_hidden_column_filter(self):
        response = self.client.get(
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk}),
            {"hidden_code": "hidden-b"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self._streaming_json(response)["features"]), 2)

    def test_local_relation_geojson_route_can_return_single_feature(self):
        full_response = self.client.get(
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk})
        )
        response = self.client.get(
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk}),
            {"id": "2"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Total-Count"], "1")
        self.assertNotEqual(
            response["X-Data-Version"],
            full_response["X-Data-Version"],
        )
        data = self._streaming_json(response)
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["id"], 2)
        self.assertEqual(data["features"][0]["properties"]["nuts_id"], "DE-B")

    @patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 1)
    def test_large_local_map_waits_for_an_allowed_filter(self):
        url = reverse("geodataset-map", kwargs={"pk": self.dataset.pk})
        for params in ({}, {"hidden_code": "hidden-a"}, {"nuts_id": ""}):
            response = self.client.get(url, params)
            config = response.context["map_config"]
            self.assertFalse(config["loadFeatures"])
            self.assertIn("nuts_id", config["requiredFeatureFilters"])
            self.assertContains(response, "Choose a filter")
        for params in ({"nuts_id": "DE-A"}, {"id": 1}):
            response = self.client.get(url, params)
            self.assertTrue(response.context["map_config"]["loadFeatures"])

    @patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 1)
    def test_large_local_map_offers_feature_lookup_without_column_filters(self):
        self.dataset.column_policies.update(is_filterable=False)
        url = self.dataset.get_map_url()
        response = self.client.get(url)
        config = response.context["map_config"]
        self.assertFalse(config["loadFeatures"])
        self.assertEqual(config["requiredFeatureFilters"], ["feature-id", "id"])
        self.assertContains(response, 'name="feature-id"')
        self.assertContains(response, "Feature ID")

        response = self.client.get(url, {"id": "2"})
        self.assertTrue(response.context["map_config"]["loadFeatures"])
        self.assertEqual(response.context["filter"].form["id"].value(), "2")
        features_url = response.context["map_config"]["featuresLayerGeometriesUrl"]
        data = self._streaming_json(self.client.get(features_url, {"id": "2"}))
        self.assertEqual([feature["id"] for feature in data["features"]], [2])

    @patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 1)
    def test_feature_id_lookup_survives_switching_between_map_and_table(self):
        self.dataset.column_policies.update(is_filterable=False)
        response = self.client.get(self.dataset.get_map_url(), {"id": "2"})
        table = self.client.get(response.context["table_url"])
        self.assertEqual(table.context["result_count"], 1)
        self.assertEqual([row["object"].pk for row in table.context["table_rows"]], [2])
        self.assertEqual(table.context["filter"].form["id"].value(), "2")
        self.assertEqual(table.context["map_url"], self.dataset.get_map_url() + "?id=2")
        self.assertContains(response, 'id="map-table-link"')

    def test_table_parses_feature_id_like_the_geojson_route(self):
        url = reverse("geodataset-table", kwargs={"pk": self.dataset.pk})
        self.assertEqual(self.client.get(url, {"id": "abc"}).status_code, 400)
        self.assertEqual(self.client.get(url, {"id": "99"}).context["result_count"], 0)

    def test_configured_id_filter_preserves_multiple_values_and_other_filters(self):
        with connection.cursor() as cursor:
            cursor.execute(
                f"ALTER TABLE public.{self.relation_name} ADD COLUMN id text"
            )
            cursor.execute(f"UPDATE public.{self.relation_name} SET id = nuts_id")
        GeoDatasetColumnPolicy.objects.create(
            dataset=self.dataset, column_name="id", is_filterable=True
        )
        table_url = reverse("geodataset-table", kwargs={"pk": self.dataset.pk})
        geojson_url = reverse(
            "geodataset-features-geojson", kwargs={"pk": self.dataset.pk}
        )
        for params, expected in (
            ({"id": ["DE-A", "DE-B"]}, [1, 2]),
            ({"id": ["DE-A", "DE-B"], "nuts_id": "DE-A"}, [1]),
            ({"id": "DE-A", "nuts_id": "DE-B"}, []),
            ({"feature-id": "2"}, [2]),
            ({"feature-id": "2", "id": "DE-A"}, []),
        ):
            with self.subTest(params=params):
                table = self.client.get(table_url, params)
                self.assertEqual(table.status_code, 200)
                self.assertEqual(table.context["result_count"], len(expected))
                self.assertEqual(
                    [row["object"].pk for row in table.context["table_rows"]], expected
                )
                response = self.client.get(geojson_url, params)
                self.assertEqual(response.status_code, 200)
                features = self._streaming_json(response)["features"]
                self.assertEqual([feature["id"] for feature in features], expected)

        detail = self.client.get(
            reverse(
                "geodataset-feature-detail",
                kwargs={"pk": self.dataset.pk, "feature_pk": 2},
            )
        )
        self.assertContains(detail, "?feature-id=2")
        self.assertEqual(detail.context["map_config"]["featuresIdParam"], "feature-id")

    @patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 1)
    def test_explicit_feature_lookup_is_distinct_from_column_names(self):
        self.dataset.column_policies.update(is_filterable=False)
        response = self.client.get(self.dataset.get_map_url(), {"feature-id": "2"})
        self.assertTrue(response.context["map_config"]["loadFeatures"])
        self.assertContains(response, 'name="feature-id"')
        table = self.client.get(response.context["table_url"])
        self.assertEqual(table.context["result_count"], 1)
        self.assertEqual([row["object"].pk for row in table.context["table_rows"]], [2])
        self.assertEqual(table.context["filter"].form["feature-id"].value(), "2")

    @patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 1)
    def test_empty_feature_lookup_keeps_a_valid_legacy_id_restrictive(self):
        url = reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk})
        response = self.client.get(url, {"id": "1", "feature-id": " "})
        self.assertEqual(response["X-Total-Count"], "1")
        data = self._streaming_json(response)
        self.assertEqual([feature["id"] for feature in data["features"]], [1])

    @patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 1)
    def test_large_local_geojson_rejects_blank_or_invalid_integer_id(self):
        url = reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk})
        for value in ("  ", "abc"):
            with self.subTest(value=value):
                response = self.client.get(url, {"id": value})
                self.assertEqual(response.status_code, 400)

    def test_local_relation_map_config_lists_visible_popup_fields(self):
        response = self.client.get(
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(
            response.context["map_config"]["featuresPopupFields"],
            [{"column": "nuts_id", "label": "NUTS ID", "isFeatureId": False}],
        )

    def test_local_relation_map_config_marks_visible_primary_key_popup_field(self):
        GeoDatasetColumnPolicy.objects.create(
            dataset=self.dataset,
            column_name="feature_id",
            display_label="Feature ID",
            is_visible=True,
        )

        response = self.client.get(
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk})
        )

        self.assertIn(
            {"column": "feature_id", "label": "Feature ID", "isFeatureId": True},
            response.context["map_config"]["featuresPopupFields"],
        )

    def test_local_relation_map_config_prefers_popup_flagged_columns(self):
        GeoDatasetColumnPolicy.objects.create(
            dataset=self.dataset,
            column_name="name",
            display_label="Name",
            is_visible=True,
            is_popup=True,
        )

        response = self.client.get(
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(
            response.context["map_config"]["featuresPopupFields"],
            [{"column": "name", "label": "Name", "isFeatureId": False}],
        )

    def test_local_relation_map_route_uses_dataset_scoped_geojson_url(self):
        response = self.client.get(
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk}),
            {"nuts_id": "DE-B"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["map_config"]["featuresLayerGeometriesUrl"],
            reverse("geodataset-features-geojson", kwargs={"pk": self.dataset.pk}),
        )
        self.assertIn("nuts_id", response.context["filter"].form.fields)
        self.assertNotIn("hidden_code", response.context["filter"].form.fields)
        self.assertContains(response, 'name="nuts_id"')
        self.assertContains(response, 'data-geodataset-filter="choice"')
        self.assertContains(
            response, reverse("geodataset-table", kwargs={"pk": self.dataset.pk})
        )
        self.assertEqual(
            response.context["table_url"],
            f"{reverse('geodataset-table', kwargs={'pk': self.dataset.pk})}?nuts_id=DE-B",
        )
        self.assertContains(response, 'aria-label="View toggle"')
        self.assertContains(response, "nav nav-pills sidebar-tabs")
        self.assertFalse(response.context["map_config"]["featuresId"])
        self.assertEqual(
            response.context["map_config"]["featuresLayerDetailsUrlTemplate"],
            reverse(
                "geodataset-feature-detail",
                kwargs={"pk": self.dataset.pk, "feature_pk": 0},
            ).replace("/0/", "/"),
        )
        self.assertFalse(response.context["map_config"]["featuresLayerSummariesUrl"])
        self.assertFalse(response.context["map_config"]["loadFeaturesLayerSummary"])

    def test_local_relation_adapter_rejects_invalid_identifier(self):
        runtime_configuration = self.dataset.runtime_configuration
        runtime_configuration.relation_name = "unsafe;table"

        with self.assertRaisesMessage(
            ImproperlyConfigured,
            "Invalid local relation identifier: unsafe;table.",
        ):
            LocalRelationDatasetRuntimeAdapter(
                dataset=self.dataset,
                runtime_configuration=runtime_configuration,
            )

    @staticmethod
    def _streaming_json(response):
        return json.loads(b"".join(response.streaming_content).decode("utf-8"))
