import json
import math
from collections import Counter
from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.gis.geos import GEOSGeometry
from django.core.cache import cache, caches
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory, APITestCase
from rest_framework.throttling import ScopedRateThrottle

from bibliography.models import Source
from distributions.models import TemporalDistribution, Timestep
from distributions.utils import ensure_initial_data as ensure_distribution_data
from maps.models import (
    CatchmentRevision,
    GeoPolygon,
    NutsRegion,
    NutsVintage,
    Region,
    RegionProperty,
)
from maps.population.models import PopulationDataset, PopulationObservation
from maps.throttling import GeoJSONAnonThrottle
from materials.models import Material
from sources.waste_collection.derived_values import clear_derived_value_config_cache
from sources.waste_collection.importers import CollectionImporter
from sources.waste_collection.models import (
    AggregatedCollectionPropertyValue,
    BinConfiguration,
    Catchment,
    Collection,
    CollectionCatchment,
    CollectionCountOptions,
    CollectionFrequency,
    CollectionPropertyValue,
    CollectionSeason,
    CollectionSystem,
    Collector,
    FeeSystem,
    WasteCategory,
    WasteFlyer,
)
from sources.waste_collection.viewsets import CollectionViewSet
from sources.waste_collection.waste_atlas import params as atlas_params
from sources.waste_collection.waste_atlas import viewsets as atlas_viewsets
from utils.object_management.models import ReviewAction, UserCreatedObject
from utils.properties.models import Property, Unit
from utils.tests.testcases import ensure_test_default_owner


