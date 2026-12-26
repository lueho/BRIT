import json
from unittest.mock import patch

from django.contrib.gis.geos import Point
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from maps.models import GeoDataset
from maps.signals import get_geojson_cache
from maps.tests.test_import_geodataset_points import PointBundleTestCase
from sources.roadside_trees.models import HamburgRoadsideTrees


@override_settings(GEOJSON_CACHE="default")
class PublishedRoadsideTreeTests(PointBundleTestCase):
    def setUp(self):
        super().setUp()
        get_geojson_cache().clear()
        self.addCleanup(get_geojson_cache().clear)
        self.manifest["name"] = "Roadside Trees"
        self.manifest["sources"]["first"]["slug"] = "de-roadside-trees-first"

    def test_map_and_credits_follow_publication_and_reject_stale_layers(self):
        url = reverse("roadside-tree-map")
        self.assertContains(self.client.get(reverse("maps-explorer")), f'href="{url}"')
        self.assertContains(
            self.client.get(url), "No published roadside-tree inventories"
        )
        first, second = self.import_pair()
        notice = "© Regional survey office, data changed"
        GeoDataset.objects.update(display_attribution=notice)
        GeoDataset.objects.filter(pk=second.pk).update(publication_status="private")
        self.client.force_login(self.owner)
        page = self.client.get(url)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertContains(page, first.name)
        self.assertContains(page, first.get_map_url())
        self.assertContains(page, first.get_credits_url())
        self.assertContains(page, notice, count=1)
        self.assertContains(page, 'id="coverage-browse"')
        self.assertContains(page, 'for="coverage-location"')
        self.assertContains(page, 'id="coverage-location"')
        self.assertNotContains(page, second.name)
        self.assertNotContains(page, second.get_credits_url())
        self.assertNotContains(page, "features.geojson")
        coverage = page.context["map_config"]["coverageUrl"]
        with CaptureQueriesContext(connection) as queries:
            check = self.client.head(coverage)
        self.assertEqual(check.status_code, 200)
        self.assertIn("no-store", check["Cache-Control"])
        self.assertFalse(any("ST_X(" in q["sql"] for q in queries))
        self.assertIn(url + "#inventories", check["Link"])
        self.assertEqual(self.client.get(coverage).json()["cells"], [[1010, 5320, 1]])
        GeoDataset.objects.filter(pk=second.pk).update(publication_status="published")
        self.assertEqual(self.client.get(coverage).status_code, 409)
        self.assertEqual(self.client.head(coverage).status_code, 409)
        updated = self.client.get(url)
        self.assertContains(updated, second.name)
        self.assertContains(updated, notice, count=1)
        current = updated.context["map_config"]["coverageUrl"]
        self.assertEqual(self.client.get(current).json()["cells"], [[1010, 5320, 2]])
        GeoDataset.objects.filter(pk=first.pk).update(display_attribution="New notice")
        self.assertEqual(self.client.get(current).status_code, 409)

    def test_record_detail_uses_public_popup_fields_and_rechecks_membership(self):
        self.run_import()
        dataset = GeoDataset.objects.get()
        GeoDataset.objects.update(publication_status="published")
        url = reverse("roadside-tree-coverage")
        query = {"record": f"{dataset.pk}:1"}
        response = self.client.get(url, query)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json()["properties"], {"title": "Oak"})
        self.assertEqual(response.json()["inventory"], dataset.name)
        self.assertEqual(
            response.json()["detailsUrl"],
            reverse("geodataset-feature-detail", args=[dataset.pk, 1]),
        )
        self.assertNotContains(response, "private")
        self.assertEqual(self.client.get(url, {"record": "invalid"}).status_code, 400)
        self.assertEqual(
            self.client.get(url, {"record": f"{dataset.pk}:2"}).status_code, 404
        )
        self.client.force_login(self.owner)
        GeoDataset.objects.update(publication_status="private")
        self.assertEqual(self.client.get(url, query).status_code, 404)

    def test_only_public_inventories_contribute_even_for_owner(self):
        self.add_source("second")
        self.add_source("park")
        self.manifest["sources"]["second"]["slug"] = "de-roadside-trees-second"
        self.manifest["collection"] = {
            "region": "XY",
            "name": "Combined",
            "members": ["first", "second"],
            "description": "Two surveys",
        }
        self.run_import()
        first = GeoDataset.objects.get(
            external_snapshot__import_run__source__slug="de-roadside-trees-first"
        )
        # A collection is a copy of its members and the park is an unrelated
        # point bundle, even though its display name starts with Roadside Trees.
        GeoDataset.objects.exclude(pk=first.pk).update(publication_status="published")
        GeoDataset.objects.filter(pk=first.pk).update(publish=True)
        url = reverse("roadside-tree-coverage")
        response = self.client.get(url)
        self.assertEqual(response.json(), {"scale": 100, "cells": [[1010, 5320, 1]]})
        self.assertIn("no-store", response["Cache-Control"])
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(url).json(), response.json())
        GeoDataset.objects.filter(pk=first.pk).update(publication_status="published")
        self.assertEqual(self.client.get(url).json()["cells"], [[1010, 5320, 2]])
        for status in ("review", "archived", "private"):
            with self.subTest(status=status):
                GeoDataset.objects.filter(pk=first.pk).update(publication_status=status)
                self.assertEqual(self.client.get(url).json(), response.json())

    def test_legacy_hamburg_is_counted_once_and_only_while_public(self):
        legacy = GeoDataset.objects.create(
            name="Roadside Trees",
            model_name="HamburgRoadsideTrees",
            region=self.region,
            owner=self.owner,
            publication_status="published",
        )
        tree = HamburgRoadsideTrees.objects.create(
            geom=Point(9.951, 53.551, srid=4326), art_latein="Acer", strasse="Deich"
        )
        HamburgRoadsideTrees.objects.create(geom=None)
        self.manifest["sources"]["first"]["slug"] = "de-roadside-trees-hamburg"
        self.run_import()
        url = reverse("roadside-tree-coverage")
        page = self.client.get(reverse("roadside-tree-map"))
        coverage = page.context["map_config"]["coverageUrl"]
        self.assertEqual(self.client.get(coverage).json()["cells"], [[995, 5355, 1]])
        query = {"record": f"{legacy.pk}:{tree.pk}"}
        record = self.client.get(url, query).json()
        self.assertEqual(record["properties"]["art_latein"], "Acer")
        self.assertEqual(record["detailsUrl"], legacy.get_absolute_url())
        HamburgRoadsideTrees.objects.create(geom=Point(9.952, 53.552, srid=4326))
        self.assertEqual(self.client.head(coverage).status_code, 409)
        self.assertEqual(self.client.get(url).json()["cells"], [[995, 5355, 2]])
        imported = GeoDataset.objects.exclude(pk=legacy.pk)
        imported.update(publication_status="published")
        self.assertEqual(self.client.get(url).json()["cells"], [[1010, 5320, 1]])
        self.assertEqual(self.client.get(url, query).status_code, 404)
        GeoDataset.objects.update(publication_status="private")
        self.assertEqual(self.client.get(url).json()["cells"], [])

    def import_pair(self):
        self.add_source("second")
        self.manifest["sources"]["second"]["slug"] = "de-roadside-trees-second"
        self.run_import()
        GeoDataset.objects.update(publication_status="published")
        return list(
            GeoDataset.objects.select_related("runtime_configuration").order_by("pk")
        )

    def test_overview_batches_cache_misses_and_reuses_immutable_grids(self):
        first, second = self.import_pair()
        url = reverse("roadside-tree-coverage")
        cache = get_geojson_cache()
        with (
            patch.object(cache, "set_many", wraps=cache.set_many) as write,
            CaptureQueriesContext(connection) as queries,
        ):
            self.assertEqual(self.client.get(url).json()["cells"], [[1010, 5320, 2]])
        # Django Debug Toolbar serializes cache hits as JSON on warm requests.
        json.dumps(write.call_args.args[0])
        grids = [q["sql"] for q in queries if "ST_X(" in q["sql"]]
        self.assertEqual(len(grids), 1)
        for dataset in [first, second]:
            self.assertIn(dataset.runtime_configuration.relation_name, grids[0])
        GeoDataset.objects.filter(pk=first.pk).update(publication_status="private")
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(url).json()["cells"], [[1010, 5320, 1]])
        self.assertFalse(any("ST_X(" in q["sql"] for q in queries))

    def test_viewports_share_one_limit_and_keep_dataset_local_record_ids(self):
        first, second = self.import_pair()
        url = reverse("roadside-tree-coverage")
        local = {"bbox": "10.09,53.19,10.11,53.21"}
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, local)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertCountEqual(
            response.json()["points"],
            [[10.1, 53.2, 1, first.pk], [10.1, 53.2, 1, second.pk]],
        )
        points = [q["sql"] for q in queries if "ST_X(" in q["sql"]]
        self.assertEqual(len(points), 1)
        self.assertIn("&& ST_MakeEnvelope", points[0])
        self.assertIn("LIMIT 5001", points[0])
        with patch("maps.point_coverage.MAX_VIEWPORT_POINTS", 1):
            self.assertEqual(
                self.client.get(url, local).json(),
                {"scale": 1000, "cells": [[10100, 53200, 2]]},
            )
        GeoDataset.objects.filter(pk=first.pk).update(
            description="Publication on hold."
        )
        self.assertEqual(
            self.client.get(url, local).json(), {"points": [[10.1, 53.2, 1, second.pk]]}
        )
        self.assertEqual(
            self.client.get(url, {"bbox": "9,53,9.1,53.1"}).json(), {"points": []}
        )
        self.assertEqual(self.client.get(url, {"bbox": "5,47,16,56"}).status_code, 400)
        GeoDataset.objects.update(publication_status="private")
        self.assertEqual(self.client.get(url, local).json(), {"points": []})
        self.assertEqual(self.client.get(url, {"bbox": "nan,0,1,2"}).status_code, 400)

    def test_warm_viewport_skips_distant_relations_and_tolerates_cache_loss(self):
        self.add_source("distant", longitude=13.4)
        self.manifest["sources"]["distant"]["slug"] = "de-roadside-trees-distant"
        self.run_import()
        GeoDataset.objects.update(publication_status="published")
        distant, first = GeoDataset.objects.order_by("name")
        url = reverse("roadside-tree-coverage")
        self.assertEqual(len(self.client.get(url).json()["cells"]), 2)
        query = {"bbox": "10.10,53.2,10.11,53.21"}
        expected = {"points": [[10.1, 53.2, 1, first.pk]]}
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(url, query).json(), expected)
        (points,) = [q["sql"] for q in queries if "ST_X(" in q["sql"]]
        self.assertIn(first.runtime_configuration.relation_name, points)
        self.assertNotIn(distant.runtime_configuration.relation_name, points)
        with CaptureQueriesContext(connection) as queries:
            empty = self.client.get(url, {"bbox": "9,53.2,9.01,53.21"})
        self.assertEqual(empty.json(), {"points": []})
        self.assertFalse(any("ST_X(" in q["sql"] for q in queries))
        get_geojson_cache().clear()
        self.assertEqual(self.client.get(url, query).json(), expected)
