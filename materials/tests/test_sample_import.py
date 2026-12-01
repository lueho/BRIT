import io

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from bibliography.models import Source
from distributions.models import TemporalDistribution, Timestep
from materials.models import (
    AnalyticalMethod,
    Material,
    MaterialCategory,
    MaterialComponent,
    MaterialComponentGroup,
    Sample,
    get_sample_substrate_category_name,
)
from materials.sample_import import (
    SAMPLE_IMPORT_COLUMNS,
    SampleImportValidationError,
    execute_sample_import,
    prepare_sample_import,
)
from utils.object_management.models import ReviewAction
from utils.properties.models import Unit

IMPORT_COLUMNS = [
    "sample_name",
    "sampling_datetime",
    "material",
    "series",
    "timestep",
    "location",
    "description",
    "sample_sources",
    "component_group",
    "component",
    "average",
    "unit",
    "basis_component",
    "analytical_method",
    "standard_deviation",
    "sample_size",
    "measurement_sources",
]


def tsv_content(rows):
    lines = ["\t".join(IMPORT_COLUMNS)]
    lines.extend("\t".join(row) for row in rows)
    return ("\n".join(lines) + "\n").encode()


class SampleImportPreparationTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="import-user")
        permissions = Permission.objects.filter(
            content_type__app_label="materials",
            codename__in=[
                "add_sample",
                "change_sample",
                "add_componentmeasurement",
            ],
        )
        cls.user.user_permissions.add(*permissions)
        substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=get_sample_substrate_category_name(),
            defaults={
                "owner": cls.user,
                "publication_status": "published",
            },
        )
        cls.material = Material.objects.create(
            owner=cls.user,
            name="Import Test Material",
            publication_status="published",
        )
        cls.material.categories.add(substrate_category)
        cls.group = MaterialComponentGroup.objects.create(
            owner=cls.user,
            name="Import Test Group",
            publication_status="published",
        )
        cls.cadmium = MaterialComponent.objects.create(
            owner=cls.user,
            name="Import Test Cadmium",
            publication_status="published",
        )
        cls.zinc = MaterialComponent.objects.create(
            owner=cls.user,
            name="Import Test Zinc",
            publication_status="published",
        )
        cls.dry_matter = MaterialComponent.objects.create(
            owner=cls.user,
            name="Import Test Dry Matter",
            publication_status="published",
        )
        cls.method = AnalyticalMethod.objects.create(
            owner=cls.user,
            name="Import Test Method",
            publication_status="published",
        )
        cls.unit = Unit.objects.filter(name="mg/kg").first()
        if cls.unit is None:
            cls.unit = Unit.objects.create(
                owner=cls.user,
                name="mg/kg",
                publication_status="published",
            )
        elif cls.unit.publication_status != "published":
            cls.unit.publication_status = "published"
            cls.unit.save(update_fields=["publication_status"])
        cls.source = Source.objects.create(
            owner=cls.user,
            citation_key="IMP-1",
            title="Import test source",
            publication_status="published",
        )

    def upload(self, rows, filename="samples.tsv"):
        return SimpleUploadedFile(filename, tsv_content(rows))

    def valid_rows(self):
        return [
            [
                "Sample A",
                "2024-05-17",
                "Import Test Material",
                "",
                "",
                "Lübeck",
                "First imported sample",
                "IMP-1",
                "Import Test Group",
                "Import Test Cadmium",
                "0.31",
                "mg/kg",
                "Import Test Dry Matter",
                "Import Test Method",
                "0.01",
                "3",
                "IMP-1",
            ],
            [
                "Sample A",
                "2024-05-17",
                "Import Test Material",
                "",
                "",
                "Lübeck",
                "First imported sample",
                "IMP-1",
                "Import Test Group",
                "Import Test Zinc",
                "143.2",
                "mg/kg",
                "Import Test Dry Matter",
                "Import Test Method",
                "4.8",
                "3",
                "IMP-1",
            ],
        ]

    def test_prepare_groups_measurement_rows_into_one_sample(self):
        plan = prepare_sample_import(self.upload(self.valid_rows()), self.user)

        self.assertEqual(plan.sample_count, 1)
        self.assertEqual(plan.measurement_count, 2)
        sample = plan.payload["samples"][0]
        self.assertEqual(sample["name"], "Sample A")
        self.assertEqual(sample["material_id"], self.material.pk)
        self.assertEqual(sample["datetime_precision"], "date")
        self.assertTrue(sample["standalone"])
        self.assertEqual(sample["source_ids"], [self.source.pk])
        self.assertEqual(len(sample["measurements"]), 2)
        cadmium = sample["measurements"][0]
        self.assertEqual(cadmium["group_id"], self.group.pk)
        self.assertEqual(cadmium["component_id"], self.cadmium.pk)
        self.assertEqual(cadmium["average"], "0.31")
        self.assertEqual(cadmium["unit_id"], self.unit.pk)
        self.assertEqual(cadmium["basis_component_id"], self.dry_matter.pk)
        self.assertEqual(cadmium["analytical_method_id"], self.method.pk)
        self.assertEqual(cadmium["source_ids"], [self.source.pk])

    def test_prepare_rejects_inconsistent_sample_metadata(self):
        rows = self.valid_rows()
        rows[1][5] = "Different location"

        with self.assertRaises(SampleImportValidationError) as raised:
            prepare_sample_import(self.upload(rows), self.user)

        self.assertTrue(
            any(issue.field == "location" for issue in raised.exception.issues)
        )

    def test_prepare_rejects_negative_average_and_duplicate_measurement(self):
        duplicate = list(self.valid_rows()[0])
        rows = [self.valid_rows()[0], duplicate]
        with self.assertRaises(SampleImportValidationError) as raised:
            prepare_sample_import(self.upload(rows), self.user)
        self.assertTrue(
            any(
                "Duplicate measurement" in issue.message
                for issue in raised.exception.issues
            )
        )

        rows = self.valid_rows()
        rows[0][10] = "-0.1"
        rows[1][5] = rows[0][5]
        with self.assertRaises(SampleImportValidationError) as raised:
            prepare_sample_import(self.upload(rows), self.user)
        self.assertTrue(
            any(issue.field == "average" for issue in raised.exception.issues)
        )

    def test_prepare_accepts_series_and_timestep(self):
        distribution = TemporalDistribution.objects.create(
            owner=self.user,
            name="Import test distribution",
            publication_status="published",
        )
        timestep = Timestep.objects.create(
            owner=self.user,
            name="Import test timestep",
            distribution=distribution,
            publication_status="published",
        )
        series = self.material.sample_series.create(
            owner=self.user,
            name="Import test series",
            publication_status="published",
        )
        series.temporal_distributions.add(distribution)
        rows = self.valid_rows()
        for row in rows:
            row[3] = "Import test series"
            row[4] = "Import test timestep"

        plan = prepare_sample_import(self.upload(rows), self.user)
        sample_payload = plan.payload["samples"][0]

        self.assertFalse(sample_payload["standalone"])
        self.assertEqual(sample_payload["series_id"], series.pk)
        self.assertEqual(sample_payload["timestep_id"], timestep.pk)

    def test_prepare_rejects_timestep_outside_series_distribution(self):
        series_distribution = TemporalDistribution.objects.create(
            owner=self.user,
            name="Series distribution",
            publication_status="published",
        )
        other_distribution = TemporalDistribution.objects.create(
            owner=self.user,
            name="Other distribution",
            publication_status="published",
        )
        timestep = Timestep.objects.create(
            owner=self.user,
            name="Outside timestep",
            distribution=other_distribution,
            publication_status="published",
        )
        series = self.material.sample_series.create(
            owner=self.user,
            name="Distribution series",
            publication_status="published",
        )
        series.temporal_distributions.add(series_distribution)
        rows = self.valid_rows()
        for row in rows:
            row[3] = series.name
            row[4] = timestep.name

        with self.assertRaises(SampleImportValidationError) as raised:
            prepare_sample_import(self.upload(rows), self.user)

        self.assertTrue(
            any(issue.field == "timestep" for issue in raised.exception.issues)
        )

    def test_prepare_accepts_xlsx_upload(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(SAMPLE_IMPORT_COLUMNS)
        for row in self.valid_rows():
            sheet.append(row)
        stream = io.BytesIO()
        workbook.save(stream)
        upload = SimpleUploadedFile(
            "samples.xlsx",
            stream.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        plan = prepare_sample_import(upload, self.user)

        self.assertEqual(plan.sample_count, 1)
        self.assertEqual(plan.measurement_count, 2)


class SampleImportExecutionTestCase(SampleImportPreparationTestCase):
    def test_execute_creates_private_sample_measurements_and_audit_events(self):
        plan = prepare_sample_import(self.upload(self.valid_rows()), self.user)

        result = execute_sample_import(plan.payload, self.user)

        self.assertEqual(result.sample_count, 1)
        self.assertEqual(result.measurement_count, 2)
        sample = Sample.objects.get(owner=self.user, name="Sample A")
        self.assertEqual(sample.publication_status, "private")
        self.assertTrue(sample.standalone)
        self.assertEqual(sample.material, self.material)
        self.assertEqual(sample.location, "Lübeck")
        self.assertEqual(sample.datetime_precision, "date")
        self.assertEqual(list(sample.sources.all()), [self.source])
        self.assertTrue(
            ReviewAction.for_object(sample)
            .filter(action=ReviewAction.ACTION_CREATED, user=self.user)
            .exists()
        )

        measurements = list(sample.component_measurements.order_by("component__name"))
        self.assertEqual(len(measurements), 2)
        self.assertEqual(
            {measurement.component for measurement in measurements},
            {self.cadmium, self.zinc},
        )
        for measurement in measurements:
            self.assertEqual(measurement.owner, self.user)
            self.assertEqual(measurement.publication_status, "private")
            self.assertEqual(list(measurement.sources.all()), [self.source])
            self.assertTrue(
                ReviewAction.for_object(measurement)
                .filter(action=ReviewAction.ACTION_CREATED, user=self.user)
                .exists()
            )

        composition = sample.compositions.get(group=self.group)
        self.assertEqual(composition.fractions_of, self.dry_matter)


class SampleImportViewTestCase(SampleImportPreparationTestCase):
    def setUp(self):
        self.client.force_login(self.user)

    def test_preview_renders_summary_without_writing_samples(self):
        response = self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(self.valid_rows())},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Sample.objects.filter(name="Sample A").exists())
        self.assertContains(response, "Confirm import")
        self.assertContains(response, "Sample A")
        self.assertContains(response, "2 measurements")
        self.assertIn("materials_sample_import_preview", self.client.session)

    def test_confirm_creates_import_and_clears_preview_session(self):
        self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(self.valid_rows())},
        )

        response = self.client.post(reverse("sample-import"), {"action": "confirm"})

        self.assertEqual(response.status_code, 302)
        sample = Sample.objects.get(owner=self.user, name="Sample A")
        self.assertEqual(sample.component_measurements.count(), 2)
        self.assertNotIn("materials_sample_import_preview", self.client.session)

    def test_private_sample_list_links_to_import_for_permitted_user(self):
        response = self.client.get(reverse("sample-list-owned"), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("sample-import"))

    def test_import_requires_all_contributor_permissions(self):
        outsider = get_user_model().objects.create_user(username="import-outsider")
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(reverse("sample-import")).status_code, 403)

        incomplete = get_user_model().objects.create_user(
            username="incomplete-importer"
        )
        incomplete.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="materials",
                codename__in=["add_sample", "add_componentmeasurement"],
            )
        )
        self.client.force_login(incomplete)
        self.assertEqual(self.client.get(reverse("sample-import")).status_code, 403)

    def test_invalid_upload_shows_row_errors_and_writes_nothing(self):
        rows = self.valid_rows()
        rows[0][11] = "Not a unit"

        response = self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(rows)},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "does not exist or is not accessible")
        self.assertFalse(Sample.objects.filter(name="Sample A").exists())
        self.assertNotIn("materials_sample_import_preview", self.client.session)

    def test_confirm_rechecks_permissions_and_writes_nothing_when_revoked(self):
        self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(self.valid_rows())},
        )
        change_sample = Permission.objects.get(
            content_type__app_label="materials", codename="change_sample"
        )
        self.user.user_permissions.remove(change_sample)

        response = self.client.post(reverse("sample-import"), {"action": "confirm"})

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Sample.objects.filter(name="Sample A").exists())

    def test_confirm_is_atomic_when_a_reference_disappears(self):
        rows = self.valid_rows()
        for row in self.valid_rows():
            copied = list(row)
            copied[0] = "Sample B"
            rows.append(copied)
        self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(rows)},
        )
        self.zinc.delete()

        response = self.client.post(reverse("sample-import"), {"action": "confirm"})

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Sample.objects.filter(name__in=["Sample A", "Sample B"]).exists()
        )

    def test_confirm_revalidates_material_remains_a_sample_substrate(self):
        self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(self.valid_rows())},
        )
        self.material.categories.remove(
            MaterialCategory.objects.get(name=get_sample_substrate_category_name())
        )

        response = self.client.post(reverse("sample-import"), {"action": "confirm"})

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Sample.objects.filter(name="Sample A").exists())

    def test_confirm_revalidates_series_timestep_relationship(self):
        distribution = TemporalDistribution.objects.create(
            owner=self.user,
            name="Mutable distribution",
            publication_status="published",
        )
        timestep = Timestep.objects.create(
            owner=self.user,
            name="Mutable timestep",
            distribution=distribution,
            publication_status="published",
        )
        series = self.material.sample_series.create(
            owner=self.user,
            name="Mutable series",
            publication_status="published",
        )
        series.temporal_distributions.add(distribution)
        rows = self.valid_rows()
        for row in rows:
            row[3] = series.name
            row[4] = timestep.name
        self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(rows)},
        )
        series.temporal_distributions.remove(distribution)

        response = self.client.post(reverse("sample-import"), {"action": "confirm"})

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Sample.objects.filter(name="Sample A").exists())

    def test_template_download_uses_strict_header(self):
        response = self.client.get(reverse("sample-import-template"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.content.decode().strip().split("\t"),
            list(SAMPLE_IMPORT_COLUMNS),
        )