class CollectionViewSetTestCase(APITestCase):
    """
    Integration tests for CollectionViewSet with CachedGeoJSONMixin and UserCreatedObjectViewSet.
    Covers GeoJSON endpoint filtering and model permission enforcement for creation.
    """

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.regular_user = User.objects.create_user(username="testuser")
        cls.staff_user = User.objects.create_user(username="staffuser", is_staff=True)

        cls.catchment = Catchment.objects.create(name="Test Catchment")
        cls.collector = Collector.objects.create(name="Test Collector")
        cls.fee_system = FeeSystem.objects.create(name="Test Fee System")
        cls.frequency = CollectionFrequency.objects.create(name="Test Frequency")
        cls.collection_system = CollectionSystem.objects.create(
            name="Test Collection System"
        )
        cls.waste_category = WasteCategory.objects.create(name="Test Waste Category")

        cls.private_collection = cls._create_collection(
            name="Private Collection",
            owner=cls.regular_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        cls.review_collection = cls._create_collection(
            name="Review Collection",
            owner=cls.regular_user,
            publication_status=UserCreatedObject.STATUS_REVIEW,
        )
        cls.published_collection = cls._create_collection(
            name="Published Collection",
            owner=cls.regular_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        cls.other_user_private_collection = cls._create_collection(
            name="Other User Collection",
            owner=cls.staff_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        cls.other_user_review_collection = cls._create_collection(
            name="Other User Review Collection",
            owner=cls.staff_user,
            publication_status=UserCreatedObject.STATUS_REVIEW,
        )
        cls.other_user_published_collection = cls._create_collection(
            name="Other User Published Collection",
            owner=cls.staff_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )

    @classmethod
    def _create_collection(cls, name, owner, publication_status):
        return Collection.objects.create(
            name=name,
            owner=owner,
            catchment=cls.catchment,
            waste_category=cls.waste_category,
            collection_system=cls.collection_system,
            publication_status=publication_status,
            collector=cls.collector,
            fee_system=cls.fee_system,
            frequency=cls.frequency,
        )

    def setUp(self):
        self.factory = APIRequestFactory()
        self.viewset = CollectionViewSet()

    @staticmethod
    def _response_results(response):
        if isinstance(response.data, dict):
            return response.data.get("results", response.data.get("summaries", []))
        return response.data

    def _get_collection_cache_key(self, params=None, user=None):
        """Build a CollectionViewSet cache key from request query params."""
        request = self.factory.get("/", params or {})
        request.query_params = request.GET
        request.user = user or self.regular_user
        return self.viewset.get_cache_key(request)

    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "rendered-collection-limit-default",
            },
            "geojson": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "rendered-collection-limit-data",
                "TIMEOUT": 86400,
            },
        }
    )
    def test_rendered_cache_hit_keeps_unbounded_request_limit(self):
        from sources.waste_collection.tasks import warm_collection_geojson_cache

        warm_collection_geojson_cache.run()
        url = reverse("api-waste-collection-geojson")
        with patch.object(CollectionViewSet, "max_unbounded_geojson_features", 0):
            unbounded = self.client.get(url, REMOTE_ADDR="10.9.8.2")
            bounded = self.client.get(
                url, {"id": self.published_collection.pk}, REMOTE_ADDR="10.9.8.2"
            )

        self.assertEqual(unbounded.status_code, 400)
        self.assertEqual(unbounded["X-Cache-Status"], "REJECT")
        self.assertEqual(bounded.status_code, 200)

    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "rendered-collection-default",
            },
            "geojson": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "rendered-collection-data",
                "TIMEOUT": 86400,
            },
        }
    )
    def test_rendered_public_cache_does_not_cross_scope_boundaries(self):
        from sources.waste_collection.tasks import warm_collection_geojson_cache

        warm_collection_geojson_cache.run()
        url = reverse("api-waste-collection-geojson")
        published = self.client.get(url, {"scope": "published"}, REMOTE_ADDR="10.9.8.1")
        self.assertEqual(published.status_code, 200)
        self.assertEqual(published["X-Cache-Status"], "HIT")
        self.assertFalse(hasattr(published, "data"))
        ids = {
            feature["properties"]["id"]
            for feature in json.loads(b"".join(published.streaming_content))["features"]
        }
        self.assertEqual(
            ids, {self.published_collection.pk, self.other_user_published_collection.pk}
        )
        self.client.force_authenticate(user=self.regular_user)
        private = self.client.get(url, {"scope": "private"}, REMOTE_ADDR="10.9.8.1")
        self.assertEqual(private.status_code, 200)
        ids = {feature["properties"]["id"] for feature in private.json()["features"]}
        self.assertIn(self.private_collection.pk, ids)
        self.assertNotIn(self.other_user_private_collection.pk, ids)
        self.client.force_authenticate(user=None)
        denied = self.client.get(url, {"scope": "private"}, REMOTE_ADDR="10.9.8.1")
        self.assertIn(denied.status_code, (401, 403))

    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "rendered-collection-archived-default",
            },
            "geojson": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "rendered-collection-archived-data",
                "TIMEOUT": 86400,
            },
        }
    )
    def test_scope_free_geojson_excludes_archived_and_shares_published_cache(self):
        archived = self._create_collection(
            name="Archived Collection",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_ARCHIVED,
        )
        url = reverse("api-waste-collection-geojson")

        def feature_ids(response):
            if response.streaming:
                payload = json.loads(b"".join(response.streaming_content))
            else:
                payload = response.json()
            return {feature["properties"]["id"] for feature in payload["features"]}

        default = self.client.get(url, REMOTE_ADDR="10.9.8.3")
        published = self.client.get(url, {"scope": "published"}, REMOTE_ADDR="10.9.8.3")

        self.assertEqual(default.status_code, 200)
        self.assertEqual(published.status_code, 200)
        self.assertNotIn(archived.pk, feature_ids(default))
        self.assertNotIn(archived.pk, feature_ids(published))
        self.assertEqual(published["X-Cache-Status"], "HIT")

    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "rendered-collection-warmup-default",
            },
            "geojson": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "rendered-collection-warmup-data",
                "TIMEOUT": 86400,
            },
        }
    )
    def test_anonymous_geojson_reads_warmed_cache(self):
        from sources.waste_collection.tasks import warm_collection_geojson_cache

        result = warm_collection_geojson_cache.apply().get()
        self.assertEqual(result["status"], "success")

        response = self.client.get(
            reverse("api-waste-collection-geojson"), REMOTE_ADDR="10.9.8.4"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Cache-Status"], "HIT")

    def test_geojson_endpoint_with_published_scope(self):
        """Should return only published collections for 'published' scope."""
        self.client.force_login(self.regular_user)
        url = reverse("api-waste-collection-geojson")
        response = self.client.get(f"{url}?scope=published")
        self.assertEqual(len(response.data["features"]), 2)
        feature_ids = [f["properties"]["id"] for f in response.data["features"]]
        self.assertIn(self.published_collection.pk, feature_ids)
        self.assertIn(self.other_user_published_collection.pk, feature_ids)

    def test_geojson_published_scope_allows_anonymous_access(self):
        url = reverse("api-waste-collection-geojson")

        response = self.client.get(url, {"scope": "published"}, REMOTE_ADDR="10.9.9.10")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        feature_ids = {
            feature["properties"]["id"] for feature in response.data["features"]
        }
        self.assertIn(self.published_collection.pk, feature_ids)
        self.assertIn(self.other_user_published_collection.pk, feature_ids)

    @override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "collector-geojson-throttle-test",
            },
            "geojson": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "collector-geojson-cache-test",
            },
        },
    )
    def test_collector_geojson_endpoint_is_throttled(self):
        cache.clear()
        url = reverse("api-collector-geojson")

        with patch("sources.waste_collection.viewsets.GeoJSONAnonThrottle.rate", "1/m"):
            first_response = self.client.get(url)
            second_response = self.client.get(url)

        cache.clear()
        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            second_response.status_code,
            status.HTTP_429_TOO_MANY_REQUESTS,
        )

    def test_geojson_non_public_scope_requires_authentication(self):
        url = reverse("api-waste-collection-geojson")

        response = self.client.get(url, {"scope": "private"}, REMOTE_ADDR="10.9.9.11")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("Authentication is required", response.data["detail"])

    def test_geojson_endpoint_with_private_scope(self):
        """Should return only the user's collections (private, review, published) for 'private' scope."""
        self.client.force_login(self.regular_user)
        url = reverse("api-waste-collection-geojson")
        response = self.client.get(f"{url}?scope=private")
        self.assertEqual(len(response.data["features"]), 3)
        feature_ids = [f["properties"]["id"] for f in response.data["features"]]
        self.assertIn(self.private_collection.pk, feature_ids)
        self.assertIn(self.review_collection.pk, feature_ids)
        self.assertIn(self.published_collection.pk, feature_ids)
        self.assertNotIn(self.other_user_private_collection.pk, feature_ids)
        self.assertNotIn(self.other_user_review_collection.pk, feature_ids)
        self.assertNotIn(self.other_user_published_collection.pk, feature_ids)

    def test_geojson_defaults_to_latest_visible_collection_version(self):
        """Map endpoint should hide older versions when no temporal/id filter is provided."""
        predecessor = self._create_collection(
            name="Versioned Collection 2021",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        predecessor.valid_from = date(2021, 1, 1)
        predecessor.valid_until = date(2021, 12, 31)
        predecessor.save(update_fields=["valid_from", "valid_until"])

        successor = self._create_collection(
            name="Versioned Collection 2022",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        successor.valid_from = date(2022, 1, 1)
        successor.save(update_fields=["valid_from"])
        successor.add_predecessor(predecessor)

        self.client.force_login(self.regular_user)
        url = reverse("api-waste-collection-geojson")
        response = self.client.get(url, {"scope": "published"})

        feature_ids = {f["properties"]["id"] for f in response.data["features"]}
        self.assertIn(successor.pk, feature_ids)
        self.assertNotIn(predecessor.pk, feature_ids)

    def test_geojson_with_valid_on_includes_historical_versions(self):
        """Historical filters should bypass latest-only version suppression."""
        predecessor = self._create_collection(
            name="Temporal Collection 2021",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        predecessor.valid_from = date(2021, 1, 1)
        predecessor.valid_until = date(2021, 12, 31)
        predecessor.save(update_fields=["valid_from", "valid_until"])

        successor = self._create_collection(
            name="Temporal Collection 2022",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        successor.valid_from = date(2022, 1, 1)
        successor.save(update_fields=["valid_from"])
        successor.add_predecessor(predecessor)

        self.client.force_login(self.regular_user)
        url = reverse("api-waste-collection-geojson")
        response = self.client.get(
            url,
            {
                "scope": "published",
                "valid_on": "2021-06-01",
            },
        )

        feature_ids = {f["properties"]["id"] for f in response.data["features"]}
        self.assertIn(predecessor.pk, feature_ids)
        self.assertNotIn(successor.pk, feature_ids)

    def test_geojson_published_predecessor_not_hidden_by_review_successor(self):
        """A published collection must not be hidden when its successor is still in review.

        Regression test: before the fix, the subquery used the scope-filtered outer
        queryset.  For staff or unscoped requests that include review collections,
        the 2024 review successor would cause the 2022 published predecessor to be
        suppressed even though no *published* replacement exists yet.
        """
        predecessor = self._create_collection(
            name="Published 2022",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        successor = self._create_collection(
            name="Review 2024",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_REVIEW,
        )
        successor.add_predecessor(predecessor)

        self.client.force_login(self.regular_user)
        url = reverse("api-waste-collection-geojson")
        response = self.client.get(url, {"scope": "published"})

        feature_ids = {f["properties"]["id"] for f in response.data["features"]}
        self.assertIn(predecessor.pk, feature_ids)
        self.assertNotIn(successor.pk, feature_ids)

    def test_geojson_with_id_filter_allows_explicit_historical_version(self):
        """Explicit ID selection should return requested historical version."""
        predecessor = self._create_collection(
            name="Pinned Collection 2021",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        predecessor.valid_from = date(2021, 1, 1)
        predecessor.valid_until = date(2021, 12, 31)
        predecessor.save(update_fields=["valid_from", "valid_until"])

        successor = self._create_collection(
            name="Pinned Collection 2022",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        successor.valid_from = date(2022, 1, 1)
        successor.save(update_fields=["valid_from"])
        successor.add_predecessor(predecessor)

        self.client.force_login(self.regular_user)
        url = reverse("api-waste-collection-geojson")
        response = self.client.get(
            url,
            {
                "scope": "published",
                "id": [str(predecessor.pk)],
            },
        )

        feature_ids = {f["properties"]["id"] for f in response.data["features"]}
        self.assertEqual(feature_ids, {predecessor.pk})

    def test_list_endpoint_includes_research_metadata_fields(self):
        predecessor = self._create_collection(
            name="Research Predecessor",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        successor = self._create_collection(
            name="Research Successor",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        successor.add_predecessor(predecessor)

        self.client.force_login(self.regular_user)
        response = self.client.get(
            reverse("api-waste-collection-list"),
            {"scope": "private", "id": [successor.pk]},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = self._response_results(response)
        result = next(item for item in results if item["id"] == successor.pk)

        self.assertEqual(result["publication_status"], UserCreatedObject.STATUS_PRIVATE)
        self.assertEqual(result["collection_system_id"], self.collection_system.pk)
        self.assertEqual(result["frequency_id"], self.frequency.pk)
        self.assertEqual(result["predecessor_ids"], [predecessor.pk])
        self.assertEqual(result["successor_ids"], [])

    def test_list_endpoint_prefetches_relationship_ids(self):
        predecessor = self._create_collection(
            name="Research Query Predecessor",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        collection = self._create_collection(
            name="Research Query Collection",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        successor = self._create_collection(
            name="Research Query Successor",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        collection.add_predecessor(predecessor)
        successor.add_predecessor(collection)

        self.client.force_login(self.regular_user)
        with CaptureQueriesContext(connection) as captured_queries:
            response = self.client.get(
                reverse("api-waste-collection-list"),
                {"scope": "private"},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        relationship_queries = [
            query["sql"]
            for query in captured_queries
            if "waste_collection_collection_predecessors" in query["sql"]
        ]
        self.assertLessEqual(len(relationship_queries), 2)

    def test_list_endpoint_prefetches_m2m_fields(self):
        collection = self._create_collection(
            name="Research M2M Collection",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        allowed_material = Material.objects.create(name="Research Allowed Material")
        forbidden_material = Material.objects.create(name="Research Forbidden Material")
        flyer = WasteFlyer.objects.create(url="https://example.com/research.pdf")
        source = Source.objects.create(title="Research Source")
        collection.allowed_materials.add(allowed_material)
        collection.forbidden_materials.add(forbidden_material)
        collection.flyers.add(flyer)
        collection.sources.add(source)

        self.client.force_login(self.regular_user)
        with CaptureQueriesContext(connection) as captured_queries:
            response = self.client.get(
                reverse("api-waste-collection-list"),
                {"scope": "private", "id": [collection.pk]},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        table_names = (
            "waste_collection_collection_allowed_materials",
            "waste_collection_collection_forbidden_materials",
            "waste_collection_collection_flyers",
            "waste_collection_collection_sources",
        )
        for table_name in table_names:
            table_queries = [
                query["sql"] for query in captured_queries if table_name in query["sql"]
            ]
            self.assertLessEqual(len(table_queries), 1)

    def test_list_endpoint_returns_paginated_response(self):
        self.client.force_login(self.regular_user)

        response = self.client.get(
            reverse("api-waste-collection-list"),
            {"scope": "private", "page_size": 2},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("count", response.data)
        self.assertIn("next", response.data)
        self.assertIn("previous", response.data)
        self.assertIn("results", response.data)
        self.assertEqual(len(response.data["results"]), 2)
        self.assertGreaterEqual(response.data["count"], 3)

    def test_list_endpoint_caps_page_size(self):
        pagination_class = CollectionViewSet.pagination_class

        self.assertEqual(pagination_class.page_size, 100)
        self.assertEqual(pagination_class.page_size_query_param, "page_size")
        self.assertEqual(pagination_class.max_page_size, 200)

    def test_list_endpoint_logs_slow_serialization(self):
        self.client.force_login(self.regular_user)

        with (
            patch.object(
                CollectionViewSet,
                "collection_list_slow_log_threshold_seconds",
                0,
            ),
            self.assertLogs(
                "sources.waste_collection.viewsets", level="WARNING"
            ) as logs,
        ):
            response = self.client.get(
                reverse("api-waste-collection-list"),
                {"scope": "private", "page_size": 2},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("slow_collection_list_api", logs.output[0])
        self.assertIn("action=list", logs.output[0])
        self.assertIn("serializer=CollectionResearchSerializer", logs.output[0])
        self.assertIn("result_count=2", logs.output[0])

    def test_list_endpoint_slow_log_threshold_comes_from_settings(self):
        """The threshold is configurable so test settings can raise it instead
        of absorbing timing-dependent warnings under parallel contention."""
        self.client.force_login(self.regular_user)

        with (
            override_settings(COLLECTION_LIST_SLOW_LOG_THRESHOLD_SECONDS=0),
            self.assertLogs(
                "sources.waste_collection.viewsets", level="WARNING"
            ) as logs,
        ):
            response = self.client.get(
                reverse("api-waste-collection-list"), {"page_size": 1}
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("slow_collection_list_api", logs.output[0])

    def test_list_endpoint_raised_threshold_stays_quiet(self):
        self.client.force_login(self.regular_user)

        with (
            override_settings(COLLECTION_LIST_SLOW_LOG_THRESHOLD_SECONDS=600),
            self.assertNoLogs("sources.waste_collection.viewsets", level="WARNING"),
        ):
            response = self.client.get(
                reverse("api-waste-collection-list"), {"page_size": 1}
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_list_non_public_scope_requires_authentication(self):
        response = self.client.get(
            reverse("api-waste-collection-list"),
            {"scope": "private"},
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("Authentication is required", response.data["detail"])

    def test_summaries_endpoint_returns_own_private_collection_without_scope(self):
        self.client.force_login(self.regular_user)

        response = self.client.get(
            reverse("api-waste-collection-summaries"),
            {"id": [self.private_collection.pk]},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summaries = self._response_results(response)
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["id"], self.private_collection.pk)
        self.assertEqual(
            summaries[0]["Publication status"],
            UserCreatedObject.STATUS_PRIVATE,
        )

    def test_summaries_non_public_scope_requires_authentication(self):
        response = self.client.get(
            reverse("api-waste-collection-summaries"),
            {
                "scope": "review",
                "id": [self.review_collection.pk],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("Authentication is required", response.data["detail"])

    def test_summaries_endpoint_hides_other_users_private_collection(self):
        self.client.force_login(self.regular_user)

        response = self.client.get(
            reverse("api-waste-collection-summaries"),
            {"id": [self.other_user_private_collection.pk]},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._response_results(response), [])

    def test_frequencies_action_supports_exact_name_lookup(self):
        CollectionFrequency.objects.create(
            name="Agent Frequency Private",
            owner=self.regular_user,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        published_frequency = CollectionFrequency.objects.create(
            name="Weekly Research Frequency",
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )

        self.client.force_login(self.regular_user)
        response = self.client.get(
            reverse("api-waste-collection-frequencies"),
            {"exact_name": "Weekly Research Frequency"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = self._response_results(response)
        self.assertEqual(
            results,
            [
                {
                    "id": published_frequency.pk,
                    "name": published_frequency.name,
                    "type": published_frequency.type,
                }
            ],
        )

    def test_frequencies_non_public_scope_requires_authentication(self):
        response = self.client.get(
            reverse("api-waste-collection-frequencies"),
            {"scope": "private"},
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("Authentication is required", response.data["detail"])

    def test_create_permission_denied_without_model_permission(self):
        """User without add_collection permission cannot create collections."""
        data = {
            "catchment": self.catchment.pk,
            "collector": self.collector.id,
            "fee_system": self.fee_system.id,
            "frequency": self.frequency.id,
        }
        request = self.factory.post("/", data)
        request.user = self.regular_user
        self.viewset.request = request
        self.viewset.action = "create"
        has_permission = self.viewset.get_permissions()[0].has_permission(
            request, self.viewset
        )
        self.assertFalse(has_permission)

    def test_create_permission_granted_with_model_permission(self):
        """User with add_collection permission can create collections."""
        from django.contrib.auth.models import Permission
        from django.contrib.contenttypes.models import ContentType

        data = {
            "name": "New Collection",
            "collector": self.collector.id,
            "fee_system": self.fee_system.id,
            "frequency": self.frequency.id,
        }
        ct = ContentType.objects.get_for_model(Collection)
        permission, _ = Permission.objects.get_or_create(
            content_type=ct,
            codename="add_collection",
            defaults={"name": "Can add collection"},
        )
        self.regular_user.user_permissions.add(permission)
        self.regular_user.refresh_from_db()
        request = self.factory.post("/", data)
        request.user = self.regular_user
        self.viewset.request = request
        self.viewset.action = "create"
        has_permission = self.viewset.get_permissions()[0].has_permission(
            request, self.viewset
        )
        self.assertTrue(has_permission)

    def test_cache_key_differs_for_different_users_private_scope(self):
        """Verify cache keys are user-specific for private scope.

        This ensures that private collections cannot leak between users
        via shared cache keys.
        """
        from maps.utils import build_collection_cache_key

        # Build cache keys for different users with private scope
        key_user1 = build_collection_cache_key(
            scope="private", user=self.regular_user, filters=None
        )
        key_user2 = build_collection_cache_key(
            scope="private", user=self.staff_user, filters=None
        )

        # Keys should be different for different users
        self.assertNotEqual(
            key_user1,
            key_user2,
            "Cache keys for private scope should be user-specific",
        )

    def test_cache_key_same_for_published_scope(self):
        """Verify cache keys are shared for published scope (public data)."""
        from maps.utils import build_collection_cache_key

        # Build cache keys for different users with published scope
        key_user1 = build_collection_cache_key(
            scope="published", user=self.regular_user, filters=None
        )
        key_user2 = build_collection_cache_key(
            scope="published", user=self.staff_user, filters=None
        )

        # Keys should be the same for published data (shared cache)
        self.assertEqual(
            key_user1,
            key_user2,
            "Cache keys for published scope should be shared across users",
        )

    def test_published_scope_cache_key_normalization_and_externalities(self):
        """Ensure published scope is normalized while other key dimensions remain intact.

        Fix 1 target:
        - `scope=published` should map to the same cache key as omitting scope.

        Externalities:
        - warmup key should match request-time published key
        - non-scope filters must still affect the key
        - private/review scope keys must remain distinct from published
        """
        from maps.utils import build_collection_cache_key

        published_default_key = self._get_collection_cache_key()
        published_explicit_key = self._get_collection_cache_key({"scope": "published"})
        self.assertEqual(
            published_default_key,
            published_explicit_key,
            "Explicit scope=published should not create a different cache key",
        )

        warmup_key = build_collection_cache_key(scope="published")
        self.assertEqual(
            published_default_key,
            warmup_key,
            "Published request cache key must match warmup cache key",
        )

        filtered_without_scope = self._get_collection_cache_key({"collector": "1"})
        filtered_with_scope = self._get_collection_cache_key(
            {
                "collector": "1",
                "scope": "published",
            }
        )
        filtered_other = self._get_collection_cache_key(
            {
                "collector": "2",
                "scope": "published",
            }
        )
        self.assertEqual(
            filtered_without_scope,
            filtered_with_scope,
            "Adding scope=published must not alter filtered cache keys",
        )
        self.assertNotEqual(
            filtered_with_scope,
            filtered_other,
            "Non-scope filter changes must still produce a different cache key",
        )

        private_key = self._get_collection_cache_key({"scope": "private"})
        review_key = self._get_collection_cache_key({"scope": "review"})
        self.assertNotEqual(
            published_default_key,
            private_key,
            "Private scope must stay isolated from published cache entries",
        )
        self.assertNotEqual(
            published_default_key,
            review_key,
            "Review scope must stay isolated from published cache entries",
        )

    def test_private_scope_data_isolation(self):
        """Verify that private scope requests return only user's own data.

        This is a data isolation test to ensure one user cannot see
        another user's private collections, even with caching.
        """
        url = reverse("api-waste-collection-geojson")

        # User 1 requests private scope
        self.client.force_login(self.regular_user)
        response1 = self.client.get(f"{url}?scope=private")
        user1_ids = {f["properties"]["id"] for f in response1.data["features"]}

        # User 2 requests private scope
        self.client.force_login(self.staff_user)
        response2 = self.client.get(f"{url}?scope=private")
        user2_ids = {f["properties"]["id"] for f in response2.data["features"]}

        # Each user should only see their own collections
        self.assertIn(self.private_collection.pk, user1_ids)
        self.assertNotIn(self.other_user_private_collection.pk, user1_ids)

        self.assertIn(self.other_user_private_collection.pk, user2_ids)
        self.assertNotIn(self.private_collection.pk, user2_ids)

        # No overlap in private data
        user1_private_ids = user1_ids - {
            self.published_collection.pk,
            self.review_collection.pk,
        }
        user2_private_ids = user2_ids - {
            self.other_user_published_collection.pk,
            self.other_user_review_collection.pk,
        }
        self.assertEqual(
            len(user1_private_ids & user2_private_ids),
            0,
            "Private collections should not be shared between users",
        )

    def test_geojson_head_stats_query_skips_geometry_annotation(self):
        url = reverse("api-waste-collection-geojson")
        with CaptureQueriesContext(connection) as queries:
            head = self.client.head(
                url, {"scope": "published"}, REMOTE_ADDR="10.9.9.13"
            )
        self.assertEqual(head.status_code, 200)
        # The cache key embeds a scope-level dataset version (one aggregate,
        # shared with the warm-up task); the filtered count/version stats are
        # the second aggregate. Neither may carry the geometry annotation.
        stats_queries = [
            q["sql"] for q in queries.captured_queries if "COUNT(" in q["sql"].upper()
        ]
        if len(stats_queries) != 2:
            self.fail("stats queries:\n" + "\n---\n".join(stats_queries))
        for sql in stats_queries:
            self.assertNotIn("simplify", sql.lower())

    def test_geojson_head_preserves_scope_visibility(self):
        url = reverse("api-waste-collection-geojson")
        for user in (None, self.regular_user, self.staff_user):
            self.client.force_authenticate(user=user)
            for scope in ("published", "private", "review"):
                with self.subTest(user=user, scope=scope):
                    params = {"scope": scope, "stream": "true"}
                    get = self.client.get(url, params, REMOTE_ADDR="10.9.9.12")
                    with patch.object(
                        CollectionViewSet,
                        "get_geojson_serializer_class",
                        side_effect=AssertionError("HEAD serialized geometry"),
                    ):
                        head = self.client.head(url, params, REMOTE_ADDR="10.9.9.12")
                    self.assertEqual(head.status_code, get.status_code)
                    self.assertEqual(
                        (
                            b"".join(head.streaming_content)
                            if head.streaming
                            else head.content
                        ),
                        b"",
                    )
                    if get.status_code == 200:
                        self.assertFalse(hasattr(head, "data"))
                        self.assertEqual(
                            head["X-Total-Count"], str(len(get.data["features"]))
                        )
                        self.assertEqual(head["X-Data-Version"], get["X-Data-Version"])
                    else:
                        self.assertNotIn("X-Data-Version", head)
        self.client.force_authenticate(user=None)


class CollectorGeoJSONRenderedPathTests(APITestCase):
    """Collector GeoJSON streams database-rendered geometry like the other
    ``CachedGeoJSONMixin`` viewsets."""

    @classmethod
    def setUpTestData(cls):
        borders = GeoPolygon.objects.create(
            geom="MULTIPOLYGON(((0 0, 0 1, 1 1, 1 0, 0 0)))"
        )
        cls.region = Region.objects.create(
            name="Collector Region", country="DE", borders=borders
        )
        cls.catchment = CollectionCatchment.objects.create(
            name="Collector Catchment", region=cls.region
        )
        cls.collector = Collector.objects.create(
            name="Geo Collector",
            catchment=cls.catchment,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        cls.owner = User.objects.create_user(username="collector-owner")
        cls.stranger = User.objects.create_user(username="collector-stranger")
        cls.private_collector_list_url = reverse("api-collector-list")
        cls.url = reverse("api-collector-geojson")

    def setUp(self):
        self.geojson_cache = caches[settings.GEOJSON_CACHE]
        self.geojson_cache.clear()

    def test_geojson_streams_database_rendered_geometry(self):
        with (
            patch("maps.mixins.STREAMING_THRESHOLD", 0),
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(
                self.url, {"id": self.collector.pk}, REMOTE_ADDR="10.9.10.1"
            )
            self.assertTrue(response.streaming)
            data = json.loads(b"".join(response.streaming_content))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["X-Cache-Status"], "STREAM")
        self.assertTrue(any("ST_AsGeoJSON" in q["sql"] for q in queries))
        feature = data["features"][0]
        self.assertEqual(feature["geometry"]["type"], "MultiPolygon")
        self.assertEqual(feature["properties"]["collector"], "Geo Collector")
        self.assertEqual(feature["properties"]["catchment"], "Collector Catchment")

    def test_geojson_bbox_limits_features(self):
        """bbox must filter through the catchment's region borders.

        ``Collector.geom`` is a model property, not a field, so the bbox
        filter has to resolve the underlying relation path instead.
        """
        inside = self.client.get(
            self.url, {"bbox": "-1,-1,2,2"}, REMOTE_ADDR="10.9.10.2"
        )
        outside = self.client.get(
            self.url, {"bbox": "10,10,20,20"}, REMOTE_ADDR="10.9.10.3"
        )

        self.assertEqual(inside.status_code, status.HTTP_200_OK)
        self.assertEqual(inside["X-Total-Count"], "1")
        self.assertEqual(outside.status_code, status.HTTP_200_OK)
        self.assertEqual(outside["X-Total-Count"], "0")

    def test_geojson_streaming_does_not_query_relations_per_feature(self):
        """Streamed collectors must not issue per-row NUTS/LAU lookups.

        The rendered streaming path clears prefetches; the organizational
        relations the serializer reads must come from select_related joins.
        """
        for i in range(5):
            catchment = CollectionCatchment.objects.create(
                name=f"Stream Catchment {i}", region=self.region
            )
            Collector.objects.create(
                name=f"Stream Collector {i}",
                catchment=catchment,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )

        with (
            patch("maps.mixins.STREAMING_THRESHOLD", 0),
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(
                self.url, {"stream": "true"}, REMOTE_ADDR="10.9.10.6"
            )
            data = b"".join(response.streaming_content)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(json.loads(data)["features"]), 6)
        # Without select_related on the subtype links, each collector would
        # issue one NUTS and one LAU query per feature (>= 10 extra here).
        self.assertLessEqual(len(queries), 6)

    def test_geojson_response_rotates_after_collector_edit(self):
        first = self.client.get(self.url, REMOTE_ADDR="10.9.10.8")
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(first["X-Cache-Status"], "MISS")

        # lastmodified_at only rotates on a fresh write, and the version
        # token truncates it to whole seconds — bump it explicitly like the
        # region cache-rotation tests do.
        self.collector.name = "Renamed Collector"
        self.collector.save()
        Collector.objects.filter(pk=self.collector.pk).update(
            lastmodified_at=timezone.now() + timedelta(days=1)
        )

        second = self.client.get(self.url, REMOTE_ADDR="10.9.10.8")
        self.assertEqual(second["X-Cache-Status"], "MISS")
        self.assertNotEqual(second["X-Data-Version"], first["X-Data-Version"])
        self.assertEqual(
            second.data["features"][0]["properties"]["collector"],
            "Renamed Collector",
        )

    def test_private_collector_list_and_detail_are_owner_scoped(self):
        private_collector = Collector.objects.create(
            name="Private Geo Collector",
            catchment=self.catchment,
            owner=self.owner,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        list_response = self.client.get(self.private_collector_list_url)
        detail_response = self.client.get(
            reverse("api-collector-detail", args=[private_collector.pk])
        )
        self.assertNotIn(
            private_collector.name,
            [
                item["properties"]["collector"]
                for item in list_response.data["features"]
            ],
        )
        self.assertEqual(detail_response.status_code, status.HTTP_404_NOT_FOUND)

        self.client.force_login(self.owner)
        owner_list = self.client.get(self.private_collector_list_url)
        owner_detail = self.client.get(
            reverse("api-collector-detail", args=[private_collector.pk])
        )
        self.assertIn(
            private_collector.name,
            [item["properties"]["collector"] for item in owner_list.data["features"]],
        )
        self.assertEqual(owner_detail.status_code, status.HTTP_200_OK)

    def test_private_collector_geojson_cache_is_not_shared_with_anonymous(self):
        private_collector = Collector.objects.create(
            name="Private Geo Collector",
            catchment=self.catchment,
            owner=self.owner,
            publication_status=UserCreatedObject.STATUS_PRIVATE,
        )
        self.client.force_login(self.owner)
        owner_response = self.client.get(
            self.url,
            {"id": private_collector.pk},
            REMOTE_ADDR="10.9.10.9",
        )
        self.assertEqual(owner_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            owner_response.data["features"][0]["properties"]["collector"],
            private_collector.name,
        )

        self.client.logout()
        anonymous_response = self.client.get(
            self.url,
            {"id": private_collector.pk},
            REMOTE_ADDR="10.9.10.9",
        )
        self.assertEqual(anonymous_response.status_code, status.HTTP_200_OK)
        self.assertEqual(anonymous_response.data["features"], [])


class CollectorGeoJSONVersionRotationTests(TransactionTestCase):
    """Border edits must rotate the collector dataset version.

    GeoPolygon has no modification timestamp, so the version fingerprint
    tracks each borders row's ``xmin``. Transaction ids only advance across
    real commits, so this test needs TransactionTestCase autocommit.
    """

    def setUp(self):
        # TransactionTestCase truncates the initial-data admin user that the
        # owner field defaults to.
        User.objects.get_or_create(username="admin")
        borders = GeoPolygon.objects.create(
            geom="MULTIPOLYGON(((0 0, 0 1, 1 1, 1 0, 0 0)))"
        )
        self.region = Region.objects.create(
            name="Collector Region", country="DE", borders=borders
        )
        self.catchment = CollectionCatchment.objects.create(
            name="Collector Catchment", region=self.region
        )
        self.collector = Collector.objects.create(
            name="Geo Collector",
            catchment=self.catchment,
            publication_status=UserCreatedObject.STATUS_PUBLISHED,
        )
        self.url = reverse("api-collector-geojson")
        caches[settings.GEOJSON_CACHE].clear()

    def test_geojson_response_rotates_after_border_edit(self):
        first = self.client.get(self.url, REMOTE_ADDR="10.9.10.7")
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(first["X-Cache-Status"], "MISS")

        self.region.borders.geom = "MULTIPOLYGON(((0 0, 0 2, 2 2, 2 0, 0 0)))"
        self.region.borders.save()

        second = self.client.get(self.url, REMOTE_ADDR="10.9.10.7")
        self.assertEqual(second["X-Cache-Status"], "MISS")
        self.assertNotEqual(second["X-Data-Version"], first["X-Data-Version"])


class CollectionReviewActionApiTestCase(APITestCase):
    """Collection review actions keep independent evidence lifecycles intact.

    CPV/ACPV records are independent reviewable objects: registering or
    approving a collection must not transition them."""

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.owner = User.objects.create_user(username="owner")
        cls.other_owner = User.objects.create_user(username="other-owner")
        cls.staff = User.objects.create_user(username="staff", is_staff=True)
        # Review actions require the explicit moderation capability; the
        # staff flag alone grants nothing.
        cls.staff.user_permissions.add(
            Permission.objects.get(
                codename="can_moderate_collection",
                content_type=ContentType.objects.get_for_model(Collection),
            )
        )

        cls.catchment = CollectionCatchment.objects.create(name="Test Catchment")
        cls.collector = Collector.objects.create(name="Test Collector")
        cls.collection_system = CollectionSystem.objects.create(
            name="Test Collection System"
        )
        cls.waste_category = WasteCategory.objects.create(name="Test Waste Category")
        cls.frequency = CollectionFrequency.objects.create(name="Test Frequency")
        cls.fee_system = FeeSystem.objects.create(name="Test Fee System")

        cls.unit = Unit.objects.create(name="Test Unit", publication_status="published")
        cls.property = Property.objects.create(
            name="Test Property",
            publication_status="published",
        )
        cls.property.allowed_units.add(cls.unit)

    def _create_collection(self, name, owner, publication_status):
        collection = Collection.objects.create(
            name=name,
            owner=owner,
            catchment=self.catchment,
            waste_category=self.waste_category,
            collection_system=self.collection_system,
            publication_status=publication_status,
            collector=self.collector,
            fee_system=self.fee_system,
            frequency=self.frequency,
        )
        source = Source.objects.create(
            owner=owner,
            title=f"{name} Source",
            abbreviation=f"{name}-source",
            url=f"https://example.com/{name.lower().replace(' ', '-')}",
        )
        collection.sources.add(source)
        return collection

    def _create_cpv(self, collection, owner, status, year=2020):
        return CollectionPropertyValue.objects.create(
            collection=collection,
            property=self.property,
            unit=self.unit,
            owner=owner,
            publication_status=status,
            year=year,
            average=10.0,
        )

    def _create_acpv(self, collections, owner, status, year=2020):
        acpv = AggregatedCollectionPropertyValue.objects.create(
            property=self.property,
            unit=self.unit,
            owner=owner,
            publication_status=status,
            year=year,
            average=20.0,
        )
        acpv.collections.set(collections)
        return acpv

    def test_register_for_review_does_not_cascade_property_values(self):
        collection = self._create_collection(
            "Collection Submit",
            owner=self.owner,
            publication_status="private",
        )
        cpv_private = self._create_cpv(collection, self.owner, "private")
        cpv_declined = self._create_cpv(collection, self.owner, "declined", year=2021)
        cpv_published = self._create_cpv(collection, self.owner, "published", year=2022)
        acpv_private = self._create_acpv([collection], self.owner, "private")

        self.client.force_login(self.owner)
        url = reverse(
            "api-waste-collection-register-for-review", kwargs={"pk": collection.pk}
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        collection.refresh_from_db()
        cpv_private.refresh_from_db()
        cpv_declined.refresh_from_db()
        cpv_published.refresh_from_db()
        acpv_private.refresh_from_db()

        self.assertEqual(collection.publication_status, "review")
        self.assertEqual(cpv_private.publication_status, "private")
        self.assertEqual(cpv_declined.publication_status, "declined")
        self.assertEqual(cpv_published.publication_status, "published")
        self.assertEqual(acpv_private.publication_status, "private")

    def test_approve_does_not_cascade_property_values(self):
        collection = self._create_collection(
            "Collection Approve",
            owner=self.owner,
            publication_status="review",
        )
        cpv_owner = self._create_cpv(collection, self.owner, "review")
        cpv_other = self._create_cpv(collection, self.other_owner, "review", year=2021)
        acpv_review = self._create_acpv([collection], self.owner, "review")

        self.client.force_login(self.staff)
        url = reverse("api-waste-collection-approve", kwargs={"pk": collection.pk})
        response = self.client.post(
            url, {"expected_revision": collection.content_revision}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        collection.refresh_from_db()
        cpv_owner.refresh_from_db()
        cpv_other.refresh_from_db()
        acpv_review.refresh_from_db()

        self.assertEqual(collection.publication_status, "published")
        self.assertEqual(cpv_owner.publication_status, "review")
        self.assertIsNone(cpv_owner.approved_by)
        self.assertEqual(cpv_other.publication_status, "review")
        self.assertIsNone(cpv_other.approved_by)
        self.assertEqual(acpv_review.publication_status, "review")
        self.assertIsNone(acpv_review.approved_by)

    def test_reject_does_not_decline_independent_property_values(self):
        collection = self._create_collection(
            "Collection Reject",
            owner=self.owner,
            publication_status="review",
        )
        cpv_other = self._create_cpv(collection, self.other_owner, "review")
        acpv_other = self._create_acpv([collection], self.other_owner, "review")

        self.client.force_login(self.staff)
        url = reverse("api-waste-collection-reject", kwargs={"pk": collection.pk})
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        collection.refresh_from_db()
        cpv_other.refresh_from_db()
        acpv_other.refresh_from_db()

        self.assertEqual(collection.publication_status, "declined")
        self.assertEqual(cpv_other.publication_status, "review")
        self.assertEqual(acpv_other.publication_status, "review")


class CollectionImporterWorkflowTestCase(APITestCase):
    """Verify CollectionImporter uses the proper submit_for_review workflow.

    When publication_status='review', collections must be created as private
    and then submitted via submit_for_review(), so that submitted_at is set
    and a ReviewAction(submitted) is created — identical to the UI workflow.
    """

    @classmethod
    def setUpTestData(cls):
        import datetime

        ensure_test_default_owner()
        call_command("sync_roles", "--apply", stdout=StringIO(), stderr=StringIO())
        cls.owner = User.objects.create_user(username="importer-owner")
        # Baseline contributor role supplies the required create capabilities;
        # the staff flag alone no longer passes the import gate.
        cls.staff_owner = User.objects.create_user(
            username="importer-staff", is_staff=True
        )
        cls.catchment = CollectionCatchment.objects.create(
            name="Importer Test Catchment"
        )
        cls.collection_system = CollectionSystem.objects.create(
            name="Importer Test System"
        )
        cls.waste_category = WasteCategory.objects.create(name="Importer Test Category")
        cls.valid_from = datetime.date(2099, 6, 1)

    def _make_record(self):
        return {
            "nuts_or_lau_id": None,
            "catchment_name": self.catchment.name,
            "collection_system": self.collection_system.name,
            "waste_category": self.waste_category.name,
            "valid_from": self.valid_from,
            "valid_until": None,
            "collector": None,
            "fee_system": None,
            "frequency": None,
            "participation_policy": None,
            "min_bin_size": None,
            "required_bin_capacity": None,
            "required_bin_capacity_reference": None,
            "allowed_materials": "",
            "forbidden_materials": "",
            "description": "",
            "sources": ["Importer review source"],
            "property_values": [],
            "flyer_urls": [],
        }

    def test_import_as_private_stays_private(self):
        """Collections imported with publication_status='private' have no ReviewAction."""
        importer = CollectionImporter(owner=self.owner, publication_status="private")
        stats = importer.run([self._make_record()])
        self.assertEqual(stats["created"], 1)

        collection = Collection.objects.get(
            owner=self.owner,
            valid_from=self.valid_from,
            collection_system=self.collection_system,
        )
        self.assertEqual(collection.publication_status, "private")
        self.assertIsNone(collection.submitted_at)
        self.assertFalse(
            ReviewAction.for_object(collection)
            .filter(action=ReviewAction.ACTION_SUBMITTED)
            .exists()
        )
        collection.delete()

    def test_import_as_review_uses_submit_workflow(self):
        """Collections imported with publication_status='review' go through submit_for_review()."""
        importer = CollectionImporter(owner=self.owner, publication_status="review")
        stats = importer.run([self._make_record()])
        self.assertEqual(stats["created"], 1)

        collection = Collection.objects.get(
            owner=self.owner,
            valid_from=self.valid_from,
            collection_system=self.collection_system,
        )
        self.assertEqual(collection.publication_status, "review")
        self.assertIsNotNone(collection.submitted_at)
        self.assertTrue(
            ReviewAction.for_object(collection)
            .filter(action=ReviewAction.ACTION_SUBMITTED)
            .exists()
        )

    def test_import_dry_run_creates_no_records(self):
        """Dry run must not persist any collection or ReviewAction."""
        importer = CollectionImporter(owner=self.owner, publication_status="review")
        stats = importer.run([self._make_record()], dry_run=True)
        self.assertEqual(stats["created"], 1)

        self.assertFalse(
            Collection.objects.filter(
                owner=self.owner,
                valid_from=self.valid_from,
                collection_system=self.collection_system,
            ).exists()
        )

    def test_import_review_comment_creates_comment_review_action(self):
        importer = CollectionImporter(owner=self.owner, publication_status="private")
        stats = importer.run(
            [
                self._make_record()
                | {"review_comment": "Please verify unresolved bag map interpretation."}
            ]
        )
        self.assertEqual(stats["created"], 1)
        self.assertEqual(stats["review_comments_created"], 1)

        collection = Collection.objects.get(
            owner=self.owner,
            valid_from=self.valid_from,
            collection_system=self.collection_system,
        )
        comment_action = ReviewAction.for_object(collection).get(
            action=ReviewAction.ACTION_COMMENT,
            user=self.owner,
        )
        self.assertIn(
            "Please verify unresolved bag map interpretation.",
            comment_action.comment,
        )

    def test_import_review_comment_in_dry_run_counts_without_persisting(self):
        importer = CollectionImporter(owner=self.owner, publication_status="private")
        stats = importer.run(
            [
                self._make_record()
                | {"review_comment": "Please verify unresolved dry-run map issue."}
            ],
            dry_run=True,
        )

        self.assertEqual(stats["created"], 1)
        self.assertEqual(stats["review_comments_created"], 1)
        self.assertFalse(
            Collection.objects.filter(
                owner=self.owner,
                valid_from=self.valid_from,
                collection_system=self.collection_system,
            ).exists()
        )

    def test_bulk_import_endpoint_is_disabled(self):
        """The bulk-import HTTP entry point is disabled.

        ``CollectionImporter`` performs writes on existing records that the
        ``add_collection`` capability cannot authorize, so the route is removed
        until importer operations route through governed persistence. Importer
        behavior itself stays covered by the unit tests above.
        """
        self.client.force_login(self.staff_owner)

        response = self.client.post(
            "/waste_collection/api/collection/import/",
            {
                "records": [self._make_record()],
                "publication_status": "private",
                "dry_run": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(
            Collection.objects.filter(
                owner=self.staff_owner,
                valid_from=self.valid_from,
                collection_system=self.collection_system,
            ).exists()
        )


class CollectionMutationApiTestCase(APITestCase):
    """Tests for programmatic collection creation and new-version endpoints."""

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        ensure_distribution_data(stdout=StringIO())
        call_command("sync_roles", "--apply", stdout=StringIO(), stderr=StringIO())
        months_distribution = TemporalDistribution.objects.get(
            name="Months of the year"
        )
        months_distribution.publication_status = "published"
        months_distribution.save(update_fields=["publication_status"])
        Timestep.objects.filter(distribution=months_distribution).update(
            publication_status="published"
        )
        cls.owner = User.objects.create_user(username="agent-owner")
        cls.other_user = User.objects.create_user(username="agent-other")
        cls.staff = User.objects.create_user(username="agent-staff", is_staff=True)

        cls.catchment = CollectionCatchment.objects.create(
            name="Agent Catchment", publication_status="published"
        )
        cls.collection_system = CollectionSystem.objects.create(
            name="Agent System", publication_status="published"
        )
        cls.waste_category = WasteCategory.objects.create(
            name="Agent Waste", publication_status="published"
        )
        cls.collector = Collector.objects.create(
            name="Agent Collector", publication_status="published"
        )
        cls.frequency = CollectionFrequency.objects.create(
            name="Agent Frequency", publication_status="published"
        )
        cls.fee_system = FeeSystem.objects.create(
            name="Agent Fee", publication_status="published"
        )
        cls.bin_configuration = BinConfiguration.objects.create(
            name="Agent Sorting", publication_status="published"
        )
        cls.allowed_material = Material.objects.create(
            name="Agent Allowed Material",
            owner=cls.owner,
            publication_status="published",
        )
        cls.updated_collector = Collector.objects.create(
            name="Updated Agent Collector", owner=cls.owner
        )
        cls.updated_allowed_material = Material.objects.create(
            name="Agent Updated Allowed Material", owner=cls.owner
        )
        cls.forbidden_material = Material.objects.create(
            name="Agent Forbidden Material",
            owner=cls.owner,
            publication_status="published",
        )
        cls.source = Source.objects.create(
            owner=cls.owner,
            title="Agent Source",
            abbreviation="AgentSource",
            url="https://example.com/source",
        )
        cls.property = Property.objects.create(
            name="Agent Property", publication_status="published"
        )
        cls.unit = Unit.objects.create(
            name="Agent Unit", publication_status="published"
        )
        cls.property.allowed_units.add(cls.unit)

        cls.predecessor = Collection.objects.create(
            owner=cls.owner,
            publication_status="published",
            catchment=cls.catchment,
            collector=cls.collector,
            collection_system=cls.collection_system,
            waste_category=cls.waste_category,
            frequency=cls.frequency,
            fee_system=cls.fee_system,
            bin_configuration=cls.bin_configuration,
            valid_from=date(2024, 1, 1),
            description="predecessor",
        )
        cls.predecessor.allowed_materials.add(cls.allowed_material)
        cls.predecessor.forbidden_materials.add(cls.forbidden_material)
        cls.private_predecessor = Collection.objects.create(
            owner=cls.owner,
            publication_status="private",
            catchment=cls.catchment,
            collector=cls.collector,
            collection_system=cls.collection_system,
            waste_category=cls.waste_category,
            frequency=cls.frequency,
            fee_system=cls.fee_system,
            bin_configuration=cls.bin_configuration,
            valid_from=date(2024, 6, 1),
            description="private predecessor",
        )
        cls.private_predecessor.allowed_materials.add(cls.allowed_material)
        cls.private_predecessor.forbidden_materials.add(cls.forbidden_material)
        cls.predecessor.sources.add(cls.source)
        cls.predecessor_flyer = WasteFlyer.objects.create(
            owner=cls.owner,
            title="Predecessor flyer",
            publication_status="private",
            url="https://example.com/predecessor-flyer",
        )
        cls.predecessor.flyers.add(cls.predecessor_flyer)

    def _seasonal_frequency_payload(self, *, name="", submit_for_review=True):
        return {
            "name": name,
            "description": "Nordwestmecklenburg GER seasonal cadence.",
            "submit_for_review": submit_for_review,
            "rows": [
                {
                    "distribution": "Months of the year",
                    "first_timestep": "March",
                    "last_timestep": "October",
                    "standard_cadence": "every_two_weeks",
                },
                {
                    "distribution": "Months of the year",
                    "first_timestep": "November",
                    "last_timestep": "February",
                    "standard_cadence": "every_four_weeks",
                },
            ],
        }

    def test_create_endpoint_requires_add_permission(self):
        user = User.objects.create_user(username="agent-no-perm")
        user.groups.clear()
        self.client.force_login(user)

        response = self.client.post(
            reverse("api-waste-collection-create"),
            {
                "catchment": self.catchment.pk,
                "waste_category": self.waste_category.pk,
                "collection_system": self.collection_system.pk,
                "valid_from": "2025-01-01",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_endpoint_private_draft_when_submit_disabled(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("api-waste-collection-create"),
            {
                "catchment": self.catchment.pk,
                "waste_category": self.waste_category.pk,
                "collection_system": self.collection_system.pk,
                "collector": self.collector.pk,
                "frequency": self.frequency.pk,
                "fee_system": self.fee_system.pk,
                "bin_configuration": self.bin_configuration.pk,
                "allowed_materials": [self.allowed_material.pk],
                "forbidden_materials": [self.forbidden_material.pk],
                "sources": [self.source.pk],
                "flyer_urls": ["https://example.com/new-flyer"],
                "valid_from": "2025-01-01",
                "description": "Agent draft",
                "submit_for_review": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.data["submitted"])

        collection = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(collection.publication_status, "private")
        self.assertIsNone(collection.submitted_at)
        self.assertEqual(collection.sources.count(), 1)
        self.assertEqual(collection.flyers.count(), 1)
        self.assertFalse(
            ReviewAction.for_object(collection)
            .filter(action=ReviewAction.ACTION_SUBMITTED)
            .exists()
        )

    def test_create_endpoint_submits_for_review(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("api-waste-collection-create"),
            {
                "catchment": self.catchment.pk,
                "waste_category": self.waste_category.pk,
                "collection_system": self.collection_system.pk,
                "sources": [self.source.pk],
                "valid_from": "2025-02-01",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data["submitted"])

        collection = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(collection.publication_status, "review")
        self.assertIsNotNone(collection.submitted_at)
        self.assertTrue(
            ReviewAction.for_object(collection)
            .filter(action=ReviewAction.ACTION_SUBMITTED)
            .exists()
        )

    def test_create_rejects_unreadable_source_without_partial_collection(self):
        before_ids = set(Collection.objects.values_list("pk", flat=True))
        self.client.force_login(self.other_user)
        response = self.client.post(
            reverse("api-waste-collection-create"),
            {
                "catchment": self.catchment.pk,
                "waste_category": self.waste_category.pk,
                "collection_system": self.collection_system.pk,
                "sources": [self.source.pk],
                "valid_from": "2025-02-01",
                "submit_for_review": False,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            set(Collection.objects.values_list("pk", flat=True)), before_ids
        )

    def test_create_endpoint_submits_without_source_or_flyer(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("api-waste-collection-create"),
            {
                "catchment": self.catchment.pk,
                "waste_category": self.waste_category.pk,
                "collection_system": self.collection_system.pk,
                "valid_from": "2025-02-15",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        collection = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(collection.publication_status, "review")
        self.assertIsNotNone(collection.submitted_at)
        self.assertFalse(collection.sources.exists())
        self.assertFalse(collection.flyers.exists())

    def test_create_endpoint_submits_with_checked_invalid_source(self):
        self.client.force_login(self.owner)
        invalid_source = Source.objects.create(
            owner=self.owner,
            title="Invalid review source",
            abbreviation="InvalidReviewSource",
            url="https://example.com/invalid-source",
            url_valid=False,
            url_checked=date(2025, 2, 1),
        )

        response = self.client.post(
            reverse("api-waste-collection-create"),
            {
                "catchment": self.catchment.pk,
                "waste_category": self.waste_category.pk,
                "collection_system": self.collection_system.pk,
                "sources": [invalid_source.pk],
                "valid_from": "2025-02-16",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        collection = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(collection.publication_status, "review")
        self.assertIsNotNone(collection.submitted_at)
        self.assertTrue(collection.sources.filter(pk=invalid_source.pk).exists())

    def test_create_endpoint_validates_dates(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("api-waste-collection-create"),
            {
                "catchment": self.catchment.pk,
                "waste_category": self.waste_category.pk,
                "collection_system": self.collection_system.pk,
                "valid_from": "2025-02-01",
                "valid_until": "2025-01-01",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("valid_until", response.data)

    def test_property_value_create_endpoint_is_disabled(self):
        """The property-value create HTTP entry point is disabled.

        The trusted ``CollectionImporter`` matches existing values by
        collection/property/unit/year without ownership or editability
        checks and attaches sources to them directly, so the route is
        removed until those writes route through governed persistence —
        the same reason ``bulk_import`` is disabled. No value may be
        created or matched.
        """
        with self.assertRaises(NoReverseMatch):
            reverse("api-waste-collection-property-value-create")

        self.client.force_login(self.other_user)
        response = self.client.post(
            "/waste_collection/api/collection/property-value/create/",
            {
                "collection": self.predecessor.pk,
                "property_id": self.property.pk,
                "unit_name": self.unit.name,
                "year": 2025,
                "average": 42.0,
                "submit_for_review": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(
            CollectionPropertyValue.objects.filter(
                collection=self.predecessor,
                property=self.property,
                unit=self.unit,
                year=2025,
            ).exists()
        )

    def test_aggregated_property_value_create_endpoint_is_disabled(self):
        """The aggregated property-value create HTTP entry point is disabled
        for the same ungoverned importer writes."""
        with self.assertRaises(NoReverseMatch):
            reverse("api-waste-collection-aggregated-property-value-create")

        self.client.force_login(self.other_user)
        response = self.client.post(
            "/waste_collection/api/collection/aggregated-property-value/create/",
            {
                "collections": [self.predecessor.pk],
                "property_id": self.property.pk,
                "unit_name": self.unit.name,
                "year": 2025,
                "average": 42.0,
                "submit_for_review": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(
            AggregatedCollectionPropertyValue.objects.filter(
                owner=self.other_user,
                property=self.property,
                unit=self.unit,
                year=2025,
            ).exists()
        )

    def test_create_frequency_endpoint_requires_add_permission(self):
        user = User.objects.create_user(username="agent-no-frequency-perm")
        user.groups.clear()
        self.client.force_login(user)

        response = self.client.post(
            reverse("api-waste-collection-frequency-create"),
            self._seasonal_frequency_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_frequency_endpoint_creates_exact_schedule_and_submits(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("api-waste-collection-frequency-create"),
            self._seasonal_frequency_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data["created"])
        self.assertTrue(response.data["submitted"])
        self.assertEqual(
            response.data["name"],
            "Seasonal; 1 per 2 weeks from March-October; 1 per 4 weeks from November-February",
        )

        frequency = CollectionFrequency.objects.get(pk=response.data["id"])
        self.assertEqual(frequency.owner, self.owner)
        self.assertEqual(frequency.publication_status, "review")
        self.assertEqual(frequency.type, "Seasonal")
        self.assertEqual(
            frequency.name,
            "Seasonal; 1 per 2 weeks from March-October; 1 per 4 weeks from November-February",
        )
        self.assertTrue(
            ReviewAction.for_object(frequency)
            .filter(action=ReviewAction.ACTION_SUBMITTED)
            .exists()
        )

        rows = list(
            CollectionCountOptions.objects.filter(frequency=frequency)
            .select_related("season__first_timestep", "season__last_timestep")
            .order_by("season__first_timestep__order")
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            [
                (
                    row.season.first_timestep.name,
                    row.season.last_timestep.name,
                    row.standard,
                    row.publication_status,
                )
                for row in rows
            ],
            [
                ("March", "October", 17, "review"),
                ("November", "February", 4, "review"),
            ],
        )

    def test_create_frequency_endpoint_reuses_existing_visible_frequency(self):
        existing_frequency = CollectionFrequency.objects.create(
            owner=self.owner,
            publication_status="private",
            name="Seasonal; 1 per 2 weeks from March-October; 1 per 4 weeks from November-February",
            type="Seasonal",
        )

        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("api-waste-collection-frequency-create"),
            self._seasonal_frequency_payload(submit_for_review=False),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["created"])
        self.assertEqual(response.data["id"], existing_frequency.pk)
        self.assertEqual(
            CollectionCountOptions.objects.filter(frequency=existing_frequency).count(),
            0,
        )

    def test_update_endpoint_denies_non_owner(self):
        # A private collection is invisible to non-owners: the update
        # endpoint must not leak its existence with a 403.
        self.client.force_login(self.other_user)

        response = self.client.post(
            reverse(
                "api-waste-collection-update",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {
                "expected_catchment": str(self.private_predecessor.catchment),
                "expected_waste_category": str(
                    self.private_predecessor.effective_waste_category
                ),
                "expected_collection_system": str(
                    self.private_predecessor.collection_system
                ),
                "expected_publication_status": self.private_predecessor.publication_status,
                "expected_valid_from": self.private_predecessor.valid_from.isoformat(),
                "description": "intruder update",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_endpoint_rejects_identity_mismatch(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse(
                "api-waste-collection-update",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {
                "expected_catchment": "Wrong Catchment",
                "expected_waste_category": str(
                    self.private_predecessor.effective_waste_category
                ),
                "expected_collection_system": str(
                    self.private_predecessor.collection_system
                ),
                "expected_publication_status": self.private_predecessor.publication_status,
                "expected_valid_from": self.private_predecessor.valid_from.isoformat(),
                "description": "mismatch update",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("mismatches", response.data)
        self.private_predecessor.refresh_from_db()
        self.assertEqual(self.private_predecessor.description, "private predecessor")

    def test_update_endpoint_enriches_existing_collection(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse(
                "api-waste-collection-update",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {
                "expected_catchment": str(self.private_predecessor.catchment),
                "expected_waste_category": str(
                    self.private_predecessor.effective_waste_category
                ),
                "expected_collection_system": str(
                    self.private_predecessor.collection_system
                ),
                "expected_publication_status": self.private_predecessor.publication_status,
                "expected_valid_from": self.private_predecessor.valid_from.isoformat(),
                "allowed_materials": [self.updated_allowed_material.pk],
                "description": "updated in place",
                "sources": [self.source.pk],
                "flyer_urls": ["https://example.com/updated-flyer"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["updated"])

        self.private_predecessor.refresh_from_db()
        self.assertEqual(self.private_predecessor.description, "updated in place")
        self.assertEqual(
            list(
                self.private_predecessor.allowed_materials.values_list(
                    "name", flat=True
                )
            ),
            [self.updated_allowed_material.name],
        )
        self.assertTrue(
            self.private_predecessor.sources.filter(pk=self.source.pk).exists()
        )
        self.assertTrue(
            self.private_predecessor.flyers.filter(
                url="https://example.com/updated-flyer"
            ).exists()
        )

    def test_update_collection_legacy_endpoint_alias_enriches_existing_collection(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse(
                "api-waste-collection-update-collection",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {
                "expected_catchment": str(self.private_predecessor.catchment),
                "expected_waste_category": str(
                    self.private_predecessor.effective_waste_category
                ),
                "expected_collection_system": str(
                    self.private_predecessor.collection_system
                ),
                "expected_publication_status": self.private_predecessor.publication_status,
                "expected_valid_from": self.private_predecessor.valid_from.isoformat(),
                "description": "updated through legacy MCP alias",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["updated"])

        self.private_predecessor.refresh_from_db()
        self.assertEqual(
            self.private_predecessor.description,
            "updated through legacy MCP alias",
        )

    def test_update_endpoint_replaces_sources_when_provided(self):
        self.client.force_login(self.owner)
        stale_source = Source.objects.create(
            owner=self.owner,
            title="Stale Agent Source",
            abbreviation="StaleAgentSource",
            url="https://example.com/stale-source",
        )
        stale_flyer = WasteFlyer.objects.create(
            owner=self.owner,
            title="Stale Agent Flyer",
            publication_status="private",
            url="https://example.com/stale-flyer",
        )
        self.private_predecessor.sources.add(stale_source)
        self.private_predecessor.flyers.add(stale_flyer)

        response = self.client.post(
            reverse(
                "api-waste-collection-update",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {
                "expected_catchment": str(self.private_predecessor.catchment),
                "expected_waste_category": str(
                    self.private_predecessor.effective_waste_category
                ),
                "expected_collection_system": str(
                    self.private_predecessor.collection_system
                ),
                "expected_publication_status": self.private_predecessor.publication_status,
                "expected_valid_from": self.private_predecessor.valid_from.isoformat(),
                "sources": [self.source.pk],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.private_predecessor.refresh_from_db()
        self.assertEqual(
            list(self.private_predecessor.sources.values_list("pk", flat=True)),
            [self.source.pk],
        )
        self.assertEqual(
            list(self.private_predecessor.flyers.values_list("pk", flat=True)),
            [stale_flyer.pk],
        )

    def test_update_endpoint_appends_flyers_when_provided(self):
        self.client.force_login(self.owner)
        stale_source = Source.objects.create(
            owner=self.owner,
            title="Stale Agent Source",
            abbreviation="StaleAgentSource2",
            url="https://example.com/stale-source-2",
        )
        stale_flyer = WasteFlyer.objects.create(
            owner=self.owner,
            title="Stale Agent Flyer",
            publication_status="private",
            url="https://example.com/stale-flyer-2",
        )
        self.private_predecessor.sources.add(stale_source)
        self.private_predecessor.flyers.add(stale_flyer)

        response = self.client.post(
            reverse(
                "api-waste-collection-update",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {
                "expected_catchment": str(self.private_predecessor.catchment),
                "expected_waste_category": str(
                    self.private_predecessor.effective_waste_category
                ),
                "expected_collection_system": str(
                    self.private_predecessor.collection_system
                ),
                "expected_publication_status": self.private_predecessor.publication_status,
                "expected_valid_from": self.private_predecessor.valid_from.isoformat(),
                "flyer_urls": ["https://example.com/replacement-flyer"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.private_predecessor.refresh_from_db()
        self.assertEqual(
            list(self.private_predecessor.sources.values_list("pk", flat=True)),
            [stale_source.pk],
        )
        self.assertEqual(
            set(self.private_predecessor.flyers.values_list("url", flat=True)),
            {
                "https://example.com/stale-flyer-2",
                "https://example.com/replacement-flyer",
            },
        )

    def test_update_endpoint_replaces_flyers_only_when_explicitly_requested(self):
        self.client.force_login(self.owner)
        stale_flyer = WasteFlyer.objects.create(
            owner=self.owner,
            title="Stale Agent Flyer",
            publication_status="private",
            url="https://example.com/stale-flyer-explicit-replacement",
        )
        self.private_predecessor.flyers.add(stale_flyer)

        response = self.client.post(
            reverse(
                "api-waste-collection-update",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {
                "expected_catchment": str(self.private_predecessor.catchment),
                "expected_waste_category": str(
                    self.private_predecessor.effective_waste_category
                ),
                "expected_collection_system": str(
                    self.private_predecessor.collection_system
                ),
                "expected_publication_status": self.private_predecessor.publication_status,
                "expected_valid_from": self.private_predecessor.valid_from.isoformat(),
                "flyer_urls": ["https://example.com/replacement-flyer"],
                "replace_flyer_urls": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            list(self.private_predecessor.flyers.values_list("url", flat=True)),
            ["https://example.com/replacement-flyer"],
        )

    def test_update_endpoint_accepts_id_identity_comments_alias_and_string_flyers(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse(
                "api-waste-collection-update",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {
                "expected_catchment_id": self.private_predecessor.catchment_id,
                "expected_waste_category_id": self.private_predecessor.waste_category_id,
                "expected_collection_system_id": (
                    self.private_predecessor.collection_system_id
                ),
                "expected_publication_status": self.private_predecessor.publication_status,
                "expected_valid_from": self.private_predecessor.valid_from.isoformat(),
                "collector": self.updated_collector.pk,
                "comments": "updated via comments alias",
                "flyer_urls": "https://example.com/alias-flyer-a, https://example.com/alias-flyer-b",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["updated"])

        self.private_predecessor.refresh_from_db()
        self.assertEqual(self.private_predecessor.collector, self.updated_collector)
        self.assertEqual(
            self.private_predecessor.description, "updated via comments alias"
        )
        self.assertTrue(
            self.private_predecessor.flyers.filter(
                url="https://example.com/alias-flyer-a"
            ).exists()
        )
        self.assertTrue(
            self.private_predecessor.flyers.filter(
                url="https://example.com/alias-flyer-b"
            ).exists()
        )

    def test_create_endpoint_accepts_comments_alias_and_string_flyers(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("api-waste-collection-create"),
            {
                "catchment": self.catchment.pk,
                "waste_category": self.waste_category.pk,
                "collection_system": self.collection_system.pk,
                "valid_from": "2025-05-01",
                "comments": "created via comments alias",
                "flyer_urls": "https://example.com/create-flyer-a, https://example.com/create-flyer-b",
                "submit_for_review": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        collection = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(collection.description, "created via comments alias")
        self.assertTrue(
            collection.flyers.filter(url="https://example.com/create-flyer-a").exists()
        )
        self.assertTrue(
            collection.flyers.filter(url="https://example.com/create-flyer-b").exists()
        )

    def test_new_version_with_add_permission_succeeds(self):
        self.source.publication_status = "published"
        self.source.save(update_fields=["publication_status"])
        self.predecessor_flyer.publication_status = "published"
        self.predecessor_flyer.save(update_fields=["publication_status"])
        self.client.force_login(self.other_user)

        response = self.client.post(
            reverse(
                "api-waste-collection-new-version",
                kwargs={"pk": self.predecessor.pk},
            ),
            {"valid_from": "2025-03-01"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        successor = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(successor.owner, self.other_user)
        self.assertTrue(successor.predecessors.filter(pk=self.predecessor.pk).exists())

    def test_new_version_without_add_permission_is_denied_for_published_predecessor(
        self,
    ):
        user = User.objects.create_user(username="agent-no-add-version")
        user.groups.clear()
        self.client.force_login(user)

        response = self.client.post(
            reverse(
                "api-waste-collection-new-version",
                kwargs={"pk": self.predecessor.pk},
            ),
            {"valid_from": "2025-03-15"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_new_version_drops_an_unreadable_inherited_source(self):
        self.client.force_login(self.other_user)
        response = self.client.post(
            reverse(
                "api-waste-collection-new-version",
                kwargs={"pk": self.predecessor.pk},
            ),
            {"valid_from": "2025-03-15", "submit_for_review": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        version = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(version.owner, self.other_user)
        self.assertFalse(version.sources.filter(pk=self.source.pk).exists())
        self.assertTrue(version.predecessors.filter(pk=self.predecessor.pk).exists())

    def test_new_version_rejects_private_predecessor_of_other_user(self):
        user = User.objects.create_user(username="agent-private-denied")
        self.client.force_login(user)

        response = self.client.post(
            reverse(
                "api-waste-collection-new-version",
                kwargs={"pk": self.private_predecessor.pk},
            ),
            {"valid_from": "2025-04-01"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_new_version_allows_own_private_predecessor_with_add_permission(self):
        user = User.objects.create_user(username="agent-own-private")
        own_predecessor = Collection.objects.create(
            owner=user,
            publication_status="private",
            catchment=self.catchment,
            collector=self.collector,
            collection_system=self.collection_system,
            waste_category=self.waste_category,
            frequency=self.frequency,
            fee_system=self.fee_system,
            bin_configuration=self.bin_configuration,
            valid_from=date(2024, 7, 1),
            description="own private predecessor",
        )
        self.client.force_login(user)

        response = self.client.post(
            reverse(
                "api-waste-collection-new-version",
                kwargs={"pk": own_predecessor.pk},
            ),
            {
                "valid_from": "2025-04-02",
                "submit_for_review": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        successor = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(successor.owner, user)
        self.assertTrue(successor.predecessors.filter(pk=own_predecessor.pk).exists())

    def test_new_version_creates_predecessor_link_and_submits(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse(
                "api-waste-collection-new-version",
                kwargs={"pk": self.predecessor.pk},
            ),
            {
                "valid_from": "2025-03-01",
                "description": "agent successor",
                "submit_for_review": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["predecessor_id"], self.predecessor.pk)
        self.assertTrue(response.data["submitted"])

        successor = Collection.objects.get(pk=response.data["id"])
        self.assertTrue(successor.predecessors.filter(pk=self.predecessor.pk).exists())
        self.assertEqual(successor.publication_status, "review")
        self.assertIsNotNone(successor.submitted_at)
        self.assertEqual(successor.sources.count(), 1)
        self.assertTrue(successor.flyers.filter(pk=self.predecessor_flyer.pk).exists())
        self.assertTrue(
            ReviewAction.for_object(successor)
            .filter(action=ReviewAction.ACTION_SUBMITTED)
            .exists()
        )

    def test_new_version_accepts_comments_alias_and_string_flyers(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse(
                "api-waste-collection-new-version",
                kwargs={"pk": self.predecessor.pk},
            ),
            {
                "valid_from": "2025-04-01",
                "comments": "successor via comments alias",
                "flyer_urls": "https://example.com/version-flyer-a, https://example.com/version-flyer-b",
                "submit_for_review": False,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        successor = Collection.objects.get(pk=response.data["id"])
        self.assertEqual(successor.description, "successor via comments alias")
        self.assertTrue(
            successor.flyers.filter(url="https://example.com/version-flyer-a").exists()
        )
        self.assertTrue(
            successor.flyers.filter(url="https://example.com/version-flyer-b").exists()
        )


class GreenWasteCollectionSystemCountViewSetTests(APITestCase):
    """Tests for Green Waste collection-system count atlas endpoint."""

    endpoint = "/waste_collection/waste-atlas/api/green-waste-collection-system-count/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region = Region.objects.create(name="Region DE", country="DE")
        cls.catchment_a = CollectionCatchment.objects.create(
            name="Catchment A",
            region=cls.region,
        )
        cls.catchment_b = CollectionCatchment.objects.create(
            name="Catchment B",
            region=cls.region,
        )

        cls.d2d = CollectionSystem.objects.create(name="Door to door")
        cls.bring_point = CollectionSystem.objects.create(name="Bring point")
        cls.recycling = CollectionSystem.objects.create(name="Recycling centre")

        cls.green_category = WasteCategory.objects.create(name="Green waste")
        cls.bio_category = WasteCategory.objects.create(name="Biowaste")

        cls._create_collection(
            catchment=cls.catchment_a,
            waste_category=cls.green_category,
            collection_system=cls.d2d,
            year=2024,
        )
        cls._create_collection(
            catchment=cls.catchment_a,
            waste_category=cls.green_category,
            collection_system=cls.bring_point,
            year=2024,
        )
        # Duplicate system should not increase distinct system count.
        cls._create_collection(
            catchment=cls.catchment_a,
            waste_category=cls.green_category,
            collection_system=cls.bring_point,
            year=2024,
        )

        cls._create_collection(
            catchment=cls.catchment_b,
            waste_category=cls.green_category,
            collection_system=cls.recycling,
            year=2024,
        )
        # Non-green category in the same catchment must be ignored.
        cls._create_collection(
            catchment=cls.catchment_b,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            year=2024,
        )
        # Different year must be ignored for year=2024 filter.
        cls._create_collection(
            catchment=cls.catchment_b,
            waste_category=cls.green_category,
            collection_system=cls.bring_point,
            year=2022,
        )

    @classmethod
    def _create_collection(cls, *, catchment, waste_category, collection_system, year):
        """Create a collection row for atlas endpoint test data."""
        return Collection.objects.create(
            name=f"{catchment.name}-{collection_system.name}-{year}",
            catchment=catchment,
            waste_category=waste_category,
            collection_system=collection_system,
            valid_from=date(year, 1, 1),
            publication_status="published",
        )

    def test_returns_distinct_green_waste_system_count_per_catchment(self):
        """It counts distinct systems for Green waste category only."""
        response = self.client.get(self.endpoint, {"country": "DE", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        count_by_catchment = {
            row["catchment_id"]: row["collection_system_count"] for row in response.data
        }

        self.assertEqual(count_by_catchment[self.catchment_a.id], 2)
        self.assertEqual(count_by_catchment[self.catchment_b.id], 1)
        self.assertEqual(len(count_by_catchment), 2)


class CollectionConflictViewSetTests(APITestCase):
    """Maintainer aid: catchments where >1 collection conflicts for a theme.

    The waste atlas maps can only display one value per catchment per theme.
    This endpoint highlights catchments where the dataset contains several
    collections with *different* theme values, so only one can be shown and
    the others are hidden by the theme's triage/aggregation.
    """

    endpoint = "/waste_collection/waste-atlas/api/collection-conflicts/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region = Region.objects.create(name="Region DE", country="DE")
        cls.catchment_conflict = CollectionCatchment.objects.create(
            name="Conflict",
            region=cls.region,
        )
        cls.catchment_same_system = CollectionCatchment.objects.create(
            name="Same system",
            region=cls.region,
        )
        cls.catchment_single = CollectionCatchment.objects.create(
            name="Single",
            region=cls.region,
        )
        cls.catchment_other_category = CollectionCatchment.objects.create(
            name="Other category",
            region=cls.region,
        )
        cls.catchment_other_year = CollectionCatchment.objects.create(
            name="Other year",
            region=cls.region,
        )

        cls.d2d = CollectionSystem.objects.create(name="Door to door")
        cls.bring_point = CollectionSystem.objects.create(name="Bring point")

        cls.bio_category = WasteCategory.objects.create(name="Biowaste")
        cls.food_category = WasteCategory.objects.create(name="Food waste")
        cls.residual_category = WasteCategory.objects.create(name="Residual waste")

        # Conflict: two biowaste collections with different systems.
        cls._collection(cls.catchment_conflict, cls.bio_category, cls.d2d, 2024)
        cls._collection(cls.catchment_conflict, cls.bio_category, cls.bring_point, 2024)

        # No conflict: two biowaste collections with the same system.
        cls._collection(cls.catchment_same_system, cls.bio_category, cls.d2d, 2024)
        cls._collection(cls.catchment_same_system, cls.bio_category, cls.d2d, 2024)

        # No conflict: a single biowaste collection.
        cls._collection(cls.catchment_single, cls.bio_category, cls.d2d, 2024)

        # No conflict for collection_system theme: only one biowaste collection;
        # the residual collection belongs to a different waste category scope.
        cls._collection(cls.catchment_other_category, cls.bio_category, cls.d2d, 2024)
        cls._collection(
            cls.catchment_other_category, cls.residual_category, cls.bring_point, 2024
        )

        # No conflict: a biowaste + a food-waste collection with the same system
        # (food waste is part of the collection_system theme scope).
        cls._collection(cls.catchment_other_year, cls.bio_category, cls.d2d, 2024)
        cls._collection(cls.catchment_other_year, cls.food_category, cls.d2d, 2024)
        # Different year must be ignored for year=2024.
        cls._collection(
            cls.catchment_other_year, cls.bio_category, cls.bring_point, 2022
        )

    def setUp(self):
        maintainer = User.objects.create_user("maintainer")
        maintainer.user_permissions.add(
            Permission.objects.get(
                content_type=ContentType.objects.get_for_model(Collection),
                codename="can_moderate_collection",
            )
        )
        self.client.force_login(maintainer)

    @classmethod
    def _collection(cls, catchment, waste_category, collection_system, year):
        return Collection.objects.create(
            name=f"{catchment.name}-{collection_system.name}-{year}",
            catchment=catchment,
            waste_category=waste_category,
            collection_system=collection_system,
            valid_from=date(year, 1, 1),
            publication_status="published",
        )

    def _conflict_ids(self, **params):
        params.setdefault("country", "DE")
        params.setdefault("year", 2024)
        params.setdefault("theme", "collection_system")
        response = self.client.get(self.endpoint, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {row["catchment_id"]: row for row in response.data}

    def test_returns_only_catchments_with_conflicting_systems(self):
        conflicts = self._conflict_ids()

        self.assertIn(self.catchment_conflict.id, conflicts)
        self.assertNotIn(self.catchment_same_system.id, conflicts)
        self.assertNotIn(self.catchment_single.id, conflicts)
        self.assertNotIn(self.catchment_other_category.id, conflicts)
        self.assertNotIn(self.catchment_other_year.id, conflicts)

    def test_ignores_null_collection_system_in_conflict_detection(self):
        null_system_catchment = CollectionCatchment.objects.create(
            name="Null system",
            region=self.region,
        )
        self._collection(null_system_catchment, self.bio_category, self.d2d, 2024)
        Collection.objects.create(
            name="Null system-null-2024",
            catchment=null_system_catchment,
            waste_category=self.bio_category,
            collection_system=None,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

        conflicts = self._conflict_ids()

        self.assertNotIn(null_system_catchment.id, conflicts)
        for row in conflicts.values():
            self.assertNotIn("None", row["distinct_values"])

    def test_conflict_row_reports_distinct_values_and_count(self):
        conflicts = self._conflict_ids()
        row = conflicts[self.catchment_conflict.id]

        self.assertEqual(row["distinct_count"], 2)
        self.assertEqual(
            sorted(row["distinct_values"]),
            ["Bring point", "Door to door"],
        )
        self.assertEqual(row["collection_count"], 2)

    def test_food_waste_is_part_of_collection_system_scope(self):
        """A biowaste + food-waste collection with different systems conflict."""
        catchment = CollectionCatchment.objects.create(
            name="Bio+Food conflict", region=self.region
        )
        self._collection(catchment, self.bio_category, self.d2d, 2024)
        self._collection(catchment, self.food_category, self.bring_point, 2024)

        conflicts = self._conflict_ids()
        self.assertIn(catchment.id, conflicts)
        self.assertEqual(conflicts[catchment.id]["distinct_count"], 2)

    def test_year_filter_is_honoured(self):
        conflicts = self._conflict_ids(year=2022)
        # Only the 2022 bring-point collection in catchment_other_year exists,
        # which is a single value → no conflict for year=2022.
        self.assertNotIn(self.catchment_conflict.id, conflicts)

    def test_unsupported_theme_returns_empty(self):
        conflicts = self._conflict_ids(theme="unsupported_theme")
        self.assertEqual(conflicts, {})


class WasteAtlasThrottleTests(APITestCase):
    endpoint = "/waste_collection/waste-atlas/api/green-waste-collection-system-count/"

    def setUp(self):
        self.client.defaults["REMOTE_ADDR"] = f"waste-atlas-throttle-test-{uuid4()}"
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_waste_atlas_endpoints_are_throttled(self):
        with patch(
            "rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES",
            {"waste_atlas": "1/minute"},
        ):
            first_response = self.client.get(
                self.endpoint,
                {"country": "DE", "year": 2024},
            )
            second_response = self.client.get(
                self.endpoint,
                {"country": "DE", "year": 2024},
            )

        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            second_response.status_code,
            status.HTTP_429_TOO_MANY_REQUESTS,
        )


class CataloniaCollectionSystemViewSetTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region_es = Region.objects.create(name="Catalonia", country="ES")
        cls.region_fr = Region.objects.create(name="France", country="FR")
        cls.catchment_same_bp = CollectionCatchment.objects.create(
            name="Same BP",
            region=cls.region_es,
        )
        cls.catchment_same_pap = CollectionCatchment.objects.create(
            name="Same PAP",
            region=cls.region_es,
        )
        cls.catchment_both_yes = CollectionCatchment.objects.create(
            name="Both yes",
            region=cls.region_es,
        )
        cls.catchment_both_no = CollectionCatchment.objects.create(
            name="Both no",
            region=cls.region_es,
        )
        cls.catchment_other = CollectionCatchment.objects.create(
            name="Other",
            region=cls.region_es,
        )
        cls.catchment_other_country = CollectionCatchment.objects.create(
            name="Other country",
            region=cls.region_fr,
        )

        cls.bring_point = CollectionSystem.objects.create(name="Bring point")
        cls.door_to_door = CollectionSystem.objects.create(name="Door to door")
        cls.no_collection = CollectionSystem.objects.create(
            name="No separate collection"
        )
        cls.biowaste = WasteCategory.objects.create(name="Biowaste")
        cls.residual = WasteCategory.objects.create(name="Residual waste")

        cls._create_collection(
            catchment=cls.catchment_same_bp,
            waste_category=cls.biowaste,
            collection_system=cls.bring_point,
            access_control_bp=True,
        )
        cls._create_collection(
            catchment=cls.catchment_same_bp,
            waste_category=cls.residual,
            collection_system=cls.bring_point,
            access_control_bp=True,
        )
        cls._create_collection(
            catchment=cls.catchment_same_pap,
            waste_category=cls.biowaste,
            collection_system=cls.door_to_door,
            access_control_pap=False,
        )
        cls._create_collection(
            catchment=cls.catchment_same_pap,
            waste_category=cls.residual,
            collection_system=cls.door_to_door,
            access_control_pap=False,
        )
        cls._create_collection(
            catchment=cls.catchment_both_yes,
            waste_category=cls.biowaste,
            collection_system=cls.door_to_door,
            access_control_bp=True,
            access_control_pap=True,
        )
        cls._create_collection(
            catchment=cls.catchment_both_no,
            waste_category=cls.biowaste,
            collection_system=cls.door_to_door,
            access_control_bp=False,
            access_control_pap=False,
        )
        cls._create_collection(
            catchment=cls.catchment_other,
            waste_category=cls.biowaste,
            collection_system=cls.no_collection,
        )
        cls._create_collection(
            catchment=cls.catchment_other,
            waste_category=cls.residual,
            collection_system=cls.bring_point,
            access_control_bp=False,
        )
        cls._create_collection(
            catchment=cls.catchment_other_country,
            waste_category=cls.biowaste,
            collection_system=cls.bring_point,
        )

    @classmethod
    def _create_collection(
        cls,
        *,
        catchment,
        waste_category,
        collection_system,
        access_control_bp=None,
        access_control_pap=None,
    ):
        return Collection.objects.create(
            name=f"{catchment.name}-{waste_category.name}",
            catchment=catchment,
            waste_category=waste_category,
            collection_system=collection_system,
            valid_from=date(2024, 1, 1),
            access_control_bp=access_control_bp,
            access_control_pap=access_control_pap,
            publication_status="published",
        )

    def test_stream_specific_collection_system_endpoints(self):
        bio_response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-collection-system/",
            {"country": "ES", "year": 2024},
        )
        residual_response = self.client.get(
            "/waste_collection/waste-atlas/api/residual-collection-system/",
            {"country": "ES", "year": 2024},
        )

        self.assertEqual(bio_response.status_code, status.HTTP_200_OK)
        self.assertEqual(residual_response.status_code, status.HTTP_200_OK)

        bio_by_catchment = {
            row["catchment_id"]: row["collection_system"] for row in bio_response.data
        }
        residual_by_catchment = {
            row["catchment_id"]: row["collection_system"]
            for row in residual_response.data
        }
        self.assertEqual(bio_by_catchment[self.catchment_same_bp.id], "Bring point")
        self.assertEqual(
            bio_by_catchment[self.catchment_other.id], "No separate collection"
        )
        self.assertEqual(residual_by_catchment[self.catchment_other.id], "Bring point")
        self.assertNotIn(self.catchment_other_country.id, bio_by_catchment)

    def test_combined_collection_system_endpoint(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/combined-collection-system/",
            {"country": "ES", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_catchment = {row["catchment_id"]: row for row in response.data}
        self.assertEqual(
            by_catchment[self.catchment_same_bp.id]["bio_collection_system"],
            "Bring point",
        )
        self.assertEqual(
            by_catchment[self.catchment_same_bp.id]["residual_collection_system"],
            "Bring point",
        )
        self.assertEqual(
            by_catchment[self.catchment_other.id]["bio_collection_system"],
            "No separate collection",
        )
        self.assertEqual(
            by_catchment[self.catchment_other.id]["residual_collection_system"],
            "Bring point",
        )

    def test_catalonia_system_access_control_endpoint(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/catalonia-system-access-control/",
            {"country": "ES", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_catchment = {
            row["catchment_id"]: row["access_control"] for row in response.data
        }
        self.assertEqual(
            by_catchment[self.catchment_same_bp.id],
            "Bring point + access control",
        )
        self.assertEqual(
            by_catchment[self.catchment_same_pap.id],
            "Door to door + no control",
        )
        self.assertEqual(
            by_catchment[self.catchment_other.id],
            "Other combination",
        )

    def test_access_control_endpoint_uses_concise_labels(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/access-control/",
            {"country": "ES", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_catchment = {
            row["catchment_id"]: row["access_control"] for row in response.data
        }
        self.assertEqual(by_catchment[self.catchment_same_bp.id], "Bring point: yes")
        self.assertEqual(by_catchment[self.catchment_same_pap.id], "Door-to-door: no")
        self.assertEqual(
            by_catchment[self.catchment_both_yes.id],
            "Bring point: yes | Door-to-door: yes",
        )
        self.assertEqual(
            by_catchment[self.catchment_both_no.id],
            "Bring point: no | Door-to-door: no",
        )
        self.assertEqual(
            by_catchment[self.catchment_other.id],
            "No separate biowaste collection",
        )


class CollectionPointCountViewSetTests(APITestCase):
    endpoint = "/waste_collection/waste-atlas/api/collection-point-count/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region = Region.objects.create(name="Region IT", country="IT")
        cls.catchment = CollectionCatchment.objects.create(
            name="Catchment IT",
            region=cls.region,
        )
        cls.d2d = CollectionSystem.objects.create(name="Door to door")
        cls.bring_point = CollectionSystem.objects.create(name="Bring point")
        cls.waste_category = WasteCategory.objects.create(name="Residual waste")
        cls.prop = Property.objects.create(name="number of collection points")
        cls.unit, _ = Unit.objects.get_or_create(
            name="No unit",
            defaults={"dimensionless": True},
        )
        cls.prop.allowed_units.add(cls.unit)
        cls.d2d_collection = cls._create_collection(cls.d2d)
        cls.bring_point_collection = cls._create_collection(cls.bring_point)
        CollectionPropertyValue.objects.create(
            collection=cls.d2d_collection,
            property=cls.prop,
            unit=cls.unit,
            year=2024,
            average=5,
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=cls.bring_point_collection,
            property=cls.prop,
            unit=cls.unit,
            year=2024,
            average=11,
            publication_status="published",
        )

    @classmethod
    def _create_collection(cls, collection_system):
        return Collection.objects.create(
            name=f"{collection_system.name} collection",
            catchment=cls.catchment,
            waste_category=cls.waste_category,
            collection_system=collection_system,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

    def test_returns_primary_collection_point_count_per_catchment(self):
        response = self.client.get(self.endpoint, {"country": "IT", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "catchment_id": self.catchment.id,
                    "collection_point_count": 5.0,
                    "is_door_to_door": True,
                }
            ],
        )


class ConnectionRateViewSetTests(APITestCase):
    endpoint = "/waste_collection/waste-atlas/api/connection-rate/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region = Region.objects.create(name="Connection Rate Region", country="DE")
        cls.catchment = CollectionCatchment.objects.create(
            name="Connection Rate Catchment",
            region=cls.region,
        )
        cls.d2d = CollectionSystem.objects.create(name="Door to door")
        cls.bio_category = WasteCategory.objects.create(name="Biowaste")
        cls.prop, _ = Property.objects.get_or_create(
            id=4,
            defaults={"name": "Connection rate"},
        )
        cls.unit, _ = Unit.objects.get_or_create(
            name="%",
            defaults={"dimensionless": True},
        )
        cls.prop.allowed_units.add(cls.unit)

        cls.previous_collection = Collection.objects.create(
            name="Previous connection rate collection",
            catchment=cls.catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2020, 1, 1),
            publication_status="published",
        )
        cls.current_collection = Collection.objects.create(
            name="Current connection rate collection",
            catchment=cls.catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            participation_policy="MANDATORY",
            publication_status="published",
        )
        cls.current_collection.predecessors.add(cls.previous_collection)
        CollectionPropertyValue.objects.create(
            collection=cls.previous_collection,
            property=cls.prop,
            unit=cls.unit,
            year=2021,
            average=40,
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=cls.previous_collection,
            property=cls.prop,
            unit=cls.unit,
            year=2023,
            average=86,
            publication_status="published",
        )

    def test_uses_latest_connection_rate_from_collection_version_chain(self):
        response = self.client.get(
            self.endpoint, {"country": "DE", "year": 2024, "rate_mode": "latest"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "catchment_id": self.catchment.id,
                    "connection_rate": 0.86,
                    "is_door_to_door": True,
                    "reporting_year": 2023,
                }
            ],
        )

    def test_defaults_to_exact_reporting_year_without_fallback(self):
        response = self.client.get(self.endpoint, {"country": "DE", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "catchment_id": self.catchment.id,
                    "connection_rate": None,
                    "is_door_to_door": True,
                    "reporting_year": None,
                }
            ],
        )

    def test_both_modes_use_matching_year_from_chain_not_future_observation(self):
        CollectionPropertyValue.objects.create(
            collection=self.previous_collection,
            property=self.prop,
            unit=self.unit,
            year=2024,
            average=75,
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=self.current_collection,
            property=self.prop,
            unit=self.unit,
            year=2025,
            average=95,
            publication_status="published",
        )

        for mode, rate, reporting_year in (
            ("exact", 0.75, 2024),
            ("latest", 0.75, 2024),
        ):
            with self.subTest(mode=mode):
                response = self.client.get(
                    self.endpoint, {"country": "DE", "year": 2024, "rate_mode": mode}
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    response.data,
                    [
                        {
                            "catchment_id": self.catchment.id,
                            "connection_rate": rate,
                            "is_door_to_door": True,
                            "reporting_year": reporting_year,
                        }
                    ],
                )

    def test_latest_returns_no_rate_when_all_observations_are_newer(self):
        response = self.client.get(
            self.endpoint, {"country": "DE", "year": 2020, "rate_mode": "latest"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "catchment_id": self.catchment.id,
                    "connection_rate": None,
                    "is_door_to_door": True,
                    "reporting_year": None,
                }
            ],
        )

    def test_rejects_invalid_rate_mode(self):
        response = self.client.get(
            self.endpoint, {"country": "DE", "year": 2024, "rate_mode": "unknown"}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("rate_mode", response.data)

    def test_mixed_door_to_door_and_bring_point_is_door_to_door(self):
        mixed_catchment = CollectionCatchment.objects.create(
            name="Mixed connection rate catchment",
            region=self.region,
        )
        mixed_system = CollectionSystem.objects.create(
            name="Mixed door-to-door and bring point"
        )
        mixed_collection = Collection.objects.create(
            name="Mixed connection rate collection",
            catchment=mixed_catchment,
            waste_category=self.bio_category,
            collection_system=mixed_system,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=mixed_collection,
            property=self.prop,
            unit=self.unit,
            year=2024,
            average=52,
            publication_status="published",
        )

        response = self.client.get(self.endpoint, {"country": "DE", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = next(
            row for row in response.data if row["catchment_id"] == mixed_catchment.id
        )
        self.assertEqual(row["connection_rate"], 0.52)
        self.assertTrue(row["is_door_to_door"])

    def test_participation_policy_endpoint_returns_selected_collection_value(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/participation-policy/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "catchment_id": self.catchment.id,
                    "participation_policy": "MANDATORY",
                }
            ],
        )


class WasteAtlasPrimarySelectionTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region = Region.objects.create(
            name="Primary Selection Region", country="DE"
        )
        cls.d2d = CollectionSystem.objects.create(name="Door to door")
        cls.bring_point = CollectionSystem.objects.create(name="Bring point")
        cls.no_collection = CollectionSystem.objects.create(
            name="No separate collection"
        )
        cls.bio_category = WasteCategory.objects.create(name="Biowaste")
        cls.food_category = WasteCategory.objects.create(name="Food waste")
        cls.paper_bags, _ = Material.objects.get_or_create(
            id=19,
            defaults={"name": "Primary Selection Paper Bags"},
        )
        cls.prop, _ = Property.objects.get_or_create(
            id=4,
            defaults={"name": "Connection rate"},
        )
        cls.unit, _ = Unit.objects.get_or_create(
            name="%",
            defaults={"dimensionless": True},
        )
        cls.prop.allowed_units.add(cls.unit)

        for index in range(6):
            catchment = CollectionCatchment.objects.create(
                name=f"Primary Selection Catchment {index}",
                region=cls.region,
            )
            d2d_collection = Collection.objects.create(
                name=f"Primary Selection D2D {index}",
                catchment=catchment,
                waste_category=cls.bio_category,
                collection_system=cls.d2d,
                valid_from=date(2024, 1, 1),
                publication_status="published",
            )
            d2d_collection.allowed_materials.add(cls.paper_bags)
            CollectionPropertyValue.objects.create(
                collection=d2d_collection,
                property=cls.prop,
                unit=cls.unit,
                year=2024,
                average=80,
                publication_status="published",
            )
            Collection.objects.create(
                name=f"Primary Selection Bring Point {index}",
                catchment=catchment,
                waste_category=cls.food_category,
                collection_system=cls.bring_point,
                valid_from=date(2024, 1, 1),
                publication_status="published",
            )

        cls.no_collection_catchment = CollectionCatchment.objects.create(
            name="Primary Selection No Collection",
            region=cls.region,
        )
        Collection.objects.create(
            name="Primary Selection No Collection",
            catchment=cls.no_collection_catchment,
            waste_category=cls.bio_category,
            collection_system=cls.no_collection,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

    def test_primary_selection_is_consistent_across_map_endpoints(self):
        endpoints = {
            "collection_system": "/waste_collection/waste-atlas/api/collection-system/",
            "paper_bags": "/waste_collection/waste-atlas/api/paper-bags/",
            "connection_rate": "/waste_collection/waste-atlas/api/connection-rate/",
            "participation_policy": "/waste_collection/waste-atlas/api/participation-policy/",
        }
        responses = {
            name: self.client.get(endpoint, {"country": "DE", "year": 2024})
            for name, endpoint in endpoints.items()
        }

        for response in responses.values():
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        system_by_catchment = {
            row["catchment_id"]: row["collection_system"]
            for row in responses["collection_system"].data
        }
        bag_status_by_catchment = {
            row["catchment_id"]: row["status"] for row in responses["paper_bags"].data
        }
        rate_by_catchment = {
            row["catchment_id"]: row for row in responses["connection_rate"].data
        }
        participation_policy_by_catchment = {
            row["catchment_id"]: row["participation_policy"]
            for row in responses["participation_policy"].data
        }

        d2d_catchment_ids = {
            catchment.id
            for catchment in CollectionCatchment.objects.filter(
                name__startswith="Primary Selection Catchment"
            )
        }
        for catchment_id in d2d_catchment_ids:
            self.assertEqual(system_by_catchment[catchment_id], "Door to door")
            self.assertEqual(bag_status_by_catchment[catchment_id], "allowed")
            self.assertEqual(rate_by_catchment[catchment_id]["connection_rate"], 0.8)
            self.assertTrue(rate_by_catchment[catchment_id]["is_door_to_door"])

        self.assertEqual(
            system_by_catchment[self.no_collection_catchment.id],
            "No separate collection",
        )
        self.assertEqual(
            bag_status_by_catchment[self.no_collection_catchment.id],
            "No separate collection",
        )
        self.assertFalse(
            rate_by_catchment[self.no_collection_catchment.id]["is_door_to_door"]
        )
        self.assertEqual(
            participation_policy_by_catchment[self.no_collection_catchment.id],
            "no_bio_collection",
        )

    def test_primary_selection_query_count_is_bounded(self):
        with self.assertNumQueries(3):
            response = self.client.get(
                "/waste_collection/waste-atlas/api/paper-bags/",
                {"country": "DE", "year": 2024},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 7)


class TargetWasteCategoryViewSetTests(APITestCase):
    endpoint = "/waste_collection/waste-atlas/api/target-waste-category/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region = Region.objects.create(name="South Tyrol", country="IT")
        cls.door_to_door = CollectionSystem.objects.create(name="Door to door")
        cls.no_separate_collection = CollectionSystem.objects.create(
            name="No separate collection"
        )
        cls.biowaste = WasteCategory.objects.create(name="Biowaste")
        cls.food_waste = WasteCategory.objects.create(name="Food waste")

        cls.biowaste_catchment = cls._create_collection(
            "Biowaste municipality",
            cls.biowaste,
            cls.door_to_door,
        ).catchment
        cls.food_waste_catchment = cls._create_collection(
            "Food-waste municipality",
            cls.food_waste,
            cls.door_to_door,
        ).catchment
        cls.no_collection_catchment = cls._create_collection(
            "No-collection municipality",
            cls.food_waste,
            cls.no_separate_collection,
        ).catchment

    @classmethod
    def _create_collection(cls, name, waste_category, collection_system):
        catchment = CollectionCatchment.objects.create(name=name, region=cls.region)
        return Collection.objects.create(
            name=name,
            catchment=catchment,
            waste_category=waste_category,
            collection_system=collection_system,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

    def test_returns_category_and_overrides_no_separate_collection(self):
        response = self.client.get(self.endpoint, {"country": "IT", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        categories = {
            row["catchment_id"]: row["target_waste_category"] for row in response.data
        }
        self.assertEqual(categories[self.biowaste_catchment.id], "Biowaste")
        self.assertEqual(categories[self.food_waste_catchment.id], "Food waste")
        self.assertEqual(
            categories[self.no_collection_catchment.id],
            "No separate collection",
        )

    def test_excludes_other_years(self):
        response = self.client.get(self.endpoint, {"country": "IT", "year": 2023})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])


class BiowasteFeeSystemViewSetTests(APITestCase):
    endpoint = "/waste_collection/waste-atlas/api/biowaste-fee-system/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        region = Region.objects.create(name="Fee System Region", country="DE")
        cls.catchment = CollectionCatchment.objects.create(
            name="Bring Point Catchment",
            region=region,
        )
        bring_point = CollectionSystem.objects.create(name="Bring point")
        no_separate_collection = CollectionSystem.objects.create(
            name="No separate collection"
        )
        fee_system = FeeSystem.objects.create(name="Flat fee")

        for waste_category_name in ("Biowaste", "Residual waste"):
            Collection.objects.create(
                name=f"Bring Point {waste_category_name}",
                catchment=cls.catchment,
                waste_category=WasteCategory.objects.create(name=waste_category_name),
                collection_system=bring_point,
                fee_system=fee_system,
                valid_from=date(2024, 1, 1),
                publication_status="published",
            )

        Collection.objects.create(
            name="No separate Food waste collection",
            catchment=cls.catchment,
            waste_category=WasteCategory.objects.create(name="Food waste"),
            collection_system=no_separate_collection,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

    def test_bring_point_wins_over_no_collection_in_combined_biowaste_scope(self):
        response = self.client.get(
            self.endpoint,
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "catchment_id": self.catchment.id,
                    "fee_system": "Bring point",
                }
            ],
        )

    def test_combined_map_keeps_the_bring_point_residual_fee(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/combined-fee-system/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "catchment_id": self.catchment.id,
                    "bio_fee": "Bring point",
                    "residual_fee": "Flat fee",
                }
            ],
        )


class BinConfigurationViewSetTests(APITestCase):
    """Tests for bin-configuration atlas endpoint."""

    endpoint = "/waste_collection/waste-atlas/api/bin-configuration/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region_se = Region.objects.create(name="Region SE", country="SE")
        cls.region_de = Region.objects.create(name="Region DE", country="DE")

        cls.catchment_a = CollectionCatchment.objects.create(
            name="SE Catchment A",
            region=cls.region_se,
        )
        cls.catchment_b = CollectionCatchment.objects.create(
            name="SE Catchment B",
            region=cls.region_se,
        )
        cls.catchment_c = CollectionCatchment.objects.create(
            name="SE Catchment C",
            region=cls.region_se,
        )
        cls.catchment_other_country = CollectionCatchment.objects.create(
            name="DE Catchment",
            region=cls.region_de,
        )

        cls.d2d = CollectionSystem.objects.create(name="Door to door")
        cls.bring_point = CollectionSystem.objects.create(name="Bring point")
        cls.no_collection = CollectionSystem.objects.create(
            name="No separate collection"
        )

        cls.separate_bins = BinConfiguration.objects.create(name="Separate bins")
        cls.optical_sorting = BinConfiguration.objects.create(
            name="Optical bag sorting"
        )

        cls.food_category = WasteCategory.objects.create(name="Food waste")

        cls._create_collection(
            catchment=cls.catchment_a,
            collection_system=cls.d2d,
            bin_configuration=cls.separate_bins,
            year=2023,
        )
        # Lower-priority system must not override the door-to-door sorting method.
        cls._create_collection(
            catchment=cls.catchment_a,
            collection_system=cls.bring_point,
            bin_configuration=cls.optical_sorting,
            year=2023,
        )
        cls._create_collection(
            catchment=cls.catchment_b,
            collection_system=cls.no_collection,
            bin_configuration=None,
            year=2023,
        )
        cls._create_collection(
            catchment=cls.catchment_c,
            collection_system=cls.d2d,
            bin_configuration=None,
            year=2023,
        )
        cls._create_collection(
            catchment=cls.catchment_other_country,
            collection_system=cls.d2d,
            bin_configuration=cls.optical_sorting,
            year=2023,
        )
        cls._create_collection(
            catchment=cls.catchment_a,
            collection_system=cls.d2d,
            bin_configuration=cls.optical_sorting,
            year=2024,
        )

    @classmethod
    def _create_collection(
        cls,
        *,
        catchment,
        collection_system,
        bin_configuration,
        year,
    ):
        """Create a collection row for bin-configuration endpoint tests."""
        return Collection.objects.create(
            name=f"{catchment.name}-{collection_system.name}-{year}",
            catchment=catchment,
            waste_category=cls.food_category,
            collection_system=collection_system,
            bin_configuration=bin_configuration,
            valid_from=date(year, 1, 1),
            publication_status="published",
        )

    def test_returns_bin_configuration_with_expected_fallbacks(self):
        """Endpoint returns primary sorting method, no-collection and no-data fallbacks."""
        response = self.client.get(self.endpoint, {"country": "SE", "year": 2023})

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        by_catchment = {
            row["catchment_id"]: row["bin_configuration"] for row in response.data
        }
        self.assertEqual(by_catchment[self.catchment_a.id], "Separate bins")
        self.assertEqual(by_catchment[self.catchment_b.id], "No separate collection")
        self.assertEqual(by_catchment[self.catchment_c.id], "no_data")
        self.assertNotIn(self.catchment_other_country.id, by_catchment)


class NutsPrefixAtlasFilteringTests(APITestCase):
    """Regression tests for nuts_prefix filtering across Waste Atlas endpoints."""

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        NutsVintage.objects.filter(is_current=True).exclude(year=2021).update(
            is_current=False
        )
        cls.vintage, _ = NutsVintage.objects.get_or_create(
            year=2021, defaults={"is_current": True}
        )
        if not cls.vintage.is_current:
            cls.vintage.is_current = True
            cls.vintage.save(update_fields=["is_current"])
        cls.be1_region = NutsRegion.objects.create(
            name="Brussels",
            country="BE",
            cntr_code="BE",
            nuts_id="BE1",
            levl_code=1,
            version=cls.vintage,
            borders=GeoPolygon.objects.create(
                geom="MULTIPOLYGON(((0 0, 0 1, 1 1, 1 0, 0 0)))"
            ),
        )
        cls.be2_region = NutsRegion.objects.create(
            name="Flanders",
            country="BE",
            cntr_code="BE",
            nuts_id="BE2",
            levl_code=1,
            version=cls.vintage,
            borders=GeoPolygon.objects.create(
                geom="MULTIPOLYGON(((2 0, 2 1, 3 1, 3 0, 2 0)))"
            ),
        )
        cls.be3_region = NutsRegion.objects.create(
            name="Wallonia",
            country="BE",
            cntr_code="BE",
            nuts_id="BE3",
            levl_code=1,
            version=cls.vintage,
            borders=GeoPolygon.objects.create(
                geom="MULTIPOLYGON(((4 0, 4 1, 5 1, 5 0, 4 0)))"
            ),
        )

        cls.catchment_be1 = CollectionCatchment.objects.create(
            name="Brussels Catchment",
            region=cls.be1_region,
        )
        cls.catchment_be2 = CollectionCatchment.objects.create(
            name="Flanders Catchment",
            region=cls.be2_region,
        )
        cls.catchment_be3 = CollectionCatchment.objects.create(
            name="Wallonia Catchment",
            region=cls.be3_region,
        )

        cls.d2d = CollectionSystem.objects.create(name="Door to door")
        cls.biowaste_category = WasteCategory.objects.create(name="Biowaste")
        cls.residual_category = WasteCategory.objects.create(name="Residual waste")
        cls.residual_frequency = CollectionFrequency.objects.create(
            name="NUTS residual frequency",
            type="Fixed",
        )

        for catchment in (cls.catchment_be1, cls.catchment_be2, cls.catchment_be3):
            Collection.objects.create(
                name=f"{catchment.name} 2022",
                catchment=catchment,
                waste_category=cls.biowaste_category,
                collection_system=cls.d2d,
                valid_from=date(2022, 1, 1),
                publication_status="published",
            )

        Collection.objects.create(
            name="Wallonia residual 2022",
            catchment=cls.catchment_be3,
            waste_category=cls.residual_category,
            collection_system=cls.d2d,
            frequency=cls.residual_frequency,
            valid_from=date(2022, 1, 1),
            publication_status="published",
        )

    def test_collection_system_endpoint_respects_nuts_prefix(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/collection-system/",
            {
                "country": "BE",
                "year": 2022,
                "nuts_prefix": "BE1,BE2",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        catchment_ids = {row["catchment_id"] for row in response.data}

        self.assertEqual(catchment_ids, {self.catchment_be1.id, self.catchment_be2.id})

    def test_catchment_geojson_endpoint_respects_nuts_prefix(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/catchment/geojson/",
            {
                "country": "BE",
                "year": 2022,
                "nuts_prefix": "BE1,BE2",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        feature_ids = {
            feature["properties"]["catchment_id"]
            for feature in response.data["features"]
        }

        self.assertEqual(feature_ids, {self.catchment_be1.id, self.catchment_be2.id})

    def test_combined_frequency_endpoint_respects_nuts_prefix_for_residual_branch(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/combined-frequency-type/",
            {
                "country": "BE",
                "year": 2022,
                "nuts_prefix": "BE1,BE2",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        catchment_ids = {row["catchment_id"] for row in response.data}

        self.assertEqual(catchment_ids, {self.catchment_be1.id, self.catchment_be2.id})


@override_settings(
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_NAME="specific waste collected [green-atlas-test]",
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_NAME="total waste collected [green-atlas-test]",
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_NAME="kg/(cap.*a) [green-atlas-test]",
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_NAME="Mg/a [green-atlas-test]",
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_NAME="Population [green-atlas-test]",
)
class GreenWasteCollectionAmountViewSetTests(APITestCase):
    """Tests for Green Waste collection amount atlas endpoint."""

    endpoint = "/waste_collection/waste-atlas/api/green-waste-collection-amount/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.specific_property = Property.objects.create(
            name="specific waste collected [green-atlas-test]"
        )
        cls.total_property = Property.objects.create(
            name="total waste collected [green-atlas-test]"
        )
        cls.specific_unit = Unit.objects.create(name="kg/(cap.*a) [green-atlas-test]")
        cls.total_unit = Unit.objects.create(name="Mg/a [green-atlas-test]")
        cls.population_attribute = RegionProperty.objects.create(
            name="Population [green-atlas-test]",
        )

        cls.region = Region.objects.create(name="Region DE Amount", country="DE")
        cls.green_category, _ = WasteCategory.objects.get_or_create(name="Green waste")
        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")

        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.bring_point, _ = CollectionSystem.objects.get_or_create(name="Bring point")
        cls.no_collection, _ = CollectionSystem.objects.get_or_create(
            name="No separate collection"
        )

        cls.catchment_agg = CollectionCatchment.objects.create(
            name="GW Amount Aggregated",
            region=cls.region,
        )
        cls.catchment_specific = CollectionCatchment.objects.create(
            name="GW Amount Specific",
            region=cls.region,
        )
        cls.catchment_total = CollectionCatchment.objects.create(
            name="GW Amount Total",
            region=cls.region,
        )
        cls.catchment_agg_total = CollectionCatchment.objects.create(
            name="GW Amount Aggregated Total",
            region=cls.region,
        )
        cls.catchment_no_collection = CollectionCatchment.objects.create(
            name="GW Amount No Collection",
            region=cls.region,
        )
        cls.catchment_ignored = CollectionCatchment.objects.create(
            name="GW Amount Ignored",
            region=cls.region,
        )

        cls.agg_collection_a = cls._create_collection(
            catchment=cls.catchment_agg,
            waste_category=cls.green_category,
            collection_system=cls.d2d,
            year=2024,
        )
        cls.agg_collection_b = cls._create_collection(
            catchment=cls.catchment_agg,
            waste_category=cls.green_category,
            collection_system=cls.bring_point,
            year=2024,
        )

        cls.specific_collection = cls._create_collection(
            catchment=cls.catchment_specific,
            waste_category=cls.green_category,
            collection_system=cls.d2d,
            year=2024,
        )
        cls.total_collection = cls._create_collection(
            catchment=cls.catchment_total,
            waste_category=cls.green_category,
            collection_system=cls.d2d,
            year=2024,
        )
        cls.agg_total_collection = cls._create_collection(
            catchment=cls.catchment_agg_total,
            waste_category=cls.green_category,
            collection_system=cls.d2d,
            year=2024,
        )
        cls.no_collection_collection = cls._create_collection(
            catchment=cls.catchment_no_collection,
            waste_category=cls.green_category,
            collection_system=cls.no_collection,
            year=2024,
        )
        cls._create_collection(
            catchment=cls.catchment_ignored,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            year=2024,
        )

        cls._create_cpv(
            collection=cls.agg_collection_a,
            property_obj=cls.specific_property,
            unit_obj=cls.specific_unit,
            year=2024,
            average=80.0,
        )
        cls._create_agg_value(
            collections=[cls.agg_collection_a, cls.agg_collection_b],
            property_obj=cls.specific_property,
            unit_obj=cls.specific_unit,
            year=2024,
            average=120.0,
        )

        cls._create_cpv(
            collection=cls.specific_collection,
            property_obj=cls.specific_property,
            unit_obj=cls.specific_unit,
            year=2024,
            average=90.0,
        )

        cls._create_cpv(
            collection=cls.total_collection,
            property_obj=cls.total_property,
            unit_obj=cls.total_unit,
            year=2024,
            average=50.0,
        )

        cls._create_agg_value(
            collections=[cls.agg_total_collection],
            property_obj=cls.total_property,
            unit_obj=cls.total_unit,
            year=2024,
            average=30.0,
        )

        cls.pop_dataset = PopulationDataset.objects.create(
            slug="gw-avg-population",
            name="GW average annual population",
            provider="Eurostat",
            source_code="nama_10r_3popgdp",
            geographic_scope="nuts",
            temporal_basis="calendar_year_average",
            classification_version="NUTS2021",
            is_canonical=True,
        )
        cls.pop_observation = PopulationObservation.objects.create(
            dataset=cls.pop_dataset,
            region=cls.region,
            year=2024,
            value=1000,
        )

    def setUp(self):
        """Clear derived-value config cache before each test."""
        clear_derived_value_config_cache()

    def tearDown(self):
        """Clear derived-value config cache after each test."""
        clear_derived_value_config_cache()

    @classmethod
    def _create_collection(cls, *, catchment, waste_category, collection_system, year):
        """Create a collection row for green-waste amount endpoint test data."""
        return Collection.objects.create(
            name=f"{catchment.name}-{collection_system.name}-{year}",
            catchment=catchment,
            waste_category=waste_category,
            collection_system=collection_system,
            valid_from=date(year, 1, 1),
            publication_status="published",
        )

    @classmethod
    def _create_cpv(cls, *, collection, property_obj, unit_obj, year, average):
        """Create one collection property value for a collection and year."""
        return CollectionPropertyValue.objects.create(
            name=f"CPV {collection.id} {property_obj.id} {year}",
            collection=collection,
            property=property_obj,
            unit=unit_obj,
            year=year,
            average=average,
            is_derived=False,
            publication_status="published",
        )

    @classmethod
    def _create_agg_value(cls, *, collections, property_obj, unit_obj, year, average):
        """Create one aggregated collection property value linked to collections."""
        agg = AggregatedCollectionPropertyValue.objects.create(
            name=f"ACPV {property_obj.id} {year} {average}",
            property=property_obj,
            unit=unit_obj,
            year=year,
            average=average,
            publication_status="published",
        )
        agg.collections.set(collections)
        return agg

    def test_zero_amounts_are_preserved_across_all_fallbacks(self):
        CollectionPropertyValue.objects.filter(
            collection__in=[self.specific_collection, self.total_collection]
        ).update(average=0)
        AggregatedCollectionPropertyValue.objects.filter(
            collections__in=[self.agg_collection_a, self.agg_total_collection]
        ).update(average=0)

        response = self.client.get(self.endpoint, {"country": "DE", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_by_catchment = {row["catchment_id"]: row for row in response.data}
        for catchment in (
            self.catchment_agg,
            self.catchment_specific,
            self.catchment_total,
            self.catchment_agg_total,
        ):
            with self.subTest(catchment=catchment.id):
                self.assertEqual(data_by_catchment[catchment.id]["amount"], 0)

    def test_returns_green_waste_amount_with_aggregation_and_fallbacks(self):
        """It prefers aggregated specific values and falls back to specific/total."""
        response = self.client.get(self.endpoint, {"country": "DE", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data_by_catchment = {row["catchment_id"]: row for row in response.data}

        self.assertEqual(data_by_catchment[self.catchment_agg.id]["amount"], 120.0)
        self.assertEqual(data_by_catchment[self.catchment_specific.id]["amount"], 90.0)
        self.assertEqual(data_by_catchment[self.catchment_total.id]["amount"], 50.0)
        self.assertEqual(data_by_catchment[self.catchment_agg_total.id]["amount"], 30.0)

        self.assertTrue(
            data_by_catchment[self.catchment_no_collection.id]["no_collection"]
        )
        self.assertIsNone(data_by_catchment[self.catchment_no_collection.id]["amount"])

        self.assertTrue(data_by_catchment[self.catchment_ignored.id]["no_collection"])
        self.assertIsNone(data_by_catchment[self.catchment_ignored.id]["amount"])

    def test_fallback_unavailable_without_average_population(self):
        """Deleting the annual observation removes total/population fallback."""
        self.pop_observation.delete()

        response = self.client.get(self.endpoint, {"country": "DE", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_by_catchment = {row["catchment_id"]: row for row in response.data}
        self.assertIsNone(data_by_catchment[self.catchment_total.id]["amount"])
        self.assertIsNone(data_by_catchment[self.catchment_agg_total.id]["amount"])
        # directly reported specific amounts are unaffected
        self.assertEqual(data_by_catchment[self.catchment_agg.id]["amount"], 120.0)
        self.assertEqual(data_by_catchment[self.catchment_specific.id]["amount"], 90.0)

    def test_point_in_time_population_is_not_used_for_fallback(self):
        """A stock observation does not substitute for the annual average."""
        self.pop_observation.delete()
        stock = PopulationDataset.objects.create(
            slug="gw-stock-population",
            name="GW stock population",
            provider="Eurostat",
            source_code="demo_r_pjanaggr3",
            geographic_scope="nuts",
            temporal_basis="point_in_time",
            classification_version="NUTS2021",
            is_canonical=True,
        )
        PopulationObservation.objects.create(
            dataset=stock, region=self.region, year=2024, value=1000
        )

        response = self.client.get(self.endpoint, {"country": "DE", "year": 2024})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data_by_catchment = {row["catchment_id"]: row for row in response.data}
        self.assertIsNone(data_by_catchment[self.catchment_total.id]["amount"])
        self.assertIsNone(data_by_catchment[self.catchment_agg_total.id]["amount"])
        self.assertEqual(data_by_catchment[self.catchment_specific.id]["amount"], 90.0)


class BinSizeViewSetTests(APITestCase):
    """Regression tests for Karte 23-26 min bin size and required bin capacity endpoints."""

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.residual_category, _ = WasteCategory.objects.get_or_create(
            name="Residual waste"
        )
        cls.green_category, _ = WasteCategory.objects.get_or_create(name="Green waste")

        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.bring_point, _ = CollectionSystem.objects.get_or_create(name="Bring point")

        cls.region = Region.objects.create(name="Region BinSize DE", country="DE")

        cls.catchment_bio = CollectionCatchment.objects.create(
            name="BinSize Bio", region=cls.region
        )
        cls.catchment_residual = CollectionCatchment.objects.create(
            name="BinSize Residual", region=cls.region
        )
        cls.catchment_no_bin = CollectionCatchment.objects.create(
            name="BinSize NoBin", region=cls.region
        )
        cls.catchment_ignored = CollectionCatchment.objects.create(
            name="BinSize Ignored", region=cls.region
        )

        cls.bio_col = Collection.objects.create(
            name="BinSize bio col",
            catchment=cls.catchment_bio,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            min_bin_size=80,
            required_bin_capacity=10,
            required_bin_capacity_reference="person",
            publication_status="published",
        )
        cls.residual_col = Collection.objects.create(
            name="BinSize residual col",
            catchment=cls.catchment_residual,
            waste_category=cls.residual_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            min_bin_size=120,
            required_bin_capacity=40,
            required_bin_capacity_reference="household",
            publication_status="published",
        )
        Collection.objects.create(
            name="BinSize no bin col",
            catchment=cls.catchment_no_bin,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        Collection.objects.create(
            name="BinSize bring point col",
            catchment=cls.catchment_ignored,
            waste_category=cls.bio_category,
            collection_system=cls.bring_point,
            valid_from=date(2024, 1, 1),
            min_bin_size=60,
            publication_status="published",
        )

    def test_biowaste_min_bin_size_returns_d2d_collections(self):
        """Karte 23 returns min_bin_size for D2D biowaste catchments."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-min-bin-size/",
            {"country": "DE", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertEqual(by_catchment[self.catchment_bio.id]["min_bin_size"], 80.0)
        self.assertTrue(by_catchment[self.catchment_bio.id]["is_door_to_door"])
        self.assertIn(self.catchment_no_bin.id, by_catchment)
        self.assertIsNone(by_catchment[self.catchment_no_bin.id]["min_bin_size"])
        self.assertTrue(by_catchment[self.catchment_no_bin.id]["is_door_to_door"])
        self.assertNotIn(self.catchment_residual.id, by_catchment)

    def test_biowaste_min_bin_size_marks_non_d2d(self):
        """Karte 23 marks bring-point and other non-D2D collections."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-min-bin-size/",
            {"country": "DE", "year": 2024},
        )
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertIsNone(by_catchment[self.catchment_ignored.id]["min_bin_size"])
        self.assertFalse(by_catchment[self.catchment_ignored.id]["is_door_to_door"])

    def test_residual_min_bin_size_returns_d2d_collections(self):
        """Karte 24 returns min_bin_size for D2D residual catchments."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/residual-min-bin-size/",
            {"country": "DE", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertEqual(
            by_catchment[self.catchment_residual.id]["min_bin_size"], 120.0
        )
        self.assertNotIn(self.catchment_bio.id, by_catchment)

    def test_biowaste_required_bin_capacity_returns_value_and_reference(self):
        """Karte 25 returns required_bin_capacity and reference for biowaste D2D."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-required-bin-capacity/",
            {"country": "DE", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_bio.id]
        self.assertEqual(row["required_bin_capacity"], 10.0)
        self.assertEqual(row["required_bin_capacity_reference"], "person")
        self.assertTrue(row["is_door_to_door"])
        self.assertNotIn(self.catchment_residual.id, by_catchment)

    def test_biowaste_required_bin_capacity_null_when_not_set(self):
        """Karte 25 returns null capacity for catchments without the field set."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-required-bin-capacity/",
            {"country": "DE", "year": 2024},
        )
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_no_bin.id]
        self.assertIsNone(row["required_bin_capacity"])
        self.assertIsNone(row["required_bin_capacity_reference"])
        self.assertTrue(row["is_door_to_door"])

    def test_biowaste_required_bin_capacity_marks_non_d2d(self):
        """Karte 25 marks non-D2D biowaste catchments separately from no data."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-required-bin-capacity/",
            {"country": "DE", "year": 2024},
        )
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_ignored.id]
        self.assertIsNone(row["required_bin_capacity"])
        self.assertIsNone(row["required_bin_capacity_reference"])
        self.assertFalse(row["is_door_to_door"])

    def test_residual_required_bin_capacity_returns_value_and_reference(self):
        """Karte 26 returns required_bin_capacity and reference for residual D2D."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/residual-required-bin-capacity/",
            {"country": "DE", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_residual.id]
        self.assertEqual(row["required_bin_capacity"], 40.0)
        self.assertEqual(row["required_bin_capacity_reference"], "household")
        self.assertNotIn(self.catchment_bio.id, by_catchment)


class AtlasRatioViewSetTests(APITestCase):
    """Tests for atlas endpoints comparing bio and residual collection settings."""

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.food_category, _ = WasteCategory.objects.get_or_create(name="Food waste")
        cls.residual_category, _ = WasteCategory.objects.get_or_create(
            name="Residual waste"
        )
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.region = Region.objects.create(name="Ratio Region DE", country="DE")
        cls.catchment_both = CollectionCatchment.objects.create(
            name="Ratio Both", region=cls.region
        )
        cls.catchment_residual_only = CollectionCatchment.objects.create(
            name="Ratio Residual Only", region=cls.region
        )
        cls.bio_frequency = cls._create_frequency(name="Ratio Bio Frequency", count=52)
        cls.residual_frequency = cls._create_frequency(
            name="Ratio Residual Frequency", count=26
        )
        Collection.objects.create(
            name="Ratio bio collection",
            catchment=cls.catchment_both,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            frequency=cls.bio_frequency,
            valid_from=date(2024, 1, 1),
            min_bin_size=60,
            publication_status="published",
        )
        Collection.objects.create(
            name="Ratio residual collection",
            catchment=cls.catchment_both,
            waste_category=cls.residual_category,
            collection_system=cls.d2d,
            frequency=cls.residual_frequency,
            valid_from=date(2024, 1, 1),
            min_bin_size=120,
            publication_status="published",
        )
        Collection.objects.create(
            name="Ratio residual only collection",
            catchment=cls.catchment_residual_only,
            waste_category=cls.residual_category,
            collection_system=cls.d2d,
            frequency=cls.residual_frequency,
            valid_from=date(2024, 1, 1),
            min_bin_size=80,
            publication_status="published",
        )

    @classmethod
    def _create_frequency(cls, *, name, count):
        frequency = CollectionFrequency.objects.create(name=name, type="Fixed")
        distribution, _ = TemporalDistribution.objects.get_or_create(
            name="Months of the year"
        )
        january, _ = Timestep.objects.get_or_create(
            name=f"{name} January",
            distribution=distribution,
            defaults={"order": 10},
        )
        december, _ = Timestep.objects.get_or_create(
            name=f"{name} December",
            distribution=distribution,
            defaults={"order": 120},
        )
        season = CollectionSeason.objects.create(
            distribution=distribution,
            first_timestep=january,
            last_timestep=december,
        )
        CollectionCountOptions.objects.create(
            frequency=frequency,
            season=season,
            standard=count,
        )
        return frequency

    def test_collection_count_ratio_endpoint(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/collection-count-ratio/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertEqual(by_catchment[self.catchment_both.id]["bio_count"], 52)
        self.assertEqual(by_catchment[self.catchment_both.id]["residual_count"], 26)
        self.assertEqual(by_catchment[self.catchment_both.id]["ratio"], 2.0)
        self.assertTrue(by_catchment[self.catchment_both.id]["bio_is_door_to_door"])
        self.assertTrue(
            by_catchment[self.catchment_both.id]["residual_is_door_to_door"]
        )
        self.assertIsNone(by_catchment[self.catchment_residual_only.id]["bio_count"])
        self.assertIsNone(by_catchment[self.catchment_residual_only.id]["ratio"])

    def test_min_bin_size_ratio_endpoint(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/min-bin-size-ratio/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertEqual(by_catchment[self.catchment_both.id]["bio_min_bin_size"], 60.0)
        self.assertEqual(
            by_catchment[self.catchment_both.id]["residual_min_bin_size"], 120.0
        )
        self.assertEqual(by_catchment[self.catchment_both.id]["ratio"], 0.5)
        self.assertTrue(by_catchment[self.catchment_both.id]["bio_is_door_to_door"])
        self.assertTrue(
            by_catchment[self.catchment_both.id]["residual_is_door_to_door"]
        )
        self.assertIsNone(
            by_catchment[self.catchment_residual_only.id]["bio_min_bin_size"]
        )
        self.assertIsNone(by_catchment[self.catchment_residual_only.id]["ratio"])


@override_settings(
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_NAME="specific waste collected [organic-atlas-test]",
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_NAME="total waste collected [organic-atlas-test]",
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_NAME="kg/(cap.*a) [organic-atlas-test]",
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_NAME="Mg/a [organic-atlas-test]",
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_NAME="Population [organic-atlas-test]",
)
class OrganicAmountViewSetTests(APITestCase):
    """Regression tests for Karte 27 (organic amount) and Karte 28 (organic ratio)."""

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        clear_derived_value_config_cache()

        cls.specific_property = Property.objects.create(
            name="specific waste collected [organic-atlas-test]"
        )
        cls.total_property = Property.objects.create(
            name="total waste collected [organic-atlas-test]"
        )
        cls.specific_unit = Unit.objects.create(name="kg/(cap.*a) [organic-atlas-test]")
        cls.total_unit = Unit.objects.create(name="Mg/a [organic-atlas-test]")
        cls.population_attribute = RegionProperty.objects.create(
            name="Population [organic-atlas-test]",
        )

        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.green_category, _ = WasteCategory.objects.get_or_create(name="Green waste")
        cls.residual_category, _ = WasteCategory.objects.get_or_create(
            name="Residual waste"
        )

        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.no_collection, _ = CollectionSystem.objects.get_or_create(
            name="No separate collection"
        )

        cls.region = Region.objects.create(name="Region Organic DE", country="DE")

        cls.catchment_both = CollectionCatchment.objects.create(
            name="Organic Both", region=cls.region
        )
        cls.catchment_bio_only = CollectionCatchment.objects.create(
            name="Organic Bio Only", region=cls.region
        )
        cls.catchment_green_only = CollectionCatchment.objects.create(
            name="Organic Green Only", region=cls.region
        )
        cls.catchment_residual_only = CollectionCatchment.objects.create(
            name="Organic Residual Only", region=cls.region
        )
        cls.catchment_no_collection = CollectionCatchment.objects.create(
            name="Organic No Separate Collection", region=cls.region
        )

        bio_col_both = Collection.objects.create(
            name="Organic bio both",
            catchment=cls.catchment_both,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=bio_col_both,
            property=cls.specific_property,
            unit=cls.specific_unit,
            year=2024,
            average=100.0,
            publication_status="published",
        )

        green_col_both = Collection.objects.create(
            name="Organic green both",
            catchment=cls.catchment_both,
            waste_category=cls.green_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        acpv = AggregatedCollectionPropertyValue.objects.create(
            name="Organic green ACPV both",
            property=cls.specific_property,
            unit=cls.specific_unit,
            year=2024,
            average=80.0,
            publication_status="published",
        )
        acpv.collections.set([green_col_both])

        residual_col_both = Collection.objects.create(
            name="Organic residual both",
            catchment=cls.catchment_both,
            waste_category=cls.residual_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=residual_col_both,
            property=cls.specific_property,
            unit=cls.specific_unit,
            year=2024,
            average=200.0,
            publication_status="published",
        )

        bio_col_bio_only = Collection.objects.create(
            name="Organic bio only col",
            catchment=cls.catchment_bio_only,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=bio_col_bio_only,
            property=cls.specific_property,
            unit=cls.specific_unit,
            year=2024,
            average=60.0,
            publication_status="published",
        )

        green_col_green_only = Collection.objects.create(
            name="Organic green only col",
            catchment=cls.catchment_green_only,
            waste_category=cls.green_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=green_col_green_only,
            property=cls.specific_property,
            unit=cls.specific_unit,
            year=2024,
            average=50.0,
            publication_status="published",
        )

        residual_col_only = Collection.objects.create(
            name="Organic residual only col",
            catchment=cls.catchment_residual_only,
            waste_category=cls.residual_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=residual_col_only,
            property=cls.specific_property,
            unit=cls.specific_unit,
            year=2024,
            average=150.0,
            publication_status="published",
        )

        for waste_category in (cls.bio_category, cls.green_category):
            Collection.objects.create(
                name=f"Organic no collection {waste_category.name}",
                catchment=cls.catchment_no_collection,
                waste_category=waste_category,
                collection_system=cls.no_collection,
                valid_from=date(2024, 1, 1),
                publication_status="published",
            )

    def setUp(self):
        clear_derived_value_config_cache()

    def test_organic_amount_sums_bio_and_green(self):
        """Karte 27 returns the sum of bio + green waste amounts per catchment."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-collection-amount/",
            {"country": "DE", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertAlmostEqual(by_catchment[self.catchment_both.id]["amount"], 180.0)

    def test_organic_amount_excludes_private_measurements(self):
        CollectionPropertyValue.objects.filter(
            collection__catchment=self.catchment_bio_only,
            property=self.specific_property,
        ).update(publication_status="private")
        AggregatedCollectionPropertyValue.objects.filter(
            name="Organic green ACPV both"
        ).update(publication_status="private")

        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-collection-amount/",
            {"country": "DE", "year": 2024, "scope": "published"},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertIsNone(by_catchment[self.catchment_bio_only.id]["amount"])
        self.assertEqual(by_catchment[self.catchment_both.id]["amount"], 100.0)

    def test_organic_amount_bio_only_catchment(self):
        """Karte 27 includes catchments with only bio waste."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-collection-amount/",
            {"country": "DE", "year": 2024},
        )
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertAlmostEqual(by_catchment[self.catchment_bio_only.id]["amount"], 60.0)

    def test_organic_amount_green_only_catchment(self):
        """Karte 27 includes catchments with only green waste."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-collection-amount/",
            {"country": "DE", "year": 2024},
        )
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertAlmostEqual(
            by_catchment[self.catchment_green_only.id]["amount"], 50.0
        )

    def test_organic_amount_marks_residual_only_as_no_collection(self):
        """Karte 27 marks catchments without organic streams as no collection."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-collection-amount/",
            {"country": "DE", "year": 2024},
        )
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_residual_only.id]
        self.assertIsNone(row["amount"])
        self.assertTrue(row["no_collection"])

    def test_organic_amount_marks_no_separate_collection(self):
        """Karte 27 distinguishes no organic collection from missing data."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-collection-amount/",
            {"country": "DE", "year": 2024},
        )

        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_no_collection.id]
        self.assertIsNone(row["amount"])
        self.assertTrue(row["no_collection"])

    def test_organic_ratio_marks_no_separate_collection(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-waste-ratio/",
            {"country": "DE", "year": 2024},
        )

        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_no_collection.id]
        self.assertIsNone(row["ratio"])
        self.assertTrue(row["no_collection"])

    def test_organic_ratio_computed_correctly(self):
        """Karte 28 computes organic / (organic + residual) for catchments with both."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-waste-ratio/",
            {"country": "DE", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_both.id]
        self.assertAlmostEqual(row["organic_amount"], 180.0)
        self.assertAlmostEqual(row["residual_amount"], 200.0)
        self.assertAlmostEqual(row["ratio"], 180.0 / 380.0, places=4)

    def test_organic_ratio_null_when_only_organic(self):
        """Karte 28 returns null ratio for catchments without residual data."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-waste-ratio/",
            {"country": "DE", "year": 2024},
        )
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertIsNone(by_catchment[self.catchment_bio_only.id]["ratio"])

    def test_organic_ratio_includes_residual_only_catchment(self):
        """Karte 28 includes residual-only catchments (null ratio)."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/organic-waste-ratio/",
            {"country": "DE", "year": 2024},
        )
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertIn(self.catchment_residual_only.id, by_catchment)
        self.assertIsNone(by_catchment[self.catchment_residual_only.id]["ratio"])


@override_settings(
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_ID=None,
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_ID=None,
    WASTE_COLLECTION_SPECIFIC_WASTE_PROPERTY_NAME="specific waste collected [ratio-type-test]",
    WASTE_COLLECTION_TOTAL_WASTE_PROPERTY_NAME="total waste collected [ratio-type-test]",
    WASTE_COLLECTION_SPECIFIC_WASTE_UNIT_NAME="kg/(cap.*a) [ratio-type-test]",
    WASTE_COLLECTION_TOTAL_WASTE_UNIT_NAME="Mg/a [ratio-type-test]",
    WASTE_COLLECTION_POPULATION_ATTRIBUTE_NAME="Population [ratio-type-test]",
)
class WasteRatioMixedNumericTypesTests(APITestCase):
    """Regression tests for ratios combining direct and fallback amounts."""

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.specific_property = Property.objects.create(
            name="specific waste collected [ratio-type-test]"
        )
        cls.total_property = Property.objects.create(
            name="total waste collected [ratio-type-test]"
        )
        cls.specific_unit = Unit.objects.create(name="kg/(cap.*a) [ratio-type-test]")
        cls.total_unit = Unit.objects.create(name="Mg/a [ratio-type-test]")
        cls.population_attribute = RegionProperty.objects.create(
            name="Population [ratio-type-test]",
        )

        bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        residual_category, _ = WasteCategory.objects.get_or_create(
            name="Residual waste"
        )
        collection_system, _ = CollectionSystem.objects.get_or_create(
            name="Door to door"
        )
        region = Region.objects.create(name="Ratio Type Region", country="DE")
        cls.catchment = CollectionCatchment.objects.create(
            name="Ratio Type Catchment",
            region=region,
        )
        bio_collection = Collection.objects.create(
            name="Ratio Type Biowaste",
            catchment=cls.catchment,
            waste_category=bio_category,
            collection_system=collection_system,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        residual_collection = Collection.objects.create(
            name="Ratio Type Residual",
            catchment=cls.catchment,
            waste_category=residual_category,
            collection_system=collection_system,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

        cls.pop_dataset = PopulationDataset.objects.create(
            slug="ratio-avg-population",
            name="Ratio average annual population",
            provider="Eurostat",
            source_code="nama_10r_3popgdp",
            geographic_scope="nuts",
            temporal_basis="calendar_year_average",
            classification_version="NUTS2021",
            is_canonical=True,
        )
        cls.pop_observation = PopulationObservation.objects.create(
            dataset=cls.pop_dataset,
            region=region,
            year=2024,
            value=1000,
        )
        CollectionPropertyValue.objects.bulk_create(
            [
                CollectionPropertyValue(
                    name="Ratio Type Biowaste Total",
                    collection=bio_collection,
                    property=cls.total_property,
                    unit=cls.total_unit,
                    year=2024,
                    average=100.0,
                    publication_status="published",
                ),
                CollectionPropertyValue(
                    name="Ratio Type Residual Specific",
                    collection=residual_collection,
                    property=cls.specific_property,
                    unit=cls.specific_unit,
                    year=2024,
                    average=50.0,
                    publication_status="published",
                ),
            ]
        )

    def setUp(self):
        clear_derived_value_config_cache()

    def tearDown(self):
        clear_derived_value_config_cache()

    def test_waste_ratio_combines_fallback_and_direct_amounts(self):
        response = self.client.get(
            "/waste_collection/waste-atlas/api/waste-ratio/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = next(
            item for item in response.data if item["catchment_id"] == self.catchment.id
        )
        self.assertEqual(row["bio_amount"], 100.0)
        self.assertEqual(row["residual_amount"], 50.0)
        self.assertAlmostEqual(row["ratio"], 2 / 3)
        self.assertIs(row["no_collection"], False)

    def test_waste_ratio_unavailable_without_average_population(self):
        """No annual average observation -> fallback amount and ratio vanish."""
        self.pop_observation.delete()

        response = self.client.get(
            "/waste_collection/waste-atlas/api/waste-ratio/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = next(
            item for item in response.data if item["catchment_id"] == self.catchment.id
        )
        self.assertIsNone(row["bio_amount"])
        self.assertEqual(row["residual_amount"], 50.0)
        self.assertIsNone(row["ratio"])
        self.assertIs(row["no_collection"], False)

    def test_waste_ratio_reports_explicit_no_collection_without_amounts(self):
        """'No separate collection' is explicit, not inferred from tonnage."""
        no_collection_system, _ = CollectionSystem.objects.get_or_create(
            name="No separate collection"
        )
        food_category, _ = WasteCategory.objects.get_or_create(name="Food waste")
        no_coll_catchment = CollectionCatchment.objects.create(
            name="Ratio No Collection Catchment",
            region=self.catchment.region,
        )
        Collection.objects.create(
            name="Ratio No Collection Food",
            catchment=no_coll_catchment,
            waste_category=food_category,
            collection_system=no_collection_system,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

        ratio_response = self.client.get(
            "/waste_collection/waste-atlas/api/waste-ratio/",
            {"country": "DE", "year": 2024, "scope": "historical"},
        )
        system_response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-collection-system/",
            {"country": "DE", "year": 2024, "scope": "historical"},
        )

        self.assertEqual(ratio_response.status_code, status.HTTP_200_OK)
        self.assertEqual(system_response.status_code, status.HTTP_200_OK)
        row = next(
            item
            for item in ratio_response.data
            if item["catchment_id"] == no_coll_catchment.id
        )
        self.assertIsNone(row["ratio"])
        self.assertIsNone(row["bio_amount"])
        self.assertIsNone(row["residual_amount"])
        self.assertIs(row["no_collection"], True)
        system_row = next(
            item
            for item in system_response.data
            if item["catchment_id"] == no_coll_catchment.id
        )
        self.assertEqual(system_row["collection_system"], "No separate collection")

    def test_waste_ratio_ignores_point_in_time_population(self):
        """A stock observation does not substitute for the annual average."""
        self.pop_observation.delete()
        stock = PopulationDataset.objects.create(
            slug="ratio-stock-population",
            name="Ratio stock population",
            provider="Eurostat",
            source_code="demo_r_pjanaggr3",
            geographic_scope="nuts",
            temporal_basis="point_in_time",
            classification_version="NUTS2021",
            is_canonical=True,
        )
        PopulationObservation.objects.create(
            dataset=stock, region=self.catchment.region, year=2024, value=1000
        )

        response = self.client.get(
            "/waste_collection/waste-atlas/api/waste-ratio/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = next(
            item for item in response.data if item["catchment_id"] == self.catchment.id
        )
        self.assertIsNone(row["bio_amount"])
        self.assertEqual(row["residual_amount"], 50.0)
        self.assertIsNone(row["ratio"])


class SouthTyrolCollectionPointTests(APITestCase):
    """Regression tests for South Tyrol collection-point atlas fix.

    Tests the new BiowasteCollectionPointCountViewSet, ResidualCollectionPointCountViewSet,
    and CollectionPointCountRatioViewSet that support waste-category-specific collection
    point counts for regions like South Tyrol.
    """

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.food_category, _ = WasteCategory.objects.get_or_create(name="Food waste")
        cls.residual_category, _ = WasteCategory.objects.get_or_create(
            name="Residual waste"
        )
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.region = Region.objects.create(name="South Tyrol Region", country="IT")
        cls.catchment_both = CollectionCatchment.objects.create(
            name="South Tyrol Both", region=cls.region
        )
        cls.catchment_bio_only = CollectionCatchment.objects.create(
            name="South Tyrol Bio Only", region=cls.region
        )
        cls.cp_property = Property.objects.create(name="number of collection points")
        cls.unit, _ = Unit.objects.get_or_create(
            name="No unit",
            defaults={"dimensionless": True},
        )
        cls.cp_property.allowed_units.add(cls.unit)

        # Create biowaste and residual collections for catchment_both
        cls.bio_collection = Collection.objects.create(
            name="South Tyrol Bio Collection",
            catchment=cls.catchment_both,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        cls.residual_collection = Collection.objects.create(
            name="South Tyrol Residual Collection",
            catchment=cls.catchment_both,
            waste_category=cls.residual_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        # Create collection point values
        CollectionPropertyValue.objects.create(
            collection=cls.bio_collection,
            property=cls.cp_property,
            unit=cls.unit,
            year=2024,
            average=10.5,
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=cls.residual_collection,
            property=cls.cp_property,
            unit=cls.unit,
            year=2024,
            average=5,
            publication_status="published",
        )

        # Create biowaste-only collection for catchment_bio_only
        cls.bio_only_collection = Collection.objects.create(
            name="South Tyrol Bio Only Collection",
            catchment=cls.catchment_bio_only,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=cls.bio_only_collection,
            property=cls.cp_property,
            unit=cls.unit,
            year=2024,
            average=8,
            publication_status="published",
        )

    def test_biowaste_collection_point_count_endpoint(self):
        """BiowasteCollectionPointCountViewSet returns bio-specific collection point counts."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-collection-point-count/",
            {"country": "IT", "year": 2024},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertEqual(
            by_catchment[self.catchment_both.id]["collection_point_count"], 10.5
        )
        self.assertEqual(
            by_catchment[self.catchment_bio_only.id]["collection_point_count"], 8.0
        )
        self.assertTrue(by_catchment[self.catchment_both.id]["is_door_to_door"])

    def test_residual_collection_point_count_endpoint(self):
        """ResidualCollectionPointCountViewSet returns residual-specific collection point counts."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/residual-collection-point-count/",
            {"country": "IT", "year": 2024},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertEqual(
            by_catchment[self.catchment_both.id]["collection_point_count"], 5.0
        )
        self.assertNotIn(self.catchment_bio_only.id, by_catchment)

    def test_collection_point_count_ratio_endpoint(self):
        """CollectionPointCountRatioViewSet computes bio/residual collection point ratio."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/collection-point-count-ratio/",
            {"country": "IT", "year": 2024},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        self.assertEqual(by_catchment[self.catchment_both.id]["bio_count"], 10.5)
        self.assertEqual(by_catchment[self.catchment_both.id]["residual_count"], 5.0)
        self.assertEqual(by_catchment[self.catchment_both.id]["ratio"], 2.1)
        # Bio-only catchment should have null ratio
        self.assertIsNone(by_catchment[self.catchment_bio_only.id]["residual_count"])
        self.assertIsNone(by_catchment[self.catchment_bio_only.id]["ratio"])

    def test_collection_point_count_ratio_zero_guard(self):
        """CollectionPointCountRatioViewSet guards against division by zero."""
        # Add a residual collection with 0 collection points
        zero_collection = Collection.objects.create(
            name="South Tyrol Zero Collection",
            catchment=self.catchment_both,
            waste_category=self.residual_category,
            collection_system=self.d2d,
            valid_from=date(2025, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=zero_collection,
            property=self.cp_property,
            unit=self.unit,
            year=2025,
            average=0,
            publication_status="published",
        )

        response = self.client.get(
            "/waste_collection/waste-atlas/api/collection-point-count-ratio/",
            {"country": "IT", "year": 2025},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        # When residual count is 0, ratio should be None (not ZeroDivisionError)
        self.assertEqual(by_catchment[self.catchment_both.id]["residual_count"], 0)
        self.assertIsNone(by_catchment[self.catchment_both.id]["ratio"])


class FalsyZeroRatioGuardTests(APITestCase):
    """Regression tests for falsy-zero guard fixes in ratio viewsets.

    Tests that CollectionCountRatioViewSet and MinBinSizeRatioViewSet properly
    handle zero values in the denominator, treating them as None rather than
    as falsy values that would be skipped.
    """

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.food_category, _ = WasteCategory.objects.get_or_create(name="Food waste")
        cls.residual_category, _ = WasteCategory.objects.get_or_create(
            name="Residual waste"
        )
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.region = Region.objects.create(name="Zero Guard Region", country="DE")
        cls.catchment_zero = CollectionCatchment.objects.create(
            name="Zero Guard", region=cls.region
        )

        # Create collections with zero residual count
        cls.bio_frequency = cls._create_frequency(name="Zero Bio Frequency", count=52)
        cls.residual_frequency = cls._create_frequency(
            name="Zero Residual Frequency", count=0
        )

        Collection.objects.create(
            name="Zero bio collection",
            catchment=cls.catchment_zero,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            frequency=cls.bio_frequency,
            valid_from=date(2024, 1, 1),
            min_bin_size=60,
            publication_status="published",
        )
        Collection.objects.create(
            name="Zero residual collection",
            catchment=cls.catchment_zero,
            waste_category=cls.residual_category,
            collection_system=cls.d2d,
            frequency=cls.residual_frequency,
            valid_from=date(2024, 1, 1),
            min_bin_size=0,
            publication_status="published",
        )

    @classmethod
    def _create_frequency(cls, *, name, count):
        frequency = CollectionFrequency.objects.create(name=name, type="Fixed")
        distribution, _ = TemporalDistribution.objects.get_or_create(
            name="Months of the year"
        )
        january, _ = Timestep.objects.get_or_create(
            name=f"{name} January",
            distribution=distribution,
            defaults={"order": 10},
        )
        december, _ = Timestep.objects.get_or_create(
            name=f"{name} December",
            distribution=distribution,
            defaults={"order": 120},
        )
        season = CollectionSeason.objects.create(
            distribution=distribution,
            first_timestep=january,
            last_timestep=december,
        )
        CollectionCountOptions.objects.create(
            frequency=frequency,
            season=season,
            standard=count,
        )
        return frequency

    def test_collection_count_ratio_zero_denominator_guard(self):
        """CollectionCountRatioViewSet guards against division by zero.

        Regression test: before the fix, the condition `if bio_count is not None and residual_count:`
        would treat residual_count=0 as falsy and skip the ratio calculation entirely,
        rather than computing the ratio and guarding against division by zero.
        """
        response = self.client.get(
            "/waste_collection/waste-atlas/api/collection-count-ratio/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_zero.id]
        self.assertEqual(row["bio_count"], 52)
        self.assertEqual(row["residual_count"], 0)
        # Ratio should be None when denominator is 0, not a ZeroDivisionError
        self.assertIsNone(row["ratio"])

    def test_min_bin_size_ratio_zero_denominator_guard(self):
        """MinBinSizeRatioViewSet guards against division by zero.

        Regression test: before the fix, the condition `if bio_size is not None and residual_size:`
        would treat residual_size=0 as falsy and skip the ratio calculation entirely,
        rather than computing the ratio and guarding against division by zero.
        """
        response = self.client.get(
            "/waste_collection/waste-atlas/api/min-bin-size-ratio/",
            {"country": "DE", "year": 2024},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_zero.id]
        self.assertEqual(row["bio_min_bin_size"], 60.0)
        self.assertEqual(row["residual_min_bin_size"], 0)
        # Ratio should be None when denominator is 0, not a ZeroDivisionError
        self.assertIsNone(row["ratio"])


class CollectionPointCountNoDataAndDtDTests(APITestCase):
    """Tests for no-data and door-to-door cases in split collection-point count endpoints.

    Verifies that:
    - Catchments with a collection but no collection_point_count property value
      return collection_point_count=null (no-data case).
    - Catchments with a door-to-door collection and no property value set
      is_door_to_door=True and collection_point_count=null.
    - The ratio endpoint exposes bio_is_door_to_door correctly when bio has DtD
      but no count data.
    """

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.residual_category, _ = WasteCategory.objects.get_or_create(
            name="Residual waste"
        )
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.bring_point, _ = CollectionSystem.objects.get_or_create(name="Bring point")

        cls.region = Region.objects.create(name="CP No-Data Region", country="AT")
        # Catchment A: biowaste DtD collection, no CPV → no-data + is_door_to_door=True
        cls.catchment_dtd_no_cpv = CollectionCatchment.objects.create(
            name="CP DtD No CPV", region=cls.region
        )
        Collection.objects.create(
            name="CP DtD No CPV Bio Collection",
            catchment=cls.catchment_dtd_no_cpv,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

        # Catchment B: biowaste bring-point collection, no CPV → no-data + is_door_to_door=False
        cls.catchment_bp_no_cpv = CollectionCatchment.objects.create(
            name="CP BP No CPV", region=cls.region
        )
        Collection.objects.create(
            name="CP BP No CPV Bio Collection",
            catchment=cls.catchment_bp_no_cpv,
            waste_category=cls.bio_category,
            collection_system=cls.bring_point,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

        # Catchment C: biowaste DtD (no CPV) + residual with CPV
        #   → ratio endpoint should expose bio_is_door_to_door=True, bio_count=null
        cls.catchment_dtd_bio_with_residual = CollectionCatchment.objects.create(
            name="CP DtD Bio With Residual", region=cls.region
        )
        cls.cp_property = Property.objects.create(
            name="number of collection points [nodata-test]"
        )
        cls.unit, _ = Unit.objects.get_or_create(
            name="No unit",
            defaults={"dimensionless": True},
        )
        cls.cp_property.allowed_units.add(cls.unit)

        Collection.objects.create(
            name="CP DtD Bio Collection (no CPV)",
            catchment=cls.catchment_dtd_bio_with_residual,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        cls.residual_collection_c = Collection.objects.create(
            name="CP Residual Collection C",
            catchment=cls.catchment_dtd_bio_with_residual,
            waste_category=cls.residual_category,
            collection_system=cls.bring_point,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        # Only create a CPV for the property used by COLLECTION_POINT_COUNT_PROPERTY_NAME
        # (viewsets hardcode "number of collection points")
        cls.std_property, _ = Property.objects.get_or_create(
            name="number of collection points"
        )
        cls.std_property.allowed_units.add(cls.unit)
        CollectionPropertyValue.objects.create(
            collection=cls.residual_collection_c,
            property=cls.std_property,
            unit=cls.unit,
            year=2024,
            average=7,
            publication_status="published",
        )

    def test_biowaste_dtd_no_cpv_returns_null_count_and_dtd_flag(self):
        """BiowasteCollectionPointCountViewSet: DtD catchment with no CPV has null count, is_door_to_door=True."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-collection-point-count/",
            {"country": "AT", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_dtd_no_cpv.id]
        self.assertIsNone(row["collection_point_count"])
        self.assertTrue(row["is_door_to_door"])

    def test_biowaste_bp_no_cpv_returns_null_count_and_no_dtd_flag(self):
        """BiowasteCollectionPointCountViewSet: bring-point catchment with no CPV has null count, is_door_to_door=False."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-collection-point-count/",
            {"country": "AT", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_bp_no_cpv.id]
        self.assertIsNone(row["collection_point_count"])
        self.assertFalse(row["is_door_to_door"])

    def test_residual_no_cpv_catchment_excluded(self):
        """ResidualCollectionPointCountViewSet: catchments with only biowaste collections are excluded."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/residual-collection-point-count/",
            {"country": "AT", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        # Catchments A and B have only biowaste collections
        self.assertNotIn(self.catchment_dtd_no_cpv.id, by_catchment)
        self.assertNotIn(self.catchment_bp_no_cpv.id, by_catchment)

    def test_ratio_endpoint_bio_dtd_no_count_with_residual_count(self):
        """Ratio endpoint: bio DtD (no count) + residual with count → bio_is_door_to_door=True, bio_count=null, ratio=null."""
        response = self.client.get(
            "/waste_collection/waste-atlas/api/collection-point-count-ratio/",
            {"country": "AT", "year": 2024},
        )
        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_dtd_bio_with_residual.id]
        self.assertIsNone(row["bio_count"])
        self.assertTrue(row["bio_is_door_to_door"])
        self.assertEqual(row["residual_count"], 7.0)
        self.assertIsNone(row["ratio"])


class BiowasteImpurityViewSetTests(APITestCase):
    """Tests for BiowasteImpurityViewSet."""

    endpoint = "/waste_collection/waste-atlas/api/biowaste-impurity/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.no_collection, _ = CollectionSystem.objects.get_or_create(
            name="No separate collection"
        )

        cls.impurity_property, _ = Property.objects.get_or_create(
            name="biowaste impurity rate"
        )
        cls.pct_unit, _ = Unit.objects.get_or_create(name="%")
        cls.impurity_property.allowed_units.add(cls.pct_unit)

        cls.region = Region.objects.create(name="Impurity Test Region", country="ES")

        # Catchment A: DtD with impurity data
        cls.catchment_with_data = CollectionCatchment.objects.create(
            name="Impurity With Data", region=cls.region
        )
        cls.collection_with_data = Collection.objects.create(
            name="Impurity With Data Bio",
            catchment=cls.catchment_with_data,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        cls.collection_with_data_predecessor = Collection.objects.create(
            name="Impurity With Data Bio Predecessor",
            catchment=cls.catchment_with_data,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2020, 1, 1),
            publication_status="archived",
        )
        cls.collection_with_data.predecessors.add(cls.collection_with_data_predecessor)
        CollectionPropertyValue.objects.create(
            collection=cls.collection_with_data_predecessor,
            property=cls.impurity_property,
            unit=cls.pct_unit,
            year=2024,
            average=8.5,
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=cls.collection_with_data_predecessor,
            property=cls.impurity_property,
            unit=cls.pct_unit,
            year=2020,
            average=12.5,
            publication_status="published",
        )

        # Catchment B: DtD with no CPV → impurity_rate=null, no_collection=False
        cls.catchment_no_data = CollectionCatchment.objects.create(
            name="Impurity No Data", region=cls.region
        )
        Collection.objects.create(
            name="Impurity No Data Bio",
            catchment=cls.catchment_no_data,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

        # Catchment C: No separate collection → no_collection=True
        cls.catchment_no_sep = CollectionCatchment.objects.create(
            name="Impurity No Sep", region=cls.region
        )
        Collection.objects.create(
            name="Impurity No Sep Bio",
            catchment=cls.catchment_no_sep,
            waste_category=cls.bio_category,
            collection_system=cls.no_collection,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

    def _by_catchment(self, country="ES", year=2024):
        response = self.client.get(self.endpoint, {"country": country, "year": year})
        self.assertEqual(response.status_code, 200)
        return {r["catchment_id"]: r for r in response.data}

    def test_impurity_rate_returned_from_collection_version_chain(self):
        by_catchment = self._by_catchment()
        row = by_catchment[self.catchment_with_data.id]
        self.assertEqual(row["impurity_rate"], 8.5)
        self.assertFalse(row["no_collection"])

    def test_impurity_year_can_differ_from_collection_year(self):
        response = self.client.get(
            self.endpoint,
            {"country": "ES", "year": 2020, "collection_year": 2024},
        )

        self.assertEqual(response.status_code, 200)
        by_catchment = {r["catchment_id"]: r for r in response.data}
        row = by_catchment[self.catchment_with_data.id]
        self.assertEqual(row["impurity_rate"], 12.5)
        self.assertFalse(row["no_collection"])

    def test_impurity_rate_null_when_no_cpv(self):
        by_catchment = self._by_catchment()
        row = by_catchment[self.catchment_no_data.id]
        self.assertIsNone(row["impurity_rate"])
        self.assertFalse(row["no_collection"])

    def test_no_collection_flag_set_for_no_sep_catchment(self):
        by_catchment = self._by_catchment()
        row = by_catchment[self.catchment_no_sep.id]
        self.assertTrue(row["no_collection"])
        self.assertIsNone(row["impurity_rate"])

    def test_country_filter_excludes_other_countries(self):
        by_catchment = self._by_catchment(country="DE", year=2024)
        self.assertNotIn(self.catchment_with_data.id, by_catchment)


class WeeklyBpAccessDaysViewSetTests(APITestCase):
    """Tests for WeeklyBpAccessDaysViewSet."""

    endpoint = "/waste_collection/waste-atlas/api/weekly-bp-access-days/"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.bio_category, _ = WasteCategory.objects.get_or_create(name="Biowaste")
        cls.d2d, _ = CollectionSystem.objects.get_or_create(name="Door to door")
        cls.bring_point, _ = CollectionSystem.objects.get_or_create(name="Bring point")
        cls.mixed, _ = CollectionSystem.objects.get_or_create(
            name="Mixed door-to-door and bring point"
        )

        cls.bp_days_property, _ = Property.objects.get_or_create(
            name="weekly bring-point access days"
        )
        cls.days_unit, _ = Unit.objects.get_or_create(name="d/wk")
        cls.bp_days_property.allowed_units.add(cls.days_unit)

        cls.region = Region.objects.create(name="Weekly BP Test Region", country="ES")

        # Catchment A: bring-point with CPV → has_bring_point=True, value present
        cls.catchment_bp_with_data = CollectionCatchment.objects.create(
            name="Weekly BP With Data", region=cls.region
        )
        cls.collection_bp = Collection.objects.create(
            name="Weekly BP With Data Bio",
            catchment=cls.catchment_bp_with_data,
            waste_category=cls.bio_category,
            collection_system=cls.bring_point,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=cls.collection_bp,
            property=cls.bp_days_property,
            unit=cls.days_unit,
            year=2024,
            average=5.0,
            publication_status="published",
        )

        # Catchment B: mixed with CPV → has_bring_point=True, value present
        cls.catchment_mixed = CollectionCatchment.objects.create(
            name="Weekly BP Mixed", region=cls.region
        )
        cls.collection_mixed = Collection.objects.create(
            name="Weekly BP Mixed Bio",
            catchment=cls.catchment_mixed,
            waste_category=cls.bio_category,
            collection_system=cls.mixed,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=cls.collection_mixed,
            property=cls.bp_days_property,
            unit=cls.days_unit,
            year=2024,
            average=3.0,
            publication_status="published",
        )

        # Catchment C: DtD → has_bring_point=False, value null
        cls.catchment_dtd = CollectionCatchment.objects.create(
            name="Weekly BP DtD", region=cls.region
        )
        Collection.objects.create(
            name="Weekly BP DtD Bio",
            catchment=cls.catchment_dtd,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

        # Catchment D: bring-point but no CPV → has_bring_point=True, value null
        cls.catchment_bp_no_data = CollectionCatchment.objects.create(
            name="Weekly BP No CPV", region=cls.region
        )
        Collection.objects.create(
            name="Weekly BP No CPV Bio",
            catchment=cls.catchment_bp_no_data,
            waste_category=cls.bio_category,
            collection_system=cls.bring_point,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

    def _by_catchment(self, country="ES", year=2024):
        response = self.client.get(self.endpoint, {"country": country, "year": year})
        self.assertEqual(response.status_code, 200)
        return {r["catchment_id"]: r for r in response.data}

    def test_bring_point_catchment_has_bp_flag_and_value(self):
        by_catchment = self._by_catchment()
        row = by_catchment[self.catchment_bp_with_data.id]
        self.assertTrue(row["has_bring_point"])
        self.assertEqual(row["weekly_access_days"], 5.0)

    def test_mixed_catchment_has_bp_flag_and_value(self):
        by_catchment = self._by_catchment()
        row = by_catchment[self.catchment_mixed.id]
        self.assertTrue(row["has_bring_point"])
        self.assertEqual(row["weekly_access_days"], 3.0)

    def test_dtd_catchment_no_bp_flag_and_null_value(self):
        by_catchment = self._by_catchment()
        row = by_catchment[self.catchment_dtd.id]
        self.assertFalse(row["has_bring_point"])
        self.assertIsNone(row["weekly_access_days"])

    def test_bring_point_no_cpv_has_bp_flag_null_value(self):
        by_catchment = self._by_catchment()
        row = by_catchment[self.catchment_bp_no_data.id]
        self.assertTrue(row["has_bring_point"])
        self.assertIsNone(row["weekly_access_days"])

    def test_country_filter_excludes_other_countries(self):
        by_catchment = self._by_catchment(country="DE", year=2024)
        self.assertNotIn(self.catchment_bp_with_data.id, by_catchment)


class WasteAtlasPublicationScopingTests(APITestCase):
    """Non-published collections must never appear in waste atlas API responses."""

    ENDPOINTS = {
        "collection_system": "/waste_collection/waste-atlas/api/collection-system/",
        "catchment_geojson": "/waste_collection/waste-atlas/api/catchment/geojson/",
        "collector_orga_level": "/waste_collection/waste-atlas/api/collector-orga-level/",
        "collection_orga_level": "/waste_collection/waste-atlas/api/collection-orga-level/",
        "participation_policy": "/waste_collection/waste-atlas/api/participation-policy/",
        "conflicts": "/waste_collection/waste-atlas/api/collection-conflicts/",
    }

    @classmethod
    def _region_with_borders(cls, name):
        borders = GeoPolygon.objects.create(
            geom="MULTIPOLYGON(((0 0, 0 1, 1 1, 1 0, 0 0)))",
        )
        return Region.objects.create(name=name, country="DE", borders=borders)

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        cls.region = cls._region_with_borders("Pub Scope Region")
        cls.d2d = CollectionSystem.objects.create(name="Door to door")
        cls.bio_category = WasteCategory.objects.create(name="Biowaste")
        cls.collector = Collector.objects.create(name="Pub Scope Collector")
        cls.user = User.objects.create_user(username="pubscopeuser")

        cls.published_catchment = CollectionCatchment.objects.create(
            name="Published Catchment",
            region=cls.region,
        )
        cls.collector.catchment = cls.published_catchment
        cls.collector.save()

        cls.published_collection = Collection.objects.create(
            name="Published Collection",
            owner=cls.user,
            catchment=cls.published_catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="published",
            collector=cls.collector,
        )

        cls.private_catchment = CollectionCatchment.objects.create(
            name="Private Catchment",
            region=cls._region_with_borders("Private Region"),
        )
        cls.private_collector = Collector.objects.create(
            name="Private Collector",
            catchment=cls.private_catchment,
        )
        cls.private_collection = Collection.objects.create(
            name="Private Collection",
            owner=cls.user,
            catchment=cls.private_catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="private",
            collector=cls.private_collector,
        )

        cls.review_catchment = CollectionCatchment.objects.create(
            name="Review Catchment",
            region=cls._region_with_borders("Review Region"),
        )
        cls.review_collection = Collection.objects.create(
            name="Review Collection",
            owner=cls.user,
            catchment=cls.review_catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="review",
        )

        # Historical (2022) collections in their own catchments. Archived data
        # was necessarily published before (``archive`` only transitions from
        # ``published``), so it must remain visible in historical-year maps,
        # while private/review/declined data must never leak.
        cls.archived_catchment = CollectionCatchment.objects.create(
            name="Archived Catchment",
            region=cls._region_with_borders("Archived Region"),
        )
        cls.archived_collector = Collector.objects.create(
            name="Archived Collector",
            catchment=cls.archived_catchment,
        )
        cls.archived_collection = Collection.objects.create(
            name="Archived Collection",
            owner=cls.user,
            catchment=cls.archived_catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2022, 1, 1),
            publication_status="archived",
            collector=cls.archived_collector,
        )

        cls.historical_private_catchment = CollectionCatchment.objects.create(
            name="Historical Private Catchment",
            region=cls._region_with_borders("Historical Private Region"),
        )
        cls.historical_private_collection = Collection.objects.create(
            name="Historical Private Collection",
            owner=cls.user,
            catchment=cls.historical_private_catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2022, 1, 1),
            publication_status="private",
        )

        cls.historical_review_catchment = CollectionCatchment.objects.create(
            name="Historical Review Catchment",
            region=cls._region_with_borders("Historical Review Region"),
        )
        cls.historical_review_collection = Collection.objects.create(
            name="Historical Review Collection",
            owner=cls.user,
            catchment=cls.historical_review_catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2022, 1, 1),
            publication_status="review",
        )

        cls.historical_declined_catchment = CollectionCatchment.objects.create(
            name="Historical Declined Catchment",
            region=cls._region_with_borders("Historical Declined Region"),
        )
        cls.historical_declined_collection = Collection.objects.create(
            name="Historical Declined Collection",
            owner=cls.user,
            catchment=cls.historical_declined_catchment,
            waste_category=cls.bio_category,
            collection_system=cls.d2d,
            valid_from=date(2022, 1, 1),
            publication_status="declined",
        )

    def _get(self, endpoint_key, **extra_params):
        params = {"country": "DE", "year": 2024, **extra_params}
        return self.client.get(self.ENDPOINTS[endpoint_key], params)

    def _catchment_ids(self, response):
        if isinstance(response.data, dict) and "features" in response.data:
            return {f["properties"]["catchment_id"] for f in response.data["features"]}
        return {row["catchment_id"] for row in response.data}

    def test_collection_system_excludes_private(self):
        response = self._get("collection_system")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)

    def test_collection_system_excludes_review(self):
        response = self._get("collection_system")
        ids = self._catchment_ids(response)
        self.assertNotIn(self.review_catchment.id, ids)

    def test_catchment_geojson_excludes_non_published(self):
        response = self._get("catchment_geojson")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)

    def test_anonymous_atlas_endpoints_hide_other_users_private_records(self):
        self.client.logout()

        collection_system = self._get("collection_system")
        catchment_geojson = self._get("catchment_geojson")

        self.assertEqual(collection_system.status_code, status.HTTP_200_OK)
        self.assertEqual(catchment_geojson.status_code, status.HTTP_200_OK)
        self.assertNotIn(
            self.private_catchment.id,
            self._catchment_ids(collection_system),
        )
        self.assertNotIn(
            self.private_catchment.id,
            self._catchment_ids(catchment_geojson),
        )

    def test_catchment_geojson_includes_selected_collection_detail_url(self):
        response = self._get(
            "catchment_geojson",
            collection_detail_category="biowaste",
        )

        published_feature = next(
            feature
            for feature in response.data["features"]
            if feature["properties"]["catchment_id"] == self.published_catchment.id
        )

        self.assertEqual(
            published_feature["properties"]["collection_detail_url"],
            reverse(
                "collection-detail",
                kwargs={"pk": self.published_collection.id},
            ),
        )

    def test_catchment_geojson_links_the_collection_selected_for_displayed_value(self):
        bring_point = CollectionSystem.objects.create(name="Bring point")
        lower_priority_collection = Collection.objects.create(
            name="Lower Priority Published Collection",
            owner=self.user,
            catchment=self.published_catchment,
            waste_category=self.bio_category,
            collection_system=bring_point,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        hidden_private = Collection.objects.create(
            name="Hidden Private Collection",
            owner=self.user,
            catchment=self.published_catchment,
            waste_category=self.bio_category,
            collection_system=self.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="private",
        )

        thematic_response = self._get("collection_system")
        thematic_row = next(
            row
            for row in thematic_response.data
            if row["catchment_id"] == self.published_catchment.id
        )
        response = self._get(
            "catchment_geojson",
            collection_detail_category="biowaste",
        )
        feature = next(
            feature
            for feature in response.data["features"]
            if feature["properties"]["catchment_id"] == self.published_catchment.id
        )

        self.assertEqual(thematic_row["collection_system"], self.d2d.name)
        self.assertEqual(
            feature["properties"]["collection_detail_url"],
            reverse(
                "collection-detail",
                kwargs={"pk": self.published_collection.id},
            ),
        )
        self.assertNotEqual(
            feature["properties"]["collection_detail_url"],
            reverse(
                "collection-detail",
                kwargs={"pk": lower_priority_collection.id},
            ),
        )
        self.assertNotEqual(
            feature["properties"]["collection_detail_url"],
            reverse("collection-detail", kwargs={"pk": hidden_private.id}),
        )

    def test_collector_orga_level_excludes_non_published(self):
        response = self._get("collector_orga_level")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)

    def test_collection_orga_level_excludes_non_published(self):
        response = self._get("collection_orga_level")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)

    def test_participation_policy_excludes_non_published(self):
        response = self._get("participation_policy")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)

    def test_conflicts_excludes_non_published(self):
        moderator = User.objects.create_user("pubscope-moderator")
        moderator.user_permissions.add(
            Permission.objects.get(
                content_type=ContentType.objects.get_for_model(Collection),
                codename="can_moderate_collection",
            )
        )
        self.client.force_login(moderator)
        response = self._get("conflicts", theme="collection_system", scope="published")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)

    # --- Staff bypass tests ---

    def test_staff_only_sees_public_historical_in_collection_system(self):
        staff = User.objects.create_user("staffuser", is_staff=True)
        self.client.force_login(staff)
        response = self._get("collection_system")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)

    def test_staff_only_sees_public_historical_in_catchment_geojson(self):
        staff = User.objects.create_user("staffuser2", is_staff=True)
        self.client.force_login(staff)
        response = self._get("catchment_geojson")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)

    def test_staff_only_sees_public_historical_in_collection_orga_level(self):
        staff = User.objects.create_user("staffuser3", is_staff=True)
        self.client.force_login(staff)
        response = self._get("collection_orga_level")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)

    def test_anonymous_still_gets_public_historical_only(self):
        """Anonymous visitors keep the authorized public-historical set."""
        self.client.logout()
        response = self._get("collection_system")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._catchment_ids(response)
        self.assertIn(self.published_catchment.id, ids)
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)

    def test_explicit_published_scope_is_public_even_for_staff(self):
        staff = User.objects.create_user("scope_staff", is_staff=True)
        self.client.force_login(staff)
        for key in ("collection_system", "catchment_geojson", "collection_orga_level"):
            ids = self._catchment_ids(self._get(key, scope="published"))
            self.assertIn(self.published_catchment.id, ids, key)
            self.assertNotIn(self.private_catchment.id, ids, key)
            self.assertNotIn(self.review_catchment.id, ids, key)

    def test_mine_scope_only_shows_own_collections(self):
        other = User.objects.create_user("other_scope_user")
        other_collection = Collection.objects.create(
            name="Other private collection",
            owner=other,
            catchment=CollectionCatchment.objects.create(
                name="Other catchment",
                region=self._region_with_borders("Other region"),
            ),
            waste_category=self.bio_category,
            collection_system=self.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="private",
        )
        self.client.force_login(self.user)
        for key in ("collection_system", "catchment_geojson", "collection_orga_level"):
            ids = self._catchment_ids(self._get(key, scope="mine"))
            self.assertIn(self.published_catchment.id, ids, key)
            self.assertIn(self.private_catchment.id, ids, key)
            self.assertIn(self.review_catchment.id, ids, key)
            self.assertNotIn(other_collection.catchment_id, ids, key)

        other_collection.publication_status = "published"
        other_collection.save(update_fields=["publication_status"])
        ids = self._catchment_ids(self._get("collection_system", scope="mine"))
        self.assertNotIn(other_collection.catchment_id, ids)

    def test_review_scope_shows_own_review_and_moderated_rows(self):
        # The owner can see their own in-review submission.
        self.client.force_login(self.user)
        for key in ("collection_system", "catchment_geojson"):
            ids = self._catchment_ids(self._get(key, scope="review"))
            self.assertIn(self.review_catchment.id, ids, key)

        # A non-owner without moderation rights sees none of it.
        self.client.force_login(User.objects.create_user("scope_stranger"))
        for key in ("collection_system", "catchment_geojson"):
            ids = self._catchment_ids(self._get(key, scope="review"))
            self.assertNotIn(self.review_catchment.id, ids, key)

        moderator = User.objects.create_user("scope_moderator")
        moderator.user_permissions.add(
            Permission.objects.get(
                content_type=ContentType.objects.get_for_model(Collection),
                codename="can_moderate_collection",
            )
        )
        self.client.force_login(moderator)
        for key in ("collection_system", "catchment_geojson"):
            ids = self._catchment_ids(self._get(key, scope="review"))
            self.assertIn(self.review_catchment.id, ids, key)
            self.assertNotIn(self.private_catchment.id, ids, key)
            self.assertNotIn(self.published_catchment.id, ids, key)

    def test_all_scope_is_staff_only(self):
        declined = Collection.objects.create(
            name="Declined collection",
            owner=self.user,
            catchment=CollectionCatchment.objects.create(
                name="Declined catchment",
                region=self._region_with_borders("Declined region"),
            ),
            waste_category=self.bio_category,
            collection_system=self.d2d,
            valid_from=date(2024, 1, 1),
            publication_status="declined",
        )
        self.client.force_login(self.user)
        for key in ("collection_system", "catchment_geojson"):
            ids = self._catchment_ids(self._get(key, scope="all"))
            self.assertNotIn(self.private_catchment.id, ids, key)
            self.assertNotIn(declined.catchment_id, ids, key)
        self.assertIn(
            declined.catchment_id,
            self._catchment_ids(self._get("collection_system", scope="mine")),
        )
        # A Django staff flag alone never opens the administrator scope.
        staff = User.objects.create_user("scope_all_staff", is_staff=True)
        self.client.force_login(staff)
        ids = self._catchment_ids(self._get("collection_system", scope="all"))
        self.assertNotIn(self.private_catchment.id, ids)
        self.assertNotIn(self.review_catchment.id, ids)
        self.assertNotIn(declined.catchment_id, ids)
        # A non-staff administrator sees every status.
        admin = User.objects.create_user("scope_all_admin")
        admin.user_permissions.add(
            Permission.objects.get(codename="administer_objects")
        )
        self.client.force_login(admin)
        ids = self._catchment_ids(self._get("collection_system", scope="all"))
        self.assertIn(self.private_catchment.id, ids)
        self.assertIn(self.review_catchment.id, ids)
        self.assertIn(declined.catchment_id, ids)

    def test_mine_scope_does_not_leak_to_anonymous_or_invalid_scope(self):
        for scope in ("mine", "review", "all", "unexpected"):
            for key in ("collection_system", "catchment_geojson"):
                ids = self._catchment_ids(self._get(key, scope=scope))
                self.assertNotIn(self.private_catchment.id, ids, (scope, key))
                self.assertNotIn(self.review_catchment.id, ids, (scope, key))

    def test_mine_measurements_exclude_another_owners_private_value(self):
        prop, _ = Property.objects.get_or_create(name="biowaste impurity rate")
        unit, _ = Unit.objects.get_or_create(name="%")
        CollectionPropertyValue.objects.create(
            collection=self.private_collection,
            property=prop,
            unit=unit,
            year=2024,
            average=8.5,
            owner=self.user,
            publication_status="private",
        )
        CollectionPropertyValue.objects.create(
            collection=self.private_collection,
            property=prop,
            unit=unit,
            year=2024,
            average=99,
            owner=User.objects.create_user("other_measurement_owner"),
            publication_status="private",
        )
        self.client.force_login(self.user)
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-impurity/",
            {"country": "DE", "year": 2024, "scope": "mine"},
        )
        self.assertEqual(response.status_code, 200)
        row = next(
            r for r in response.data if r["catchment_id"] == self.private_catchment.id
        )
        self.assertEqual(row["impurity_rate"], 8.5)

        point_property, _ = Property.objects.get_or_create(
            name="number of collection points"
        )
        point_unit, _ = Unit.objects.get_or_create(name="No unit")
        CollectionPropertyValue.objects.create(
            collection=self.private_collection,
            property=point_property,
            unit=point_unit,
            year=2024,
            average=99,
            owner=User.objects.get(username="other_measurement_owner"),
            publication_status="private",
        )
        response = self.client.get(
            "/waste_collection/waste-atlas/api/collection-point-count/",
            {"country": "DE", "year": 2024, "scope": "mine"},
        )
        self.assertEqual(response.status_code, 200)
        row = next(
            r for r in response.data if r["catchment_id"] == self.private_catchment.id
        )
        self.assertIsNone(row["collection_point_count"])

    def test_published_scope_excludes_private_measurements(self):
        prop, _ = Property.objects.get_or_create(name="number of collection points")
        unit, _ = Unit.objects.get_or_create(name="No unit")
        CollectionPropertyValue.objects.create(
            collection=self.published_collection,
            property=prop,
            unit=unit,
            year=2024,
            average=99,
            owner=self.user,
            publication_status="private",
        )
        for scope in (None, "published"):
            params = {"country": "DE", "year": 2024}
            if scope:
                params["scope"] = scope
            response = self.client.get(
                "/waste_collection/waste-atlas/api/collection-point-count/", params
            )
            self.assertEqual(response.status_code, 200)
            row = next(
                r
                for r in response.data
                if r["catchment_id"] == self.published_catchment.id
            )
            self.assertIsNone(row["collection_point_count"])

    def test_review_measurements_use_public_predecessor_not_private_value(self):
        prop, _ = Property.objects.get_or_create(name="biowaste impurity rate")
        unit, _ = Unit.objects.get_or_create(name="%")
        self.review_collection.predecessors.add(self.published_collection)
        CollectionPropertyValue.objects.create(
            collection=self.published_collection,
            property=prop,
            unit=unit,
            year=2024,
            average=8.5,
            publication_status="published",
        )
        CollectionPropertyValue.objects.create(
            collection=self.review_collection,
            property=prop,
            unit=unit,
            year=2024,
            average=99,
            owner=User.objects.create_user("private_review_measurement_owner"),
            publication_status="private",
        )
        moderator = User.objects.create_user("measurement_moderator")
        moderator.user_permissions.add(
            Permission.objects.get(
                content_type=ContentType.objects.get_for_model(Collection),
                codename="can_moderate_collection",
            )
        )
        self.client.force_login(moderator)
        response = self.client.get(
            "/waste_collection/waste-atlas/api/biowaste-impurity/",
            {"country": "DE", "year": 2024, "scope": "review"},
        )
        self.assertEqual(response.status_code, 200)
        row = next(
            r for r in response.data if r["catchment_id"] == self.review_catchment.id
        )
        self.assertEqual(row["impurity_rate"], 8.5)

    # --- Historical-year archived visibility ---

    HISTORICAL_ENDPOINTS = (
        "collection_system",
        "catchment_geojson",
        "collection_orga_level",
    )

    def test_archived_visible_in_historical_maps_for_anonymous(self):
        """Previously-published (archived) collections show in historical maps."""
        for key in self.HISTORICAL_ENDPOINTS:
            response = self._get(key, year=2022)
            self.assertEqual(response.status_code, status.HTTP_200_OK, key)
            ids = self._catchment_ids(response)
            self.assertIn(self.archived_catchment.id, ids, key)

    def test_historical_maps_exclude_non_published(self):
        """Private/review/declined data must never leak into historical maps."""
        for key in self.HISTORICAL_ENDPOINTS:
            response = self._get(key, year=2022)
            self.assertEqual(response.status_code, status.HTTP_200_OK, key)
            ids = self._catchment_ids(response)
            self.assertNotIn(self.historical_private_catchment.id, ids, key)
            self.assertNotIn(self.historical_review_catchment.id, ids, key)
            self.assertNotIn(self.historical_declined_catchment.id, ids, key)

    def test_staff_sees_archived_in_historical_maps(self):
        staff = User.objects.create_user("staffhist", is_staff=True)
        self.client.force_login(staff)
        for key in self.HISTORICAL_ENDPOINTS:
            response = self._get(key, year=2022)
            self.assertEqual(response.status_code, status.HTTP_200_OK, key)
            ids = self._catchment_ids(response)
            self.assertIn(self.archived_catchment.id, ids, key)


class WasteAtlasTemporalCatchmentGeometryTests(APITestCase):
    """Atlas years select immutable boundary snapshots, not current geometry."""

    @staticmethod
    def _polygon(xmax):
        return f"MULTIPOLYGON(((0 0, 0 1, {xmax} 1, {xmax} 0, 0 0)))"

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        borders = GeoPolygon.objects.create(geom=cls._polygon(2))
        region = Region.objects.create(
            name="Mutable current region", country="DE", borders=borders
        )
        cls.catchment = CollectionCatchment.objects.create(
            name="Temporal atlas catchment", region=region
        )
        cls.old_revision = CatchmentRevision.objects.create(
            catchment=cls.catchment,
            name="Old atlas boundary",
            effective_from=date(2020, 1, 1),
            effective_to=date(2024, 1, 1),
            geom=cls._polygon(1),
            publication_status="published",
        )
        cls.current_revision = CatchmentRevision.objects.create(
            catchment=cls.catchment,
            name="Expanded atlas boundary",
            effective_from=date(2024, 1, 1),
            geom=cls._polygon(2),
            publication_status="published",
        )
        collector = Collector.objects.create(
            name="Temporal atlas collector", catchment=cls.catchment
        )
        for year in (2022, 2024):
            Collection.objects.create(
                name=f"Temporal collection {year}",
                catchment=cls.catchment,
                collector=collector,
                valid_from=date(year, 1, 1),
                publication_status="published",
            )

        removed_region = Region.objects.create(
            name="Removed region",
            country="DE",
            borders=GeoPolygon.objects.create(
                geom="MULTIPOLYGON(((3 0, 3 1, 4 1, 4 0, 3 0)))"
            ),
        )
        cls.removed_catchment = CollectionCatchment.objects.create(
            name="Removed catchment", region=removed_region
        )
        CatchmentRevision.objects.create(
            catchment=cls.removed_catchment,
            name="Removed boundary",
            geom=removed_region.geom,
            publication_status="published",
        )
        Collection.objects.create(
            name="Removed collection 2022",
            catchment=cls.removed_catchment,
            valid_from=date(2022, 1, 1),
            publication_status="published",
        )

        transfer_geom = "MULTIPOLYGON(((10 0, 10 1, 11 1, 11 0, 10 0)))"
        transfer_from_region = Region.objects.create(
            name="Transfer from region",
            country="DE",
            borders=GeoPolygon.objects.create(geom=transfer_geom),
        )
        cls.transfer_from = CollectionCatchment.objects.create(
            name="Transfer from", region=transfer_from_region
        )
        CatchmentRevision.objects.create(
            catchment=cls.transfer_from,
            name="Transfer from boundary",
            geom=transfer_geom,
            publication_status="published",
        )
        Collection.objects.create(
            name="Transfer source 2022",
            catchment=cls.transfer_from,
            valid_from=date(2022, 1, 1),
            publication_status="published",
        )

        transfer_to_region = Region.objects.create(
            name="Transfer to region",
            country="DE",
            borders=GeoPolygon.objects.create(geom=transfer_geom),
        )
        cls.transfer_to = CollectionCatchment.objects.create(
            name="Transfer to", region=transfer_to_region
        )
        CatchmentRevision.objects.create(
            catchment=cls.transfer_to,
            name="Transfer to boundary",
            geom=transfer_geom,
            publication_status="published",
        )
        Collection.objects.create(
            name="Transfer destination 2024",
            catchment=cls.transfer_to,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

    @staticmethod
    def _maximum_x(geometry):
        positions = []

        def collect(value):
            if value and isinstance(value[0], (int, float)):
                positions.append(value)
                return
            for child in value:
                collect(child)

        collect(geometry["coordinates"])
        return max(position[0] for position in positions)

    def _feature(self, action, year):
        response = self.client.get(
            f"/waste_collection/waste-atlas/api/catchment/{action}/",
            {"country": "DE", "year": year},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return next(
            feature
            for feature in response.data["features"]
            if feature["properties"]["catchment_id"] == self.catchment.pk
        )

    def test_collection_geometry_uses_revision_effective_in_selected_year(self):
        historical = self._feature("collection-geojson", 2022)
        current = self._feature("collection-geojson", 2024)

        self.assertEqual(self._maximum_x(historical["geometry"]), 1)
        self.assertEqual(self._maximum_x(current["geometry"]), 2)
        self.assertEqual(
            historical["properties"]["catchment_revision_id"], self.old_revision.pk
        )
        self.assertEqual(
            current["properties"]["catchment_revision_id"],
            self.current_revision.pk,
        )

    def test_collector_geometry_uses_revision_effective_in_selected_year(self):
        historical = self._feature("collector-geojson", 2022)
        current = self._feature("collector-geojson", 2024)

        self.assertEqual(self._maximum_x(historical["geometry"]), 1)
        self.assertEqual(self._maximum_x(current["geometry"]), 2)

    def _change_features(self, action="collection-change-geojson"):
        response = self.client.get(
            f"/waste_collection/waste-atlas/api/catchment/{action}/",
            {"country": "DE", "from_year": 2022, "to_year": 2024},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["features"]

    def test_change_geometry_rejects_large_unbounded_requests(self):
        with patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 0):
            response = self.client.get(
                "/waste_collection/waste-atlas/api/catchment/"
                "collection-change-geojson/",
                {"from_year": 2022, "to_year": 2024},
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_collector_change_geometry_rejects_large_unbounded_requests(self):
        with patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 0):
            response = self.client.get(
                "/waste_collection/waste-atlas/api/catchment/collector-change-geojson/",
                {"from_year": 2022, "to_year": 2024},
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_change_geometry_splits_stable_and_added_territory(self):
        features = self._change_features()
        related = [
            feature
            for feature in features
            if feature["properties"].get("from_catchment_id") == self.catchment.pk
            or feature["properties"].get("to_catchment_id") == self.catchment.pk
        ]

        by_change = {
            feature["properties"]["spatial_change"]: feature for feature in related
        }
        self.assertEqual(set(by_change), {"stable", "added"})
        self.assertAlmostEqual(by_change["stable"]["properties"]["area"], 1.0)
        self.assertAlmostEqual(by_change["added"]["properties"]["area"], 1.0)
        self.assertEqual(
            by_change["stable"]["properties"]["catchment_name"],
            "Temporal atlas catchment",
        )

    def test_change_geometry_includes_removed_territory(self):
        feature = next(
            feature
            for feature in self._change_features()
            if feature["properties"].get("from_catchment_id")
            == self.removed_catchment.pk
        )

        self.assertEqual(feature["properties"]["spatial_change"], "removed")
        self.assertIsNone(feature["properties"]["to_catchment_id"])

    def test_change_geometry_classifies_transfer_between_catchments(self):
        feature = next(
            feature
            for feature in self._change_features()
            if feature["properties"].get("from_catchment_id") == self.transfer_from.pk
            and feature["properties"].get("to_catchment_id") == self.transfer_to.pk
        )

        self.assertEqual(feature["properties"]["spatial_change"], "transferred")

    def test_collector_change_geometry_uses_temporal_revisions(self):
        features = self._change_features("collector-change-geojson")
        changes = {
            feature["properties"]["spatial_change"]
            for feature in features
            if feature["properties"].get("from_catchment_id") == self.catchment.pk
            or feature["properties"].get("to_catchment_id") == self.catchment.pk
        }

        self.assertEqual(changes, {"stable", "added"})

    def test_revision_geometry_does_not_depend_on_mutable_legacy_borders(self):
        region = Region.objects.create(name="Revision-only region", country="DE")
        catchment = CollectionCatchment.objects.create(
            name="Revision-only catchment", region=region
        )
        revision = CatchmentRevision.objects.create(
            catchment=catchment,
            name="Authoritative direct geometry",
            effective_from=date(2024, 1, 1),
            geom=self._polygon(1),
            publication_status="published",
        )
        Collection.objects.create(
            name="Revision-only collection",
            catchment=catchment,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )

        response = self.client.get(
            "/waste_collection/waste-atlas/api/catchment/collection-geojson/",
            {"country": "DE", "year": 2024},
        )
        revision_only = next(
            item
            for item in response.data["features"]
            if item["properties"]["catchment_id"] == catchment.pk
        )

        self.assertEqual(
            revision_only["properties"]["catchment_revision_id"], revision.pk
        )

    def _catchment_without_any_geometry(self):
        region = Region.objects.create(name="Geometry-less region", country="DE")
        catchment = CollectionCatchment.objects.create(
            name="Geometry-less catchment", region=region
        )
        collector = Collector.objects.create(
            name="Geometry-less collector", catchment=catchment
        )
        Collection.objects.create(
            name="Geometry-less collection",
            catchment=catchment,
            collector=collector,
            valid_from=date(2024, 1, 1),
            publication_status="published",
        )
        return catchment

    def test_catchments_without_any_boundary_are_left_out_of_the_map(self):
        catchment = self._catchment_without_any_geometry()

        for action in ("collection-geojson", "collector-geojson"):
            with self.subTest(action=action):
                response = self.client.get(
                    f"/waste_collection/waste-atlas/api/catchment/{action}/",
                    {"country": "DE", "year": 2024},
                )

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                served = {
                    feature["properties"]["catchment_id"]
                    for feature in response.data["features"]
                }
                self.assertNotIn(catchment.pk, served)

    def test_identical_change_overlay_requests_are_computed_once(self):
        caches[getattr(settings, "GEOJSON_CACHE", "default")].clear()
        with patch(
            "sources.waste_collection.waste_atlas.viewsets._build_change_geometry",
            wraps=atlas_viewsets._build_change_geometry,
        ) as build:
            first = self._change_features()
            second = self._change_features()

        self.assertEqual(build.call_count, 1)
        self.assertEqual(first, second)

    def test_change_overlay_resolves_the_simplify_tolerance_once(self):
        caches[getattr(settings, "GEOJSON_CACHE", "default")].clear()

        with CaptureQueriesContext(connection) as queries:
            features = self._change_features()

        settings_queries = [
            query
            for query in queries.captured_queries
            if "wasteatlasrenderingsettings" in query["sql"].lower()
        ]
        self.assertGreater(len(features), 1)
        self.assertLessEqual(len(settings_queries), 2)

    def test_change_overlay_actions_are_rate_limited_for_anonymous_clients(self):
        for action in ("collection_change_geojson", "collector_change_geojson"):
            with self.subTest(action=action):
                viewset = atlas_viewsets.CatchmentViewSet()
                viewset.action = action

                throttles = [type(throttle) for throttle in viewset.get_throttles()]

                # The subnet throttle only buckets anonymous clients, so the
                # shared atlas scope must stay for authenticated ones.
                self.assertIn(GeoJSONAnonThrottle, throttles)
                self.assertTrue(
                    any(
                        issubclass(throttle, ScopedRateThrottle)
                        for throttle in throttles
                    )
                )

    def test_all_geojson_actions_get_the_subnet_anon_throttle(self):
        """Every atlas geometry endpoint shares the maps GeoJSON policy: a
        distributed crawler rotating through one subnet must not bypass the
        per-IP atlas scope."""
        cases = {
            atlas_viewsets.CatchmentViewSet: (
                "geojson",
                "collection_geojson",
                "collector_geojson",
                "collection_change_geojson",
                "collector_change_geojson",
                "abfallatlas_2022_geojson",
            ),
            atlas_viewsets.ResidualCollectionAmountViewSet: ("acpv_outline_geojson",),
            atlas_viewsets.BiowasteCollectionAmountViewSet: ("acpv_outline_geojson",),
        }
        for viewset_class, actions in cases.items():
            for action in actions:
                with self.subTest(viewset=viewset_class.__name__, action=action):
                    viewset = viewset_class()
                    viewset.action = action

                    throttles = [type(throttle) for throttle in viewset.get_throttles()]

                    self.assertIn(GeoJSONAnonThrottle, throttles)
                    self.assertTrue(
                        any(
                            issubclass(throttle, ScopedRateThrottle)
                            for throttle in throttles
                        )
                    )

    def test_every_geojson_route_is_in_the_geojson_action_set(self):
        """Every routed geojson action must be covered by _GEOJSON_ACTIONS."""
        for obj in vars(atlas_viewsets).values():
            if not (
                isinstance(obj, type)
                and issubclass(obj, atlas_viewsets.GeoJSONAnonThrottleMixin)
                and hasattr(obj, "get_extra_actions")
            ):
                continue
            for action in obj.get_extra_actions():
                url_path = getattr(action, "url_path", None) or action.__name__
                if not url_path.endswith("geojson"):
                    continue
                with self.subTest(viewset=obj.__name__, action=action.__name__):
                    self.assertIn(action.__name__, atlas_viewsets._GEOJSON_ACTIONS)

    def test_non_geojson_action_keeps_the_plain_atlas_scope(self):
        viewset = atlas_viewsets.ResidualCollectionAmountViewSet()
        viewset.action = "list"

        throttles = [type(throttle) for throttle in viewset.get_throttles()]

        self.assertNotIn(GeoJSONAnonThrottle, throttles)


class WasteAtlasChangeOverlayPrecisionTests(APITestCase):
    """Change overlays compare boundaries at source precision."""

    @staticmethod
    def _shared_border():
        """A shared border whose wiggle is coarser than the atlas simplify tolerance.

        Simplifying each catchment on its own drops different vertices of this
        chain, which moves the two copies of the same border apart.
        """
        steps = 60
        return [
            (1 + 0.0015 * math.sin(3 * step / steps * math.pi), step / steps)
            for step in range(steps + 1)
        ]

    @classmethod
    def _multipolygon(cls, ring):
        closed = [*ring, ring[0]]
        coordinates = ", ".join(f"{x:.8f} {y:.8f}" for x, y in closed)
        return f"MULTIPOLYGON((({coordinates})))"

    @classmethod
    def _catchment(cls, name, ring):
        region = Region.objects.create(
            name=f"{name} region",
            country="DE",
            borders=GeoPolygon.objects.create(geom=cls._multipolygon(ring)),
        )
        catchment = CollectionCatchment.objects.create(name=name, region=region)
        CatchmentRevision.objects.create(
            catchment=catchment,
            name=f"{name} boundary",
            geom=cls._multipolygon(ring),
            publication_status="published",
        )
        for year in (2022, 2024):
            Collection.objects.create(
                name=f"{name} collection {year}",
                catchment=catchment,
                valid_from=date(year, 1, 1),
                publication_status="published",
            )
        return catchment

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        border = cls._shared_border()
        cls.west = cls._catchment("Western neighbour", [*border, (0, 1), (0, 0)])
        cls.east = cls._catchment(
            "Eastern neighbour", [*reversed(border), (3, 0), (3, 1)]
        )

    def _features(self):
        caches[getattr(settings, "GEOJSON_CACHE", "default")].clear()
        response = self.client.get(
            "/waste_collection/waste-atlas/api/catchment/collection-change-geojson/",
            {"country": "DE", "from_year": 2022, "to_year": 2024},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["features"]

    def test_unchanged_neighbours_do_not_produce_transferred_slivers(self):
        changes = {
            feature["properties"]["spatial_change"] for feature in self._features()
        }

        self.assertEqual(changes, {"stable"})

    def test_unchanged_neighbours_stay_whole(self):
        stable = {
            feature["properties"]["from_catchment_id"]: feature["properties"]["area"]
            for feature in self._features()
            if feature["properties"]["spatial_change"] == "stable"
        }

        self.assertAlmostEqual(stable[self.west.pk], 1.0, places=3)
        self.assertAlmostEqual(stable[self.east.pk], 2.0, places=3)


class WasteAtlasChangeOverlayBorderNoiseTests(APITestCase):
    """Overlays only report fragments a map at atlas resolution can show.

    Neighbouring catchments carry boundaries from different sources, so their
    shared border overlaps by digitisation noise.  Intersecting them yields
    hairline slivers and non-areal touch fragments that are not reassignments.
    """

    @staticmethod
    def _multipolygon(ring):
        closed = [*ring, ring[0]]
        coordinates = ", ".join(f"{x:.8f} {y:.8f}" for x, y in closed)
        return f"MULTIPOLYGON((({coordinates})))"

    @classmethod
    def _catchment(cls, name, ring):
        region = Region.objects.create(
            name=f"{name} region",
            country="DE",
            borders=GeoPolygon.objects.create(geom=cls._multipolygon(ring)),
        )
        catchment = CollectionCatchment.objects.create(name=name, region=region)
        CatchmentRevision.objects.create(
            catchment=catchment,
            name=f"{name} boundary",
            geom=cls._multipolygon(ring),
            publication_status="published",
        )
        for year in (2022, 2024):
            Collection.objects.create(
                name=f"{name} collection {year}",
                catchment=catchment,
                valid_from=date(year, 1, 1),
                publication_status="published",
            )
        return catchment

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        noise = 0.00002
        # Neighbours meeting at x = 1, where the eastern boundary reaches a hair
        # across the border and a spike touches the western one in a point.
        cls.west = cls._catchment("Western neighbour", [(0, 0), (1, 0), (1, 1), (0, 1)])
        cls.east = cls._catchment(
            "Eastern neighbour",
            [
                (1 - noise, 0),
                (3, 0),
                (3, 1),
                (1 - noise, 1),
                (1 - noise, 0.75),
                (1, 0.5),
                (1 - noise, 0.25),
            ],
        )

    def _features(self):
        caches[getattr(settings, "GEOJSON_CACHE", "default")].clear()
        response = self.client.get(
            "/waste_collection/waste-atlas/api/catchment/collection-change-geojson/",
            {"country": "DE", "from_year": 2022, "to_year": 2024},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["features"]

    def test_border_noise_is_not_reported_as_a_reassignment(self):
        changes = Counter(
            feature["properties"]["spatial_change"] for feature in self._features()
        )

        self.assertEqual(changes["transferred"], 0)
        self.assertEqual(changes["stable"], 2)

    def test_every_served_fragment_is_a_drawable_polygon(self):
        for feature in self._features():
            with self.subTest(feature=feature["properties"]["change_feature_id"]):
                geometry = GEOSGeometry(json.dumps(feature["geometry"]))

                self.assertIn(geometry.geom_type, ("Polygon", "MultiPolygon"))
                self.assertTrue(geometry.valid)
                self.assertGreater(geometry.area, 0)


class WasteAtlasChangeOverlappingCatchmentTests(APITestCase):
    """Areas two catchments already shared did not change hands."""

    @staticmethod
    def _multipolygon(ring):
        closed = [*ring, ring[0]]
        coordinates = ", ".join(f"{x:.8f} {y:.8f}" for x, y in closed)
        return f"MULTIPOLYGON((({coordinates})))"

    @classmethod
    def _catchment(cls, name, ring, years):
        region = Region.objects.create(
            name=f"{name} region",
            country="DE",
            borders=GeoPolygon.objects.create(geom=cls._multipolygon(ring)),
        )
        catchment = CollectionCatchment.objects.create(name=name, region=region)
        CatchmentRevision.objects.create(
            catchment=catchment,
            name=f"{name} boundary",
            geom=cls._multipolygon(ring),
            publication_status="published",
        )
        for year in years:
            Collection.objects.create(
                name=f"{name} collection {year}",
                catchment=catchment,
                valid_from=date(year, 1, 1),
                publication_status="published",
            )
        return catchment

    @classmethod
    def setUpTestData(cls):
        ensure_test_default_owner()
        # The county boundary reaches into the municipality, so both catchments
        # claim the same strip in both years.
        cls.county = cls._catchment(
            "County", [(0, 0), (1.5, 0), (1.5, 1), (0, 1)], (2022, 2024)
        )
        cls.municipality = cls._catchment(
            "Municipality", [(1, 0), (3, 0), (3, 1), (1, 1)], (2022, 2024)
        )
        # A joint association takes over a third municipality in 2024.
        cls.joined = cls._catchment(
            "Joined municipality", [(4, 0), (5, 0), (5, 1), (4, 1)], (2022,)
        )
        cls.association = cls._catchment(
            "Association", [(4, 0), (5.1, 0), (5.1, 1), (4, 1)], (2024,)
        )
        # The new association's boundary also reaches into a neighbour that
        # keeps collecting on its own.
        cls.neighbour = cls._catchment(
            "Untouched neighbour", [(5, 0), (6, 0), (6, 1), (5, 1)], (2022, 2024)
        )
        # A county whose boundary always covered the municipality it absorbed.
        cls.absorbed = cls._catchment(
            "Absorbed municipality", [(6, 0), (7, 0), (7, 1), (6, 1)], (2022,)
        )
        cls.absorbing = cls._catchment(
            "Absorbing county", [(6, 0), (8, 0), (8, 1), (6, 1)], (2022, 2024)
        )

    def _transferred(self):
        caches[getattr(settings, "GEOJSON_CACHE", "default")].clear()
        response = self.client.get(
            "/waste_collection/waste-atlas/api/catchment/collection-change-geojson/",
            {"country": "DE", "from_year": 2022, "to_year": 2024},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [
            feature["properties"]
            for feature in response.data["features"]
            if feature["properties"]["spatial_change"] == "transferred"
        ]

    def test_areas_shared_in_both_years_are_not_transferred(self):
        pairs = {
            (properties["from_catchment_id"], properties["to_catchment_id"])
            for properties in self._transferred()
        }

        self.assertNotIn((self.county.pk, self.municipality.pk), pairs)
        self.assertNotIn((self.municipality.pk, self.county.pk), pairs)

    def test_a_real_takeover_stays_transferred(self):
        transferred = {
            (
                properties["from_catchment_id"],
                properties["to_catchment_id"],
            ): properties["area"]
            for properties in self._transferred()
        }

        self.assertAlmostEqual(
            transferred[(self.joined.pk, self.association.pk)], 1.0, places=3
        )

    def test_a_new_catchment_reaching_into_a_neighbour_takes_nothing(self):
        pairs = {
            (properties["from_catchment_id"], properties["to_catchment_id"])
            for properties in self._transferred()
        }

        self.assertNotIn((self.neighbour.pk, self.association.pk), pairs)

    def test_a_dissolved_catchment_hands_its_area_over(self):
        transferred = {
            (
                properties["from_catchment_id"],
                properties["to_catchment_id"],
            ): properties["area"]
            for properties in self._transferred()
        }

        self.assertAlmostEqual(
            transferred[(self.absorbed.pk, self.absorbing.pk)], 1.0, places=3
        )


class WasteAtlasDrawableChangeGeometryTests(SimpleTestCase):
    """Only the parts of an overlay fragment a map can draw are kept."""

    tolerance = 0.001

    def _drawable(self, wkt):
        return atlas_viewsets._drawable_change_geometry(
            GEOSGeometry(wkt), self.tolerance
        )

    def test_hairline_slivers_beside_a_real_area_are_dropped(self):
        drawable = self._drawable(
            "MULTIPOLYGON("
            "((0 0, 0.05 0, 0.05 0.05, 0 0.05, 0 0)),"
            "((1 0, 1.00002 0, 1.00002 1, 1 1, 1 0))"
            ")"
        )

        self.assertEqual(drawable.geom_type, "Polygon")
        self.assertAlmostEqual(drawable.area, 0.0025, places=6)

    def test_fragments_without_any_area_are_dropped(self):
        self.assertIsNone(
            self._drawable("GEOMETRYCOLLECTION(POINT(1 1), LINESTRING(1 1, 2 2))")
        )

    def test_holes_narrower_than_the_resolution_are_dropped(self):
        drawable = self._drawable(
            "POLYGON((0 0, 1 0, 1 1, 0 1, 0 0),"
            "(0.5 0.1, 0.50002 0.1, 0.50002 0.9, 0.5 0.9, 0.5 0.1))"
        )

        self.assertEqual(len(drawable.coords), 1)


class WasteAtlasChangeYearParsingTests(APITestCase):
    """Overlay years are bounded so anonymous clients cannot walk the cache."""

    def _years(self, params):
        return atlas_viewsets._parse_change_years(
            Request(APIRequestFactory().get("/", params))
        )

    def test_out_of_range_years_are_clamped_to_the_atlas_range(self):
        self.assertEqual(
            self._years({"from_year": 1900, "to_year": 3000}),
            (atlas_params.MIN_ATLAS_YEAR, atlas_params.MAX_ATLAS_YEAR),
        )

    def test_supported_years_pass_through(self):
        self.assertEqual(
            self._years({"from_year": 2022, "to_year": 2023}), (2022, 2023)
        )

    def test_unparsable_years_fall_back_to_the_defaults(self):
        self.assertEqual(self._years({"from_year": "n/a"}), (2023, 2024))
