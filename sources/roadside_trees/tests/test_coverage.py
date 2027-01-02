import json
from unittest.mock import patch

from django.contrib.gis.geos import Point
from django.db import connection
from django.db.utils import OperationalError
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from maps.models import GeoDataset
from maps.signals import get_geojson_cache
from maps.tests.test_import_geodataset_points import PointBundleTestCase
from sources.roadside_trees import coverage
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
        explorer = self.client.get(reverse("maps-explorer"))
        self.assertContains(explorer, f'href="{url}"')
        self.assertContains(explorer, "Explore published datasets")
        self.assertContains(self.client.get(url), "No published roadside-tree datasets")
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
        self.assertContains(page, 'id="datasets"')
        self.assertContains(page, "Published datasets (1)")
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
        self.assertIn(url + "#datasets", check["Link"])
        self.assertEqual(self.client.get(coverage).json()["cells"], [[1010, 5320, 1]])
        GeoDataset.objects.filter(pk=second.pk).update(publication_status="published")
        stale = self.client.get(coverage)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"], "Published datasets changed.")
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
        self.assertEqual(response.json()["dataset"], dataset.name)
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

    def test_only_public_datasets_contribute_even_for_owner(self):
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

    def import_filterable_trees(self):
        # Keep the sample bundle's row shape, using real roadside-tree columns.
        self.manifest["label_field"] = "scientific_name"
        self.manifest["columns"] = {
            {"title": "scientific_name", "width": "height_m"}.get(key, key): spec
            for key, spec in self.manifest["columns"].items()
        }
        self.manifest["columns"]["scientific_name"]["search"] = True
        for key, name in [("first", "Tilia cordata"), ("second", "Quercus robur")]:
            self.add_source(key, name=name)
            self.manifest["sources"][key]["slug"] = f"de-roadside-trees-{key}"
        self.run_import()
        GeoDataset.objects.update(publication_status="published")
        return GeoDataset.objects.order_by("name")

    def test_filters_apply_to_overviews_dense_cells_points_and_record_links(self):
        first, second = self.import_filterable_trees()
        url = reverse("roadside-tree-coverage")
        filters = {"tree": "cORData", "height_min": "4.5", "height_max": "5"}
        self.assertEqual(self.client.get(url).json()["cells"], [[1010, 5320, 2]])
        self.assertEqual(
            self.client.get(url, filters).json()["cells"], [[1010, 5320, 1]]
        )
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(
                self.client.get(url, filters).json()["cells"], [[1010, 5320, 1]]
            )
        self.assertFalse(any("ST_X(" in q["sql"] for q in queries))
        local = {**filters, "bbox": "10.09,53.19,10.11,53.21"}
        self.assertEqual(
            self.client.get(url, local).json()["points"], [[10.1, 53.2, 1, first.pk]]
        )
        with patch("maps.point_coverage.MAX_VIEWPORT_POINTS", 0):
            self.assertEqual(
                self.client.get(url, local).json()["cells"], [[10100, 53200, 1]]
            )
        for dataset, status in [(first, 200), (second, 404)]:
            response = self.client.get(url, {**filters, "record": f"{dataset.pk}:1"})
            self.assertEqual(response.status_code, status)
        self.assertEqual(
            self.client.get(url, {"dataset": second.pk, **filters}).json()["cells"],
            [],
        )
        self.assertEqual(self.client.get(url, {"height_min": 6}).json()["cells"], [])
        self.assertEqual(self.client.get(url).json()["cells"], [[1010, 5320, 2]])

    def test_filtered_overviews_run_one_at_a_time_under_a_statement_timeout(self):
        self.import_filterable_trees()
        url = reverse("roadside-tree-coverage")
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(url).json()["cells"], [[1010, 5320, 2]])
        self.assertFalse(any("statement_timeout" in q["sql"] for q in queries))
        for filters, count in (({"tree": "cordata"}, 1), ({"height_min": "4.5"}, 2)):
            with (
                self.subTest(filters=filters),
                CaptureQueriesContext(connection) as queries,
            ):
                response = self.client.get(url, filters)
                self.assertEqual(response.json()["cells"], [[1010, 5320, count]])
                sql = [q["sql"] for q in queries]
                (timeout,) = [i for i, q in enumerate(sql) if "set_config(" in q]
                (grid,) = [i for i, q in enumerate(sql) if "ST_X(" in q]
                self.assertLess(timeout, grid)
                self.assertIsNone(get_geojson_cache().get(coverage.FILTERED_GRID_LOCK))

        get_geojson_cache().add(coverage.FILTERED_GRID_LOCK, "other request")
        for filters in ({"tree": "robur"}, {"height_max": "4"}):
            with (
                self.subTest(filters=filters),
                self.assertNoLogs("django.request", level="ERROR"),
                self.assertLogs("sources.roadside_trees.views", "WARNING") as logs,
                CaptureQueriesContext(connection) as queries,
            ):
                response = self.client.get(url, filters)
                self.assertIn("Another search is running", logs.output[0])
                self.assertEqual(response.status_code, 503)
                self.assertIn("Retry-After", response)
                self.assertFalse(any("ST_X(" in q["sql"] for q in queries))
        self.assertEqual(
            get_geojson_cache().get(coverage.FILTERED_GRID_LOCK), "other request"
        )
        # Cached searches, local viewports and the overview need no full scan.
        cached = self.client.get(url, {"tree": "cordata"})
        self.assertEqual(cached.json()["cells"], [[1010, 5320, 1]])
        local = {"tree": "robur", "bbox": "10.09,53.19,10.11,53.21"}
        self.assertEqual(len(self.client.get(url, local).json()["points"]), 1)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_filtered_overview_timeout_returns_503_and_releases_the_lock(self):
        self.import_filterable_trees()
        url = reverse("roadside-tree-coverage")

        def slow_grid(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(1)")

        with (
            self.assertLogs("sources.roadside_trees.views", "WARNING") as logs,
            patch.object(coverage, "FILTERED_GRID_TIMEOUT_MS", 50),
            patch.object(coverage, "point_grid", side_effect=slow_grid),
        ):
            response = self.client.get(url, {"tree": "cordata"})
        self.assertIn("too many records", logs.output[0])
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(get_geojson_cache().get(coverage.FILTERED_GRID_LOCK))
        with (
            self.assertLogs("django.request", level="ERROR") as logs,
            patch.object(coverage, "point_grid", side_effect=OperationalError),
            self.assertRaises(OperationalError),
        ):
            self.client.get(url, {"tree": "cordata"})
        self.assertIn("Internal Server Error", logs.output[0])
        self.assertIsNone(get_geojson_cache().get(coverage.FILTERED_GRID_LOCK))
        # The timeout ends with the search; later queries use the default.
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], "0")
        self.assertEqual(
            self.client.get(url, {"tree": "cordata"}).json()["cells"],
            [[1010, 5320, 1]],
        )

    def test_shareable_map_filters_reflect_only_public_dataset_fields(self):
        first, second = self.import_filterable_trees()
        page = reverse("roadside-tree-map")
        query = {"dataset": first.pk, "tree": "Tilia", "height_min": "4.5"}
        response = self.client.get(page, query)
        self.assertContains(response, 'id="tree-filters"')
        self.assertContains(response, 'aria-controls="tree-filters"')
        self.assertContains(response, 'name="dataset"')
        self.assertContains(response, 'for="id_dataset">Dataset</label>')
        self.assertContains(response, 'data-filter-label="Dataset"')
        self.assertContains(response, "All published datasets")
        self.assertContains(response, 'name="tree"')
        self.assertContains(response, 'value="Tilia"')
        self.assertContains(response, 'aria-label="Height (m) min"')
        self.assertContains(response, 'aria-label="Height (m) max"')
        self.assertNotContains(response, 'name="planting_year_min"')
        self.assertNotContains(response, 'name="place"')
        self.assertContains(response, 'id="tree-active-filters"')
        self.assertContains(response, "Apply filters")
        self.assertContains(response, "Clear all")
        coverage = response.context["map_config"]["coverageUrl"]
        self.assertIn(f"dataset={first.pk}", coverage)
        self.assertEqual(self.client.get(coverage).json()["cells"], [[1010, 5320, 1]])
        GeoDataset.objects.filter(pk=first.pk).update(publication_status="private")
        self.client.force_login(self.owner)
        invalid = self.client.get(page, query)
        self.assertContains(invalid, "Check your filters")
        self.assertNotContains(invalid, first.name)
        self.assertNotContains(invalid, first.get_map_url())
        self.assertNotContains(invalid, "createPointCoverage(")
        second.column_policies.filter(column_name="height_m").update(
            is_filterable=False
        )
        remaining = self.client.get(page)
        self.assertNotContains(remaining, 'name="dataset"')
        self.assertNotContains(remaining, 'name="height_min"')
        self.assertContains(remaining, 'name="tree"')

    def test_legacy_links_preserve_dataset_selection_and_other_filters(self):
        first, second = self.import_filterable_trees()
        old = {"inventory": first.pk, "tree": "Quercus"}
        current = {"dataset": first.pk, "tree": "Quercus"}
        page = self.client.get(reverse("roadside-tree-map"), old)
        self.assertRedirects(page, reverse("roadside-tree-map", query=current))
        coverage = reverse("roadside-tree-coverage")
        self.assertEqual(self.client.get(coverage, old).json()["cells"], [])
        self.assertEqual(
            self.client.get(coverage, {**old, "dataset": second.pk}).json()["cells"],
            [[1010, 5320, 1]],
        )
        GeoDataset.objects.filter(pk=first.pk).update(publication_status="private")
        self.assertEqual(self.client.get(coverage, old).status_code, 400)

    def test_dataset_selection_limits_controls_and_validates_shared_links(self):
        first, second = self.import_filterable_trees()
        second.column_policies.filter(column_name="height_m").update(
            is_filterable=False
        )
        page = reverse("roadside-tree-map")
        coverage = reverse("roadside-tree-coverage")
        config = self.client.get(page).context["map_config"]
        self.assertEqual(
            config["datasetFilters"],
            {str(first.pk): ["tree", "height"], str(second.pk): ["tree"]},
        )
        query = {"dataset": second.pk, "height_min": "3"}
        self.assertContains(self.client.get(page, query), "Check your filters")
        self.assertEqual(self.client.get(coverage, query).status_code, 400)
        # Across datasets, records with no suitable field cannot match a range.
        self.assertEqual(
            self.client.get(coverage, {"height_min": "3"}).json()["cells"],
            [[1010, 5320, 1]],
        )

    def test_hamburg_has_location_and_measurements_but_no_height(self):
        GeoDataset.objects.create(
            name="Roadside Trees",
            model_name="HamburgRoadsideTrees",
            region=self.region,
            owner=self.owner,
            publication_status="published",
        )
        response = self.client.get(reverse("roadside-tree-map"))
        self.assertContains(response, 'name="place"')
        self.assertContains(response, 'name="planting_year_min"')
        self.assertContains(response, 'name="crown_diameter_max"')
        self.assertContains(response, 'name="stem_circumference_min"')
        self.assertNotContains(response, 'name="height_min"')

    def test_legacy_and_imported_filters_use_public_columns_and_literal_search(self):
        first, second = self.import_filterable_trees()
        legacy = GeoDataset.objects.create(
            name="Roadside Trees",
            model_name="HamburgRoadsideTrees",
            region=self.region,
            owner=self.owner,
            publication_status="published",
        )
        HamburgRoadsideTrees.objects.create(
            geom=Point(9.951, 53.551, srid=4326),
            art_latein="Tilia cordata",
            gattung_deutsch="Linde",
            strasse="Mühlenweg",
            pflanzjahr=1998,
            stammumfang=80,
            kronendurchmesser=5,
        )
        HamburgRoadsideTrees.objects.create(
            geom=Point(9.951, 53.551, srid=4326), art_latein="Acer"
        )
        url = reverse("roadside-tree-coverage")
        hamburg = [[995, 5355, 1]]
        self.assertCountEqual(
            self.client.get(url, {"tree": "Tilia"}).json()["cells"],
            [*hamburg, [1010, 5320, 1]],
        )
        for query in (
            {"dataset": legacy.pk, "tree": "Tilia"},
            {"tree": "linde"},
            {"place": "Mühlen"},
            {"planting_year_min": 1998, "planting_year_max": 1998},
            {"stem_circumference_min": 80},
            {"crown_diameter_max": "5.5"},
        ):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(url, query).json()["cells"], hamburg)
        for term in ("%", "_", "Linde' OR TRUE --"):
            self.assertEqual(self.client.get(url, {"tree": term}).json()["cells"], [])
        old_url = self.client.get(reverse("roadside-tree-map")).context["map_config"][
            "coverageUrl"
        ]
        first.column_policies.filter(column_name="scientific_name").update(
            is_visible=False
        )
        self.assertEqual(self.client.head(old_url).status_code, 409)
        self.assertEqual(
            self.client.get(url, {"tree": "Tilia"}).json()["cells"], hamburg
        )
        self.client.force_login(self.owner)
        GeoDataset.objects.filter(pk=second.pk).update(publication_status="private")
        self.assertEqual(self.client.get(url, {"dataset": second.pk}).status_code, 400)
        self.assertEqual(self.client.get(url, {"tree": "Quercus"}).json()["cells"], [])

    def test_invalid_filters_do_not_return_unfiltered_data(self):
        self.import_filterable_trees()
        for query in (
            {"height_min": "6", "height_max": "5"},
            {"height_min": "NaN"},
            {"height_max": "-1"},
            {"planting_year_min": "2020"},
            {"dataset": "missing"},
            {"tree": "a" * 101},
        ):
            with self.subTest(query=query):
                response = self.client.get(reverse("roadside-tree-coverage"), query)
                self.assertEqual(response.status_code, 400)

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
