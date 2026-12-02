import io
import re
import zipfile
from datetime import datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import Workbook
from openpyxl.styles import PatternFill

import materials.sample_import as sample_import
from bibliography.models import Source
from distributions.models import TemporalDistribution, Timestep
from materials.models import (
    AnalyticalMethod,
    Composition,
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

    def workbook_upload(self, rows, datetime_number_format=None):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(SAMPLE_IMPORT_COLUMNS)
        for row in rows:
            sheet.append(row)
        if datetime_number_format is not None:
            cell = sheet.cell(row=2, column=2)
            cell.value = datetime(2024, 1, 1, 0, 0)
            cell.number_format = datetime_number_format
        stream = io.BytesIO()
        workbook.save(stream)
        return SimpleUploadedFile(
            "samples.xlsx",
            stream.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_prepare_preserves_explicit_xlsx_midnight_time(self):
        plan = prepare_sample_import(
            self.workbook_upload([self.valid_rows()[0]], "yyyy-mm-dd hh:mm:ss"),
            self.user,
        )

        self.assertEqual(plan.payload["samples"][0]["datetime_precision"], "time")
        self.assertIn("T00:00:00", plan.payload["samples"][0]["sampling_datetime"])

    def test_prepare_evaluates_conditional_xlsx_format_section(self):
        plan = prepare_sample_import(
            self.workbook_upload([self.valid_rows()[0]], "[<1]h:mm;yyyy-mm-dd"),
            self.user,
        )

        self.assertEqual(plan.payload["samples"][0]["datetime_precision"], "date")

    def test_prepare_keeps_date_only_xlsx_midnight_as_date_precision(self):
        plan = prepare_sample_import(
            self.workbook_upload([self.valid_rows()[0]], "yyyy-mm-dd"), self.user
        )

        self.assertEqual(plan.payload["samples"][0]["datetime_precision"], "date")

    def test_xlsx_row_cap_applies_when_sheet_dimension_is_missing(self):
        rows = [self.valid_rows()[0] for _ in range(4)]
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(SAMPLE_IMPORT_COLUMNS)
        for row in rows:
            sheet.append(row)
        source_stream = io.BytesIO()
        workbook.save(source_stream)
        source_stream.seek(0)
        output_stream = io.BytesIO()
        with (
            zipfile.ZipFile(source_stream) as source,
            zipfile.ZipFile(output_stream, "w") as output,
        ):
            for info in source.infolist():
                data = source.read(info.filename)
                if info.filename == "xl/worksheets/sheet1.xml":
                    data = re.sub(rb"<dimension[^>]*/>", b"", data, count=1)
                output.writestr(info, data)
        upload = SimpleUploadedFile(
            "samples.xlsx",
            output_stream.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        with (
            patch("materials.sample_import.SAMPLE_IMPORT_MAX_ROWS", 2),
            patch("materials.sample_import._rows_from_matrix") as rows_from_matrix,
        ):
            with self.assertRaises(SampleImportValidationError) as raised:
                prepare_sample_import(upload, self.user)

        rows_from_matrix.assert_not_called()
        self.assertTrue(any(issue.field == "file" for issue in raised.exception.issues))

    def test_xlsx_blank_rows_do_not_count_toward_measurement_row_limit(self):
        rows = [self.valid_rows()[0], [""] * len(SAMPLE_IMPORT_COLUMNS)]
        upload = self.workbook_upload(rows)

        with patch("materials.sample_import.SAMPLE_IMPORT_MAX_ROWS", 1):
            plan = prepare_sample_import(upload, self.user)

        self.assertEqual(plan.measurement_count, 1)

    def test_sparse_xlsx_buffers_only_nonblank_rows_and_preserves_row_numbers(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(SAMPLE_IMPORT_COLUMNS)
        for column, value in enumerate(self.valid_rows()[0], start=1):
            sheet.cell(row=4, column=column, value=value)
        sheet.cell(row=100, column=1).fill = PatternFill(
            fill_type="solid", start_color="FFFF0000", end_color="FFFF0000"
        )
        stream = io.BytesIO()
        workbook.save(stream)
        upload = SimpleUploadedFile(
            "samples.xlsx",
            stream.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        original = sample_import._rows_from_matrix

        with patch(
            "materials.sample_import._rows_from_matrix", wraps=original
        ) as parser:
            plan = prepare_sample_import(upload, self.user)

        matrix = parser.call_args.args[0]
        self.assertEqual(len(matrix), 2)
        self.assertEqual(plan.payload["samples"][0]["measurements"][0]["row_number"], 4)

    def test_prepare_accepts_same_sample_sources_in_different_order(self):
        second = Source.objects.create(
            owner=self.user,
            citation_key="IMP-2",
            title="Second import source",
            publication_status="published",
        )
        rows = self.valid_rows()
        rows[0][7] = "IMP-1;IMP-2"
        rows[1][7] = "IMP-2;IMP-1"

        plan = prepare_sample_import(self.upload(rows), self.user)

        self.assertEqual(
            plan.payload["samples"][0]["source_ids"], [self.source.pk, second.pk]
        )

    def test_prepare_rejects_conflicting_sampling_precision(self):
        rows = self.valid_rows()
        rows[0][1] = "2024"
        rows[1][1] = "2024-01-01"

        with self.assertRaises(SampleImportValidationError) as raised:
            prepare_sample_import(self.upload(rows), self.user)

        self.assertTrue(
            any(issue.field == "sampling_datetime" for issue in raised.exception.issues)
        )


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

    @override_settings(
        DEFAULT_MATERIALCOMPONENT_NAME="Import Must Not Create FM",
        DEFAULT_MATERIALCOMPONENTGROUP_NAME="Import Must Not Create TM",
        DEFAULT_OTHER_MATERIAL_NAME="Import Must Not Create Other",
    )
    def test_execute_does_not_seed_missing_default_vocabulary(self):
        plan = prepare_sample_import(self.upload(self.valid_rows()), self.user)

        execute_sample_import(plan.payload, self.user)

        self.assertFalse(
            MaterialComponent.objects.filter(name="Import Must Not Create FM").exists()
        )
        self.assertFalse(
            MaterialComponentGroup.objects.filter(
                name="Import Must Not Create TM"
            ).exists()
        )
        self.assertFalse(
            MaterialComponent.objects.filter(
                name="Import Must Not Create Other"
            ).exists()
        )

    def test_execute_does_not_keep_empty_default_composition(self):
        plan = prepare_sample_import(self.upload(self.valid_rows()), self.user)

        result = execute_sample_import(plan.payload, self.user)

        sample = result.samples[0]
        default_group = MaterialComponentGroup.objects.default()
        self.assertFalse(sample.compositions.filter(group=default_group).exists())
        sample.publication_status = "review"
        sample.save(update_fields=["publication_status"])
        sample.approve(user=self.user)
        self.assertEqual(sample.publication_status, "published")

    def test_execute_locks_series_during_import(self):
        distribution = TemporalDistribution.objects.create(
            owner=self.user,
            name="Locked import distribution",
            publication_status="published",
        )
        timestep = Timestep.objects.create(
            owner=self.user,
            name="Locked import timestep",
            distribution=distribution,
            publication_status="published",
        )
        series = self.material.sample_series.create(
            owner=self.user,
            name="Locked import series",
            publication_status="published",
        )
        series.temporal_distributions.add(distribution)
        rows = self.valid_rows()
        for row in rows:
            row[3] = series.name
            row[4] = timestep.name
        plan = prepare_sample_import(self.upload(rows), self.user)

        with CaptureQueriesContext(connection) as queries:
            execute_sample_import(plan.payload, self.user)

        self.assertTrue(
            any(
                "FOR UPDATE" in query["sql"].upper()
                and "materials_sampleseries" in query["sql"]
                for query in queries
            )
        )

    def test_execute_preserves_missing_basis_as_none(self):
        rows = self.valid_rows()
        for row in rows:
            row[12] = ""
        plan = prepare_sample_import(self.upload(rows), self.user)

        result = execute_sample_import(plan.payload, self.user)

        composition = result.samples[0].compositions.get(group=self.group)
        self.assertIsNone(composition.fractions_of)

    def test_blank_basis_survives_reload_update_and_sample_duplication(self):
        rows = self.valid_rows()
        for row in rows:
            row[12] = ""
        plan = prepare_sample_import(self.upload(rows), self.user)
        result = execute_sample_import(plan.payload, self.user)
        sample = result.samples[0]

        composition = Composition.objects.get(sample=sample, group=self.group)
        composition.order = 91
        composition.save()
        composition.refresh_from_db()
        self.assertIsNone(composition.fractions_of)

        duplicate = sample.duplicate(self.user)
        duplicate_composition = duplicate.compositions.get(group=self.group)
        self.assertIsNone(duplicate_composition.fractions_of)

    def test_execute_reconciles_default_group_basis(self):
        rows = self.valid_rows()
        default_group = MaterialComponentGroup.objects.default()
        default_group.owner = self.user
        default_group.publication_status = "published"
        default_group.save(update_fields=["owner", "publication_status"])
        for row in rows:
            row[8] = default_group.name
        plan = prepare_sample_import(self.upload(rows), self.user)

        result = execute_sample_import(plan.payload, self.user)

        composition = result.samples[0].compositions.get(group=default_group)
        self.assertEqual(composition.fractions_of, self.dry_matter)


class SampleImportViewTestCase(SampleImportPreparationTestCase):
    def setUp(self):
        self.client.force_login(self.user)

    def confirm_data(self):
        return {
            "action": "confirm",
            "preview_id": self.client.session["materials_sample_import_preview"][
                "preview_id"
            ],
        }

    def test_upload_form_explains_reference_rules(self):
        response = self.client.get(reverse("sample-import"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Required reference records")
        self.assertContains(response, "citation key")
        self.assertContains(response, "component group")
        self.assertContains(response, "basis component")
        self.assertContains(response, "weight-fraction unit")
        content = " ".join(response.content.decode().split())
        self.assertIn(
            "timestep's distribution must be attached to the selected series", content
        )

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

        response = self.client.post(reverse("sample-import"), self.confirm_data())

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

        response = self.client.post(reverse("sample-import"), self.confirm_data())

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

        response = self.client.post(reverse("sample-import"), self.confirm_data())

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

        response = self.client.post(reverse("sample-import"), self.confirm_data())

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

        response = self.client.post(reverse("sample-import"), self.confirm_data())

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Sample.objects.filter(name="Sample A").exists())

    def test_preview_displays_measurement_sources(self):
        Source.objects.create(
            owner=self.user,
            citation_key="MEAS-1",
            title="Measurement-only source",
            publication_status="published",
        )
        rows = self.valid_rows()
        for row in rows:
            row[16] = "MEAS-1"

        response = self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(rows)},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "MEAS-1")

    def test_confirm_rejects_stale_preview_identifier(self):
        self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(self.valid_rows())},
        )
        first_preview_id = self.client.session["materials_sample_import_preview"][
            "preview_id"
        ]
        rows = self.valid_rows()
        for row in rows:
            row[0] = "Sample B"
        self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(rows)},
        )

        response = self.client.post(
            reverse("sample-import"),
            {"action": "confirm", "preview_id": first_preview_id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Sample.objects.filter(name__in=["Sample A", "Sample B"]).exists()
        )

    def test_confirm_rejects_already_claimed_preview(self):
        self.client.post(
            reverse("sample-import"),
            {"action": "preview", "file": self.upload(self.valid_rows())},
        )
        data = self.confirm_data()
        cache.add(
            f"materials-sample-import-claim:{self.user.pk}:{data['preview_id']}",
            "claimed",
            timeout=60,
        )

        response = self.client.post(reverse("sample-import"), data)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Sample.objects.filter(name="Sample A").exists())
        self.assertContains(response, "already been submitted")

    def test_template_download_uses_strict_header(self):
        response = self.client.get(reverse("sample-import-template"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.content.decode().strip().split("\t"),
            list(SAMPLE_IMPORT_COLUMNS),
        )
