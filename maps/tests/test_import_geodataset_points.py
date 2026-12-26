import csv
import gzip
import hashlib
import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection, transaction
from django.test import TestCase
from django.urls import reverse

from bibliography.models import Licence, Source
from maps.models import (
    GeoDataset,
    GeoDatasetImportRun,
    GeoDatasetSnapshot,
    GeoDatasetSource,
    NutsRegion,
)
from maps.point_import import read_bundle
from maps.runtime_adapters import get_dataset_runtime_adapter
from utils.object_management.services import perform_transition


class PointBundleTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(username="operator")
        cls.region = NutsRegion.objects.create(
            nuts_id="XY",
            name="Sample country",
            country="XY",
            publication_status="published",
        )

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = {
            "schema_version": "1.0",
            "name": "Sample points",
            "epsg": 4326,
            "label_field": "title",
            "columns": {
                "feature_id": {"type": "text", "label": "Feature"},
                "source_key": {"type": "text", "label": "Source", "filter": True},
                "title": {"type": "text", "label": "Title", "popup": True},
                "width": {"type": "float", "label": "Width", "filter": True},
                "longitude": {"type": "float", "label": "Longitude"},
                "latitude": {"type": "float", "label": "Latitude"},
                "properties": {"type": "json", "private": True},
            },
            "sources": {},
        }
        self.add_source("first")

    def add_source(self, key, *, name="Oak", longitude=10.1):
        path = self.root / f"{key}.csv.gz"
        with gzip.open(path, "wt", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(self.manifest["columns"])
            writer.writerow(
                [key + ":1", key, name, 5, longitude, 53.2, '{"private":1}']
            )
        self.manifest["sources"][key] = {
            "slug": f"test-{key}",
            "area": key.title(),
            "region": "XY",
            "title": f"Survey of {key}",
            "metadata_url": f"https://example.org/{key}",
            "attribution": "City administration",
            "license": "CC BY 4.0",
            "license_url": "https://creativecommons.org/licenses/by/4.0/",
            "connector_type": "download",
            "endpoint_url": f"https://example.org/{key}.json",
            "feature_type": "points",
            "original_epsg": 25832,
            "selection": "Public points",
            "counts": {"read": 2, "accepted": 1, "excluded": 1},
            "files": [
                {
                    "url": f"https://example.org/{key}.json",
                    "sha256": "a" * 64,
                    "retrieved": "2026-12-20T00:00:00+00:00",
                }
            ],
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }

    def run_import(self, *, apply=True):
        (self.root / "manifest.json").write_text(json.dumps(self.manifest))
        output = StringIO()
        call_command(
            "import_geodataset_points",
            str(self.root),
            owner_id=self.owner.pk,
            apply=apply,
            stdout=output,
        )
        return output.getvalue()


class ImportGeoDatasetPointsTests(PointBundleTestCase):
    def test_private_snapshot_exposes_only_configured_fields_and_retains_provenance(
        self,
    ):
        self.run_import()
        dataset = GeoDataset.objects.get()
        self.assertEqual(dataset.owner, self.owner)
        self.assertTrue(dataset.is_private)
        self.assertEqual(dataset.region_id, self.region.pk)
        run = dataset.external_snapshot.import_run
        self.assertEqual(run.status, GeoDatasetImportRun.Status.SUCCEEDED)
        self.assertEqual(
            run.extraction_specification["source"], self.manifest["sources"]["first"]
        )
        self.assertEqual(dataset.sources.get(), run.bibliography_source)
        self.assertEqual(run.source_configuration["connector_type"], "download")
        self.assertFalse(
            dataset.column_policies.get(column_name="properties").is_visible
        )
        adapter = get_dataset_runtime_adapter(dataset)
        self.assertEqual(adapter.get_record_count({"width_min": "6"}), 0)
        self.assertEqual(str(adapter.get_record(1)), "Oak")
        url = reverse("geodataset-features-geojson", kwargs={"pk": dataset.pk})
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(
            get_user_model().objects.create_user(username="unrelated")
        )
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.owner)
        for route in ["geodataset-detail", "geodataset-map", "geodataset-table"]:
            response = self.client.get(reverse(route, kwargs={"pk": dataset.pk}))
            self.assertEqual(response.status_code, 200, route)
        detail = reverse(
            "geodataset-feature-detail", kwargs={"pk": dataset.pk, "feature_pk": 1}
        )
        self.assertContains(self.client.get(detail), "Oak")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        content = (
            b"".join(response.streaming_content)
            if response.streaming
            else response.content
        )
        (feature,) = json.loads(content)["features"]
        self.assertEqual(feature["geometry"]["coordinates"], [10.1, 53.2])
        self.assertEqual(feature["properties"]["title"], "Oak")
        self.assertNotIn("properties", feature["properties"])

    def test_public_access_requires_review_of_an_imported_dataset(self):
        self.run_import()
        dataset = GeoDataset.objects.get()
        reviewer = get_user_model().objects.create_superuser(username="reviewer")
        url = reverse("geodataset-table", kwargs={"pk": dataset.pk})
        perform_transition(self.owner, dataset, "submit")
        self.assertEqual(self.client.get(url).status_code, 302)
        dataset.refresh_from_db()
        perform_transition(
            reviewer, dataset, "approve", expected_revision=dataset.content_revision
        )
        self.assertContains(self.client.get(url), "Oak")

    def test_published_collection_credits_each_capture_even_with_private_sources(self):
        self.add_source("second")
        self.manifest["schema_version"] = "1.1"
        notice = "© Survey office, data changed"
        for item in self.manifest["sources"].values():
            item["additional_references"] = [
                {
                    "title": "Road survey",
                    "metadata_url": "https://example.org/roads",
                    "attribution": notice,
                    "display_attribution": notice,
                    "license": item["license"],
                    "license_url": item["license_url"],
                }
            ]
        self.manifest["sources"]["first"]["version"] = "2020"
        self.manifest["collection"] = {
            "name": "Combined",
            "region": "XY",
            "description": "Two surveys",
            "members": ["first", "second"],
        }
        self.run_import()
        collection = GeoDataset.objects.get(name="Combined")
        self.assertEqual(
            GeoDataset.objects.filter(display_attribution=notice).count(), 3
        )
        reviewer = get_user_model().objects.create_superuser(username="reviewer")
        perform_transition(self.owner, collection, "submit")
        collection.refresh_from_db()
        perform_transition(
            reviewer,
            collection,
            "approve",
            expected_revision=collection.content_revision,
        )
        response = self.client.get(collection.get_absolute_url())
        self.assertFalse(response.context["visible_sources"].exists())
        self.assertContains(response, "2020")
        map_url = collection.get_map_url()
        public_map = self.client.get(map_url)
        credits = collection.get_absolute_url() + "#sources-and-reuse"
        self.assertContains(response, 'id="sources-and-reuse"')
        for page in (
            public_map,
            self.client.get(reverse("geodataset-gallery"), {"name": collection.name}),
            self.client.get(reverse("geodataset-table", args=[collection.pk])),
            self.client.get(
                reverse("geodataset-feature-detail", args=[collection.pk, 1])
            ),
        ):
            self.assertContains(page, f'href="{credits}"')
            self.assertContains(page, notice)
        stream = self.client.get(
            reverse("geodataset-features-geojson", args=[collection.pk])
        )
        self.assertEqual(
            stream["Link"], f'<http://testserver{credits}>; rel="describedby"'
        )
        self.assertIn("Link", stream["Access-Control-Expose-Headers"])
        data = json.loads(b"".join(stream.streaming_content))
        self.assertEqual(len(data["features"]), 2)
        self.assertEqual(data["attribution"], notice)
        self.assertEqual(data["credits"], f"http://testserver{credits}")
        self.client.force_login(self.owner)
        owner_map = self.client.get(map_url)
        for source in collection.sources.all():
            link = reverse("source-detail-modal", kwargs={"pk": source.pk})
            self.assertNotContains(public_map, link)
            self.assertContains(owner_map, link)
        for item in self.manifest["sources"].values():
            self.assertContains(response, item["selection"])
            self.assertContains(response, item["attribution"])
            self.assertContains(response, f'href="{item["metadata_url"]}"')
            self.assertContains(response, f'href="{item["license_url"]}"')
            self.assertNotContains(response, item["endpoint_url"])

    def test_dry_run_and_invalid_checksum_leave_no_registration(self):
        self.assertIn("Dry run", self.run_import(apply=False))
        self.assertFalse(GeoDataset.objects.exists())
        self.assertFalse(GeoDatasetSource.objects.exists())
        self.assertFalse(Source.objects.filter(title="Survey of first").exists())
        self.manifest["sources"]["first"]["sha256"] = "b" * 64
        with self.assertRaisesRegex(CommandError, "checksum"):
            self.run_import()
        self.assertFalse(GeoDatasetSnapshot.objects.exists())

    def test_supporting_inventory_retains_its_own_licence_and_attribution(self):
        street_list = {
            "title": "Official street directory",
            "metadata_url": "https://example.org/streets",
            "attribution": "City statistics office",
            "license": "CC0 1.0",
            "license_url": "https://creativecommons.org/publicdomain/zero/1.0/",
        }
        self.manifest["sources"]["first"]["additional_references"] = [street_list]
        self.add_source("second")
        self.manifest["collection"] = {
            "region": "XY",
            "name": "Combined",
            "members": ["first", "second"],
            "description": "Two surveys",
        }
        self.run_import()
        self.run_import()
        directory = Source.objects.get(url=street_list["metadata_url"])
        self.assertEqual(directory.licence.reference_url, street_list["license_url"])
        self.assertEqual(directory.attributions, street_list["attribution"])
        self.assertEqual(directory.geodatasets.count(), 2)
        for dataset in directory.geodatasets.all():
            self.assertIn("City statistics office", dataset.description)
            self.assertIn("CC0 1.0", dataset.description)
            self.assertIn("CC BY 4.0", dataset.description)

    def test_refresh_reuses_the_primary_reference_of_a_joint_inventory(self):
        self.run_import()
        source = GeoDatasetSource.objects.get()
        original = source.bibliography_source
        source.attribution = "City administration and Port"
        source.save()
        self.add_source("first", name="Pine")
        item = self.manifest["sources"]["first"]
        item["bibliography_attribution"] = original.attributions
        item["attribution"] = source.attribution
        item["additional_references"] = [
            {
                "title": "Port inventory",
                "metadata_url": "https://example.org/port",
                "attribution": "Port",
                "license": item["license"],
                "license_url": item["license_url"],
            }
        ]
        self.run_import()
        latest = GeoDatasetImportRun.objects.latest("pk")
        self.assertEqual(latest.bibliography_source, original)
        self.assertEqual(latest.source_configuration["attribution"], source.attribution)
        self.assertEqual(Source.objects.count(), 2)
        self.assertIn("Port inventory — Port", latest.snapshot.dataset.description)
        self.assertEqual(latest.snapshot.dataset.sources.count(), 2)

    def test_rights_statements_are_credited_without_creating_licences(self):
        self.manifest["schema_version"] = "1.1"
        first = self.manifest["sources"]["first"]
        del first["license"], first["license_url"]
        first.update(
            rights_statement="Statutory basis under review",
            rights_url="https://example.org/statute",
        )
        first["additional_references"] = [
            {
                "title": "Road network",
                "attribution": "Road authority",
                "metadata_url": "https://example.org/roads",
                "rights_statement": "No conditions apply",
                "rights_url": "https://example.org/conditions",
            }
        ]
        self.run_import()
        self.run_import()
        dataset = GeoDataset.objects.get()
        self.assertEqual(dataset.sources.count(), 2)
        provider = GeoDatasetSource.objects.get()
        self.assertEqual(provider.license_url, "")
        self.assertIn(first["rights_statement"], provider.attribution)
        self.assertIn(first["rights_url"], provider.attribution)
        for ref in [first, *first["additional_references"]]:
            source = dataset.sources.get(url=ref["metadata_url"])
            self.assertIsNone(source.licence_id)
            self.assertFalse(
                Licence.objects.filter(reference_url=ref["rights_url"]).exists()
            )
            for value in (ref["rights_statement"], ref["rights_url"]):
                self.assertIn(value, source.attributions)
                self.assertIn(value, dataset.description)

    def test_rejects_mixed_or_incomplete_rights_metadata(self):
        first = self.manifest["sources"]["first"]
        self.manifest["schema_version"] = "1.1"
        first.update(
            rights_statement="Public domain mark", rights_url="https://example.org/pdm"
        )
        with self.assertRaisesRegex(CommandError, "rights"):
            self.run_import()
        del first["license"], first["license_url"], first["rights_url"]
        self.manifest["schema_version"] = "1.0"
        with self.assertRaisesRegex(CommandError, "rights"):
            self.run_import()
        self.manifest["schema_version"] = "1.1"
        with self.assertRaisesRegex(CommandError, "rights_url"):
            self.run_import()
        first["rights_url"] = "javascript:alert(1)"
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertFalse(GeoDatasetSource.objects.exists())

    def test_display_notice_requires_version_1_1_and_full_credit(self):
        item = self.manifest["sources"]["first"]
        item["display_attribution"] = item["attribution"]
        with self.assertRaisesRegex(CommandError, "display attribution"):
            self.run_import()
        self.manifest["schema_version"] = "1.1"
        item["display_attribution"] = "Unknown publisher"
        with self.assertRaisesRegex(CommandError, "display attribution"):
            self.run_import()
        self.assertFalse(GeoDatasetSource.objects.exists())

    def test_rejects_incomplete_licence_on_supporting_data(self):
        self.manifest["sources"]["first"]["additional_references"] = [
            {
                "title": "Street directory",
                "metadata_url": "https://example.org/directory",
                "attribution": "City",
                "license": "CC0",
            }
        ]
        with self.assertRaisesRegex(CommandError, "licen"):
            self.run_import()
        self.assertFalse(GeoDatasetSource.objects.exists())

    def test_incomplete_provenance_and_malformed_manifest_fail_before_registration(
        self,
    ):
        source = self.manifest["sources"]["first"]
        capture = source["files"][0]
        for record, key, value in [
            (self.manifest, "name", " "),
            (source, "original_epsg", 0),
            (source, "additional_references", {}),
            (source, "counts", []),
            (capture, "url", ""),
            (capture, "relation", "public.ambiguous"),
            (self.manifest["columns"], "title", None),
        ]:
            with self.subTest(key=key), patch.dict(record, {key: value}):
                with self.assertRaises(CommandError):
                    self.run_import()
                self.assertFalse(GeoDatasetImportRun.objects.exists())

    def test_rejects_a_file_changed_between_preflight_and_import(self):
        def replace_capture(directory):
            manifest = read_bundle(directory)
            self.add_source("first", name="Different data")
            return manifest

        with (
            patch(
                "maps.management.commands.import_geodataset_points.read_bundle",
                side_effect=replace_capture,
            ),
            self.assertRaisesRegex(CommandError, "checksum"),
        ):
            self.run_import()
        self.assertFalse(GeoDataset.objects.exists())
        self.assertEqual(GeoDatasetImportRun.objects.get().status, "failed")

    def test_invalid_header_encoding_records_failure(self):
        path = self.root / "first.csv.gz"
        path.write_bytes(gzip.compress(b"\xff\n"))
        self.manifest["sources"]["first"]["sha256"] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertEqual(GeoDatasetImportRun.objects.get().status, "failed")

    def test_failed_refresh_keeps_last_accepted_snapshot_and_its_metadata(self):
        self.run_import()
        initial = GeoDatasetSnapshot.objects.get()
        self.add_source("first", name="Birch", longitude=500)
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertEqual(GeoDatasetSnapshot.objects.get(), initial)
        self.assertEqual(GeoDataset.objects.count(), 1)
        adapter = get_dataset_runtime_adapter(initial.dataset)
        self.assertEqual(str(adapter.get_record(1)), "Oak")
        failed = GeoDatasetImportRun.objects.get(status="failed")
        self.assertEqual(failed.source, initial.import_run.source)
        self.assertEqual(
            failed.extraction_specification["source"], self.manifest["sources"]["first"]
        )
        self.assertIsNotNone(failed.finished_at)
        self.assertTrue(failed.error_message)

    def test_corrupt_archive_records_failure_and_does_not_publish_the_first_table(self):
        self.add_source("second")
        path = self.root / "second.csv.gz"
        contents = bytearray(path.read_bytes())
        # Force the invalid DEFLATE block type 3 just after the header.
        start = contents.index(0, 10) + 1 if contents[3] & 8 else 10
        contents[start] |= 6
        path.write_bytes(contents)
        self.manifest["sources"]["second"]["sha256"] = hashlib.sha256(
            contents
        ).hexdigest()
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertFalse(GeoDataset.objects.exists())
        self.assertEqual(GeoDatasetImportRun.objects.filter(status="failed").count(), 2)

    def test_failed_import_is_atomic_and_retryable(self):
        self.add_source("second", longitude=500)
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertFalse(GeoDataset.objects.exists())
        self.assertFalse(GeoDatasetSnapshot.objects.exists())
        self.assertTrue(GeoDatasetImportRun.objects.filter(status="failed").exists())
        self.add_source("second", longitude=10)
        self.run_import()
        self.assertEqual(GeoDatasetSnapshot.objects.count(), 2)

    def test_replay_cannot_reuse_a_disabled_or_reconfigured_provider(self):
        self.run_import()
        source = GeoDatasetSource.objects.get()
        source.is_enabled = False
        source.save()
        with self.assertRaisesRegex(CommandError, "Disabled or changed provider"):
            self.run_import()
        source.is_enabled = True
        source.endpoint_url = "https://example.org/replacement.json"
        source.save()
        with self.assertRaisesRegex(CommandError, "Disabled or changed provider"):
            self.run_import()
        self.assertEqual(GeoDatasetImportRun.objects.count(), 1)
        self.assertEqual(GeoDataset.objects.count(), 1)

    def test_replay_detects_lost_citations_before_combining_snapshots(self):
        self.manifest["schema_version"] = "1.1"
        item = self.manifest["sources"]["first"]
        item["additional_references"] = [
            {
                "title": "Supporting data",
                "metadata_url": "https://example.org/support",
                "attribution": "Survey office. Modified.",
                "display_attribution": "Survey office",
                "license": item["license"],
                "license_url": item["license_url"],
            }
        ]
        self.run_import()
        original = GeoDataset.objects.get()
        supporting = original.sources.get(title="Supporting data")
        original.sources.remove(supporting)
        self.add_source("second")
        self.manifest["collection"] = {
            "region": "XY",
            "name": "Combined",
            "members": ["first", "second"],
            "description": "Two surveys",
        }
        with self.assertRaisesRegex(CommandError, "credits"):
            self.run_import()
        self.assertEqual(GeoDataset.objects.count(), 1)
        original.sources.add(supporting)
        self.run_import()
        combined = GeoDataset.objects.get(external_snapshot__isnull=True)
        combined.display_attribution = ""
        combined.save()
        with self.assertRaisesRegex(CommandError, "credits"):
            self.run_import()
        combined.display_attribution = original.display_attribution
        combined.description = "Two surveys"
        combined.save()
        with self.assertRaisesRegex(CommandError, "credits"):
            self.run_import()

    def test_replay_accepts_multiline_credits_with_windows_line_endings(self):
        self.manifest["schema_version"] = "1.1"
        item = self.manifest["sources"]["first"]
        notice = "Survey office\r\nData modified"
        item.update(display_attribution=notice, attribution=notice)
        self.run_import()
        self.run_import()
        self.assertEqual(GeoDataset.objects.count(), 1)

    def test_replay_rejects_a_suffix_on_a_collection_citation_url(self):
        self.add_source("second")
        self.manifest["collection"] = {
            "name": "Combined",
            "region": "XY",
            "description": "Two surveys",
            "members": ["first", "second"],
        }
        self.run_import()
        combined = GeoDataset.objects.get(name="Combined")
        url = self.manifest["sources"]["first"]["metadata_url"]
        combined.description = combined.description.replace(url, url + "/unrelated")
        combined.save()
        with self.assertRaisesRegex(CommandError, "credits"):
            self.run_import()

    def test_replay_supports_original_version_1_0_credits(self):
        self.run_import()
        original = GeoDataset.objects.get()
        source = self.manifest["sources"]["first"]
        original.description = (
            f"{source['selection']}\n{source['title']} — {source['attribution']}, "
            f"{source['license']} ({source['license_url']}) — {source['metadata_url']}"
        )
        original.save()
        self.run_import()
        self.assertEqual(GeoDataset.objects.count(), 1)

    def test_replay_and_refresh_keep_the_original_snapshot_read_only(self):
        self.run_import()
        initial = GeoDataset.objects.get()
        self.run_import()
        self.assertEqual(GeoDatasetImportRun.objects.count(), 1)
        adapter = get_dataset_runtime_adapter(initial)
        for operation in ("DELETE FROM", "TRUNCATE"):
            with (
                self.assertRaises(DatabaseError),
                transaction.atomic(),
                connection.cursor() as cursor,
            ):
                cursor.execute(f"{operation} {adapter.relation_identifier}")
        self.add_source("first", name="Birch")
        self.run_import()
        self.assertEqual(GeoDataset.objects.count(), 2)
        self.assertEqual(str(adapter.get_record(1)), "Oak")
        refreshed = GeoDataset.objects.exclude(pk=initial.pk).get()
        self.assertEqual(
            str(get_dataset_runtime_adapter(refreshed).get_record(1)), "Birch"
        )

    def import_coverage_collection(self):
        self.add_source("second", longitude=10.104)
        self.add_source("historical", name="Earlier observation")
        self.manifest["collection"] = {
            "region": "XY",
            "name": "Combined",
            "members": ["first", "second"],
            "description": "Two surveys",
        }
        self.run_import()
        return GeoDataset.objects.get(external_snapshot__isnull=True)

    @patch("maps.mixins.MAX_UNBOUNDED_GEOJSON_FEATURES", 1)
    def test_large_collection_map_opens_with_coverage_and_keeps_filtered_links(self):
        dataset = self.import_coverage_collection()
        self.client.force_login(self.owner)
        response = self.client.get(dataset.get_map_url())
        config = response.context["map_config"]
        self.assertFalse(config["loadFeatures"])
        self.assertEqual(
            config["coverageUrl"],
            reverse("geodataset-coverage", kwargs={"pk": dataset.pk}),
        )
        self.assertContains(response, "No records in this collection")
        self.assertNotContains(response, "Choose a filter")
        self.assertContains(response, "2 records in the full collection")
        self.assertNotContains(response, "No data selected")
        self.assertNotContains(response, 'id="options-tab"')
        filtered = self.client.get(dataset.get_map_url(), {"source_key": "first"})
        self.assertTrue(filtered.context["map_config"]["loadFeatures"])
        self.assertEqual(
            self.client.get(config["featuresLayerGeometriesUrl"]).status_code, 400
        )

    def test_collection_coverage_counts_members_only_and_rechecks_access(self):
        dataset = self.import_coverage_collection()
        url = reverse("geodataset-coverage", kwargs={"pk": dataset.pk})
        self.client.force_login(self.owner)
        response = self.client.get(url)
        self.assertEqual(response.json(), {"scale": 100, "cells": [[1010, 5320, 2]]})
        self.assertIn("no-store", response["Cache-Control"])
        provider = GeoDataset.objects.get(
            external_snapshot__import_run__source__slug="test-first"
        )
        self.assertEqual(
            self.client.get(
                reverse("geodataset-coverage", kwargs={"pk": provider.pk})
            ).status_code,
            404,
        )
        self.client.force_login(get_user_model().objects.create_user(username="other"))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_collection_zoom_returns_only_local_geometry_and_feature_id(self):
        dataset = self.import_coverage_collection()
        url = reverse("geodataset-coverage", kwargs={"pk": dataset.pk})
        self.client.force_login(self.owner)
        response = self.client.get(url, {"bbox": "10.099,53.19,10.102,53.21"})
        self.assertEqual(response.json(), {"points": [[10.1, 53.2, 1]]})
        adjacent = self.client.get(url, {"bbox": "10.1,53.2,10.104,53.21"})
        self.assertEqual(adjacent.json(), response.json())
        empty = self.client.get(url, {"bbox": "7.1,52,7.2,52.1"})
        self.assertEqual(empty.json(), {"points": []})
        for bbox in (
            "",
            "NaN,0,0,0",
            "5,47,16,56",
            "2,3,1,4",
            "x,2,3",
            "0,95,0.1,95.1",
        ):
            with self.subTest(bbox=bbox):
                self.assertEqual(self.client.get(url, {"bbox": bbox}).status_code, 400)

    def test_published_collection_coverage_includes_longitude_180(self):
        self.add_source("first", longitude=180)
        self.add_source("second", longitude=179.9991)
        self.manifest["collection"] = {
            "region": "XY",
            "name": "Combined",
            "members": ["first", "second"],
            "description": "Two surveys",
        }
        self.run_import()
        collection = GeoDataset.objects.get(name="Combined")
        reviewer = get_user_model().objects.create_superuser(username="reviewer")
        perform_transition(self.owner, collection, "submit")
        collection.refresh_from_db()
        perform_transition(
            reviewer,
            collection,
            "approve",
            expected_revision=collection.content_revision,
        )
        url = reverse("geodataset-coverage", kwargs={"pk": collection.pk})

        overview = self.client.get(url).json()
        self.assertIn([18000, 5320, 1], overview["cells"])
        viewport = self.client.get(url, {"bbox": "179.9995,53.19,180,53.21"})
        self.assertEqual(viewport.json(), {"points": [[180, 53.2, 1]]})

        with patch("maps.point_coverage.MAX_VIEWPORT_POINTS", 1):
            dense = self.client.get(url, {"bbox": "179.99,53.19,180,53.21"}).json()
        self.assertEqual(dense["scale"], 1000)
        self.assertCountEqual(dense["cells"], [[179999, 53200, 1], [180000, 53200, 1]])

        with patch("maps.point_coverage.MAX_VIEWPORT_POINTS", 0):
            before_edge = self.client.get(
                url, {"bbox": "179.99,53.19,179.9995,53.21"}
            ).json()
        self.assertEqual(before_edge, {"scale": 1000, "cells": [[179999, 53200, 1]]})

    def test_dense_viewport_falls_back_to_finer_cells_without_truncating(self):
        dataset = self.import_coverage_collection()
        self.client.force_login(self.owner)
        url = reverse("geodataset-coverage", kwargs={"pk": dataset.pk})
        with patch("maps.point_coverage.MAX_VIEWPORT_POINTS", 1):
            response = self.client.get(url, {"bbox": "10.09,53.19,10.11,53.21"})
        self.assertEqual(response.json()["scale"], 1000)
        self.assertCountEqual(
            response.json()["cells"], [[10100, 53200, 1], [10104, 53200, 1]]
        )

    def test_combined_view_has_unique_local_keys_and_explicit_membership(self):
        self.add_source("second", name="Beech")
        self.add_source("historical", name="Earlier observation")
        self.manifest["collection"] = {
            "region": "XY",
            "name": "Combined",
            "members": ["first", "second"],
            "description": "Two surveys",
        }
        self.run_import()
        self.run_import()
        self.assertEqual(GeoDataset.objects.count(), 4)
        combined = GeoDataset.objects.get(external_snapshot__isnull=True)
        self.assertTrue(combined.is_private)
        self.assertEqual(combined.sources.count(), 2)
        adapter = get_dataset_runtime_adapter(combined)
        self.assertEqual(adapter.get_record_count(), 2)
        self.assertEqual(str(adapter.get_record(1)), "Oak")
        self.assertEqual(str(adapter.get_record(2)), "Beech")
        self.assertEqual(adapter.get_record_count({"source_key": "second"}), 1)

    def import_and_delete_collection(self):
        self.add_source("second", name="Beech")
        self.manifest["collection"] = {
            "region": "XY",
            "name": "Combined",
            "members": ["first", "second"],
            "description": "Two surveys",
        }
        self.run_import()
        collection = GeoDataset.objects.get(external_snapshot__isnull=True)
        relation = collection.runtime_configuration.relation_name
        self.owner.user_permissions.add(
            Permission.objects.get(codename="delete_geodataset")
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("geodataset-delete-modal", kwargs={"pk": collection.pk})
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(GeoDataset.objects.filter(pk=collection.pk).exists())
        return relation

    def test_replay_restores_a_deleted_collection_using_the_same_snapshots(self):
        relation = self.import_and_delete_collection()
        self.run_import()
        restored = GeoDataset.objects.get(external_snapshot__isnull=True)
        self.assertTrue(restored.is_private)
        self.assertEqual(restored.runtime_configuration.relation_name, relation)
        self.assertEqual(GeoDatasetImportRun.objects.count(), 2)
        self.assertEqual(restored.sources.count(), 2)
        adapter = get_dataset_runtime_adapter(restored)
        self.assertEqual(str(adapter.get_record(1)), "Oak")
        self.assertEqual(str(adapter.get_record(2)), "Beech")

    def test_replay_rejects_an_unrelated_view_under_the_same_name(self):
        relation = self.import_and_delete_collection()
        with connection.cursor() as cursor:
            cursor.execute(f"DROP VIEW geodataset_snapshots.{relation}")
            cursor.execute(
                f"CREATE VIEW geodataset_snapshots.{relation} AS "
                "SELECT generate_series(1, 2) AS feature_id"
            )
        with self.assertRaisesRegex(CommandError, "view definition"):
            self.run_import()
        self.assertEqual(GeoDataset.objects.count(), 2)

    def test_duplicate_feature_id_across_collection_members_rolls_back(self):
        self.add_source("second")
        path = self.root / "second.csv.gz"
        data = gzip.decompress(path.read_bytes()).replace(b"second:1", b"first:1")
        path.write_bytes(gzip.compress(data))
        self.manifest["sources"]["second"]["sha256"] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        self.manifest["collection"] = {
            "region": "XY",
            "name": "Combined",
            "members": ["first", "second"],
            "description": "Two surveys",
        }
        with self.assertRaisesRegex(CommandError, "feature_id"):
            self.run_import()
        self.assertFalse(GeoDataset.objects.exists())
        self.assertEqual(GeoDatasetImportRun.objects.filter(status="failed").count(), 2)

    def test_rejects_invalid_column_contract_and_incorrect_counts(self):
        self.manifest["columns"]["width"]["type"] = "integer); DROP TABLE something; --"
        with self.assertRaises(CommandError):
            self.run_import()
        self.manifest["columns"]["width"]["type"] = "float"
        self.manifest["sources"]["first"]["counts"] = {"read": 2, "accepted": 2}
        with self.assertRaisesRegex(CommandError, "count"):
            self.run_import()
        self.assertFalse(GeoDataset.objects.exists())
