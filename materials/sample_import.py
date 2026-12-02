"""Strict table import for samples and component measurements.

The importer creates samples, their required internal composition settings,
and component measurements. Missing vocabulary or provenance objects are never
created implicitly: every referenced object must already exist and be readable
by the importing user.
"""

import csv
import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms import DateTimeField, DecimalField, IntegerField
from django.utils import timezone
from openpyxl import load_workbook

from bibliography.models import Source
from distributions.models import Timestep
from utils.object_management.models import get_default_owner
from utils.object_management.permissions import filter_queryset_for_user
from utils.object_management.services import (
    authorize_create,
    record_creation,
    validate_created_parent,
    validate_references,
)
from utils.properties.models import Unit

from .models import (
    AnalyticalMethod,
    ComponentMeasurement,
    Composition,
    Material,
    MaterialCategory,
    MaterialComponent,
    MaterialComponentGroup,
    Sample,
    SampleSeries,
    get_sample_substrate_category_name,
)

SAMPLE_IMPORT_VERSION = 1
SAMPLE_IMPORT_MAX_ROWS = 1000
SAMPLE_IMPORT_MAX_FILE_SIZE = 1024 * 1024
SAMPLE_IMPORT_MAX_XLSX_UNCOMPRESSED_SIZE = 20 * 1024 * 1024

SAMPLE_IMPORT_COLUMNS = (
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
)

REQUIRED_COLUMNS = frozenset(
    {
        "sample_name",
        "material",
        "component_group",
        "component",
        "average",
        "unit",
    }
)


@dataclass(frozen=True)
class SampleImportIssue:
    message: str
    row_number: int | None = None
    field: str | None = None


class SampleImportValidationError(ValidationError):
    def __init__(self, issues):
        self.issues = list(issues)
        super().__init__("The sample import file is invalid.")


@dataclass(frozen=True)
class ImportRow:
    row_number: int
    values: dict


@dataclass
class SampleImportPlan:
    payload: dict
    file_name: str
    row_count: int

    @property
    def sample_count(self):
        return len(self.payload["samples"])

    @property
    def measurement_count(self):
        return sum(len(sample["measurements"]) for sample in self.payload["samples"])


def _issue(issues, row_number, field, message):
    issues.append(
        SampleImportIssue(row_number=row_number, field=field, message=message)
    )


def _split_number_format_sections(number_format):
    sections = []
    current = []
    quoted = False
    bracket_depth = 0
    escaped = False
    for character in str(number_format):
        if escaped:
            current.append(character)
            escaped = False
        elif character == "\\":
            current.append(character)
            escaped = True
        elif character == '"':
            current.append(character)
            quoted = not quoted
        elif character == "[" and not quoted:
            bracket_depth += 1
            current.append(character)
        elif character == "]" and not quoted and bracket_depth:
            bracket_depth -= 1
            current.append(character)
        elif character == ";" and not quoted and not bracket_depth:
            sections.append("".join(current))
            current = []
        else:
            current.append(character)
    sections.append("".join(current))
    return sections


def _excel_serial(value):
    epoch = datetime(1899, 12, 30)
    return (value.replace(tzinfo=None) - epoch).total_seconds() / 86400


def _format_condition_matches(section, number):
    match = re.search(r"\[(<=|>=|<>|=|<|>)\s*(-?[0-9]+(?:\.[0-9]+)?)\]", section)
    if match is None:
        return None
    operator, raw_threshold = match.groups()
    threshold = float(raw_threshold)
    return {
        "<": number < threshold,
        "<=": number <= threshold,
        ">": number > threshold,
        ">=": number >= threshold,
        "=": number == threshold,
        "<>": number != threshold,
    }[operator]


def _active_number_format_section(number_format, value):
    sections = _split_number_format_sections(number_format)
    number = _excel_serial(value)
    if any(
        _format_condition_matches(section, number) is not None for section in sections
    ):
        for section in sections:
            matches = _format_condition_matches(section, number)
            if matches is None or matches:
                return section
        return sections[-1]
    if number < 0 and len(sections) > 1:
        return sections[1]
    if number == 0 and len(sections) > 2:
        return sections[2]
    return sections[0]


def _number_format_includes_time(number_format, value):
    if not number_format:
        return False
    section = _active_number_format_section(number_format, value)
    normalized = re.sub(r'"[^"]*"', "", section.lower())
    normalized = re.sub(r"\\.", "", normalized)
    normalized = re.sub(r"\[[^\]]*\]", "", normalized)
    return bool(re.search(r"[hs]", normalized))


def _text_cell(value, number_format=None):
    if value is None:
        return ""
    if isinstance(value, datetime):
        if value.time() == time(0, 0) and not _number_format_includes_time(
            number_format, value
        ):
            return value.date().isoformat()
        return value.replace(tzinfo=None).isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _header_issues(header):
    issues = []
    header_counts = Counter(header)
    duplicated = sorted(column for column, count in header_counts.items() if count > 1)
    if duplicated:
        issues.append(
            SampleImportIssue(
                field="file",
                message="Duplicate column header(s): " + ", ".join(duplicated),
            )
        )
    missing = [column for column in SAMPLE_IMPORT_COLUMNS if column not in header]
    extra = [column for column in header if column not in SAMPLE_IMPORT_COLUMNS]
    if missing:
        issues.append(
            SampleImportIssue(
                field="file",
                message="Missing column(s): " + ", ".join(missing),
            )
        )
    if extra:
        issues.append(
            SampleImportIssue(
                field="file",
                message="Unexpected column(s): " + ", ".join(extra),
            )
        )
    return issues


def _rows_from_matrix(matrix, row_numbers=None):
    matrix = list(matrix)
    if not matrix:
        raise SampleImportValidationError(
            [SampleImportIssue(field="file", message="The file is empty.")]
        )
    header = [str(cell or "").strip() for cell in matrix[0]]
    issues = _header_issues(header)
    if issues:
        raise SampleImportValidationError(issues)

    rows = []
    for matrix_index, cells in enumerate(matrix[1:], start=1):
        row_number = (
            row_numbers[matrix_index] if row_numbers is not None else matrix_index + 1
        )
        if len(cells) != len(header):
            _issue(
                issues,
                row_number,
                "file",
                f"Expected {len(header)} columns, found {len(cells)}.",
            )
            continue
        values = {
            column: (cells[index] or "").strip() for index, column in enumerate(header)
        }
        if not any(values.values()):
            continue
        rows.append(ImportRow(row_number=row_number, values=values))

    if len(rows) > SAMPLE_IMPORT_MAX_ROWS:
        _issue(
            issues,
            None,
            "file",
            f"The file contains {len(rows)} measurement rows; at most "
            f"{SAMPLE_IMPORT_MAX_ROWS} are allowed.",
        )
    if issues:
        raise SampleImportValidationError(issues)
    if not rows:
        raise SampleImportValidationError(
            [
                SampleImportIssue(
                    field="file", message="The file contains no measurement rows."
                )
            ]
        )
    return rows


def _blank_xlsx_row(row):
    return all(
        cell.value is None or (isinstance(cell.value, str) and not cell.value.strip())
        for cell in row
    )


def parse_sample_import_file(uploaded_file):
    """Parse a strict TSV or XLSX upload into normalized row dictionaries."""
    file_name = getattr(uploaded_file, "name", "") or ""
    lower_name = file_name.lower()
    size = getattr(uploaded_file, "size", None)
    if size is not None and size > SAMPLE_IMPORT_MAX_FILE_SIZE:
        raise SampleImportValidationError(
            [
                SampleImportIssue(
                    field="file",
                    message=(
                        "The file is too large; at most "
                        f"{SAMPLE_IMPORT_MAX_FILE_SIZE // 1024} KiB are allowed."
                    ),
                )
            ]
        )

    if lower_name.endswith(".tsv"):
        try:
            text = uploaded_file.read().decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise SampleImportValidationError(
                [
                    SampleImportIssue(
                        field="file", message="The TSV file must be UTF-8 encoded."
                    )
                ]
            ) from exc
        matrix = csv.reader(io.StringIO(text), delimiter="\t")
        return _rows_from_matrix(matrix)

    if lower_name.endswith(".xlsx"):
        try:
            with zipfile.ZipFile(uploaded_file) as archive:
                uncompressed_size = sum(info.file_size for info in archive.infolist())
            if uncompressed_size > SAMPLE_IMPORT_MAX_XLSX_UNCOMPRESSED_SIZE:
                raise SampleImportValidationError(
                    [
                        SampleImportIssue(
                            field="file",
                            message="The XLSX file expands beyond the size limit.",
                        )
                    ]
                )
            uploaded_file.seek(0)
            workbook = load_workbook(uploaded_file, read_only=True, data_only=True)
            sheet = workbook.active
            if sheet.max_column and sheet.max_column > len(SAMPLE_IMPORT_COLUMNS):
                raise SampleImportValidationError(
                    [
                        SampleImportIssue(
                            field="file",
                            message="The XLSX file contains unexpected columns.",
                        )
                    ]
                )
            matrix = []
            row_numbers = []
            measurement_row_count = 0
            for row_number, row in enumerate(
                sheet.iter_rows(values_only=False, max_col=len(SAMPLE_IMPORT_COLUMNS)),
                start=1,
            ):
                if row_number > 1 and _blank_xlsx_row(row):
                    continue
                cells = [_text_cell(cell.value, cell.number_format) for cell in row]
                if row_number > 1:
                    measurement_row_count += 1
                if measurement_row_count > SAMPLE_IMPORT_MAX_ROWS:
                    raise SampleImportValidationError(
                        [
                            SampleImportIssue(
                                field="file",
                                message=(
                                    f"The file contains more than {SAMPLE_IMPORT_MAX_ROWS} "
                                    "measurement rows."
                                ),
                            )
                        ]
                    )
                matrix.append(cells)
                row_numbers.append(row_number)
        except SampleImportValidationError:
            raise
        except Exception as exc:
            raise SampleImportValidationError(
                [
                    SampleImportIssue(
                        field="file", message="The XLSX file could not be read."
                    )
                ]
            ) from exc
        return _rows_from_matrix(matrix, row_numbers=row_numbers)

    raise SampleImportValidationError(
        [
            SampleImportIssue(
                field="file",
                message="Upload a .tsv or .xlsx file using the BRIT sample import template.",
            )
        ]
    )


def _visible_queryset(model, user):
    return filter_queryset_for_user(model.objects.all(), user)


class ReferenceResolver:
    def __init__(self, user):
        self.user = user
        self._cache = {}

    @staticmethod
    def _id_lookup(token):
        match = re.fullmatch(r"id:([1-9][0-9]*)", token.strip())
        return int(match.group(1)) if match else None

    def _lookup(self, kind, queryset, token):
        cache_key = (kind, token.casefold())
        if cache_key in self._cache:
            return self._cache[cache_key]
        object_id = self._id_lookup(token)
        if object_id is not None:
            objects = list(queryset.filter(pk=object_id)[:2])
        else:
            objects = list(queryset.filter(name__iexact=token)[:2])
        self._cache[cache_key] = objects
        return objects

    def resolve(self, model, token, *, kind=None, queryset=None):
        token = (token or "").strip()
        if not token:
            return None
        queryset = (
            queryset if queryset is not None else _visible_queryset(model, self.user)
        )
        kind = kind or model._meta.model_name
        objects = self._lookup(kind, queryset, token)
        if len(objects) == 1:
            return objects[0]
        return None

    def resolve_with_issue(
        self,
        issues,
        row_number,
        field,
        model,
        token,
        *,
        label,
        queryset=None,
        required=False,
    ):
        token = (token or "").strip()
        if not token:
            if required:
                _issue(issues, row_number, field, f"{label} is required.")
            return None
        obj = self.resolve(
            model,
            token,
            queryset=queryset,
        )
        if obj is None:
            object_id = self._id_lookup(token)
            if object_id is None:
                visible = (
                    queryset
                    if queryset is not None
                    else _visible_queryset(model, self.user)
                )
                count = visible.filter(name__iexact=token).count()
                if count > 1:
                    _issue(
                        issues,
                        row_number,
                        field,
                        f"{label} '{token}' is ambiguous; use 'id:<primary key>'.",
                    )
                    return None
            _issue(
                issues,
                row_number,
                field,
                f"{label} '{token}' does not exist or is not accessible.",
            )
        return obj

    def resolve_source(self, issues, row_number, field, token):
        token = (token or "").strip()
        if not token:
            return None
        queryset = _visible_queryset(Source, self.user)
        object_id = self._id_lookup(token)
        if object_id is not None:
            objects = list(queryset.filter(pk=object_id)[:2])
        else:
            objects = list(
                queryset.filter(citation_key__iexact=token).union(
                    queryset.filter(title__iexact=token)
                )[:2]
            )
        if len(objects) == 1:
            return objects[0]
        if len(objects) > 1:
            _issue(
                issues,
                row_number,
                field,
                f"Source '{token}' is ambiguous; use 'id:<primary key>'.",
            )
        else:
            _issue(
                issues,
                row_number,
                field,
                f"Source '{token}' does not exist or is not accessible.",
            )
        return None

    def resolve_sources(self, issues, row_number, field, value):
        sources = []
        seen = set()
        for token in (value or "").split(";"):
            token = token.strip()
            if not token:
                continue
            source = self.resolve_source(issues, row_number, field, token)
            if source is not None and source.pk not in seen:
                sources.append(source)
                seen.add(source.pk)
        return sources


def parse_sampling_datetime(value):
    """Parse the sample workspace date formats and return datetime/precision."""
    value = (value or "").strip()
    if not value:
        return None, ""
    if re.fullmatch(r"[0-9]{4}", value):
        precision = "year"
        value += "-01-01"
    elif re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        precision = "date"
    elif re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}"
        r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?",
        value,
    ):
        precision = "time"
    else:
        raise ValidationError(
            "Enter a year (2024), date (2024-08-27), "
            "or date and time (2024-08-27 14:30)."
        )
    with timezone.override(timezone.get_default_timezone()):
        parsed = DateTimeField().clean(value)
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_default_timezone())
    return parsed, precision


_DECIMAL_FIELD = DecimalField(max_digits=20, decimal_places=10)
_INTEGER_FIELD = IntegerField(min_value=1)


def _parse_decimal(
    issues, row_number, field, value, *, required=False, minimum_zero=False
):
    value = (value or "").strip()
    if not value:
        if required:
            _issue(issues, row_number, field, "This value is required.")
        return None
    try:
        parsed = _DECIMAL_FIELD.clean(value)
    except ValidationError as exc:
        _issue(issues, row_number, field, exc.messages[0])
        return None
    if not parsed.is_finite():
        _issue(issues, row_number, field, "Enter a finite number.")
        return None
    if minimum_zero and parsed < 0:
        _issue(issues, row_number, field, "The value cannot be negative.")
        return None
    return parsed


def _parse_sample_size(issues, row_number, value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return _INTEGER_FIELD.clean(value)
    except ValidationError as exc:
        _issue(issues, row_number, "sample_size", exc.messages[0])
        return None


def _display_source(source):
    return source.citation_key or source.title


def _sample_material_queryset(user):
    queryset = _visible_queryset(Material, user)
    substrate_category = (
        MaterialCategory.objects.filter(name=get_sample_substrate_category_name())
        .order_by("pk")
        .first()
    )
    if substrate_category is None:
        return queryset.none()
    return queryset.filter(categories=substrate_category).distinct()


def prepare_sample_import(uploaded_file, user):
    """Parse and validate an upload without writing anything to the database."""
    rows = parse_sample_import_file(uploaded_file)
    resolver = ReferenceResolver(user)
    issues = []
    prepared_rows = []

    material_queryset = _sample_material_queryset(user)

    for row in rows:
        values = {key: (value or "").strip() for key, value in row.values.items()}
        row_number = row.row_number

        for field in sorted(REQUIRED_COLUMNS):
            if not values.get(field):
                _issue(issues, row_number, field, "This field is required.")

        sample_name = values["sample_name"]
        if len(sample_name) > 255:
            _issue(issues, row_number, "sample_name", "Use at most 255 characters.")
        if len(values["location"]) > 511:
            _issue(issues, row_number, "location", "Use at most 511 characters.")

        try:
            sampling_datetime, datetime_precision = parse_sampling_datetime(
                values["sampling_datetime"]
            )
        except ValidationError as exc:
            sampling_datetime, datetime_precision = None, ""
            _issue(issues, row_number, "sampling_datetime", exc.messages[0])

        material = resolver.resolve_with_issue(
            issues,
            row_number,
            "material",
            Material,
            values["material"],
            label="Material",
            queryset=material_queryset,
            required=True,
        )
        series = resolver.resolve_with_issue(
            issues,
            row_number,
            "series",
            SampleSeries,
            values["series"],
            label="Sample series",
        )
        timestep = resolver.resolve_with_issue(
            issues,
            row_number,
            "timestep",
            Timestep,
            values["timestep"],
            label="Timestep",
        )
        sample_sources = resolver.resolve_sources(
            issues, row_number, "sample_sources", values["sample_sources"]
        )

        group = resolver.resolve_with_issue(
            issues,
            row_number,
            "component_group",
            MaterialComponentGroup,
            values["component_group"],
            label="Component group",
            required=True,
        )
        component = resolver.resolve_with_issue(
            issues,
            row_number,
            "component",
            MaterialComponent,
            values["component"],
            label="Component",
            required=True,
        )
        basis_component = resolver.resolve_with_issue(
            issues,
            row_number,
            "basis_component",
            MaterialComponent,
            values["basis_component"],
            label="Basis component",
        )
        analytical_method = resolver.resolve_with_issue(
            issues,
            row_number,
            "analytical_method",
            AnalyticalMethod,
            values["analytical_method"],
            label="Analytical method",
        )
        unit = resolver.resolve_with_issue(
            issues,
            row_number,
            "unit",
            Unit,
            values["unit"],
            label="Unit",
            required=True,
        )
        if unit is not None and not unit.is_weight_fraction:
            _issue(
                issues,
                row_number,
                "unit",
                "Component measurements require a weight-fraction unit.",
            )

        average = _parse_decimal(
            issues,
            row_number,
            "average",
            values["average"],
            required=True,
            minimum_zero=True,
        )
        standard_deviation = _parse_decimal(
            issues,
            row_number,
            "standard_deviation",
            values["standard_deviation"],
            minimum_zero=True,
        )
        sample_size = _parse_sample_size(issues, row_number, values["sample_size"])
        measurement_sources = resolver.resolve_sources(
            issues,
            row_number,
            "measurement_sources",
            values["measurement_sources"],
        )

        if timestep is not None and series is None:
            _issue(
                issues,
                row_number,
                "timestep",
                "A timestep requires a sample series.",
            )
        if (
            series is not None
            and material is not None
            and series.material_id != material.pk
        ):
            _issue(
                issues,
                row_number,
                "material",
                "The material must match the material of the selected series.",
            )
        if (
            series is not None
            and timestep is not None
            and not series.temporal_distributions.filter(
                pk=timestep.distribution_id
            ).exists()
        ):
            _issue(
                issues,
                row_number,
                "timestep",
                "The timestep is not part of the selected series distribution.",
            )

        prepared_rows.append(
            {
                "row_number": row_number,
                "sample_name": sample_name,
                "sampling_datetime": sampling_datetime,
                "datetime_precision": datetime_precision,
                "material": material,
                "series": series,
                "timestep": timestep,
                "location": values["location"],
                "description": values["description"],
                "sample_sources": sample_sources,
                "group": group,
                "component": component,
                "average": average,
                "unit": unit,
                "basis_component": basis_component,
                "analytical_method": analytical_method,
                "standard_deviation": standard_deviation,
                "sample_size": sample_size,
                "measurement_sources": measurement_sources,
            }
        )

    grouped = {}
    measurement_keys = {}
    for prepared in prepared_rows:
        sample_name = prepared["sample_name"]
        if not sample_name:
            continue
        metadata = {
            "sampling_datetime": prepared["sampling_datetime"],
            "datetime_precision": prepared["datetime_precision"],
            "material": prepared["material"].pk if prepared["material"] else None,
            "series": prepared["series"].pk if prepared["series"] else None,
            "timestep": prepared["timestep"].pk if prepared["timestep"] else None,
            "location": prepared["location"],
            "description": prepared["description"],
            "sample_sources": tuple(
                sorted(source.pk for source in prepared["sample_sources"])
            ),
        }
        if sample_name not in grouped:
            grouped[sample_name] = {"metadata": metadata, "rows": []}
        else:
            existing = grouped[sample_name]["metadata"]
            field_map = {
                "sampling_datetime": "sampling_datetime",
                "datetime_precision": "sampling_datetime",
                "material": "material",
                "series": "series",
                "timestep": "timestep",
                "location": "location",
                "description": "description",
                "sample_sources": "sample_sources",
            }
            for key, field in field_map.items():
                if metadata[key] != existing[key]:
                    _issue(
                        issues,
                        prepared["row_number"],
                        field,
                        "Rows for the same sample must use the same value.",
                    )
        grouped[sample_name]["rows"].append(prepared)

        measurement_key = (
            sample_name,
            prepared["group"].pk if prepared["group"] else None,
            prepared["component"].pk if prepared["component"] else None,
            prepared["basis_component"].pk if prepared["basis_component"] else None,
            prepared["analytical_method"].pk if prepared["analytical_method"] else None,
        )
        if measurement_key in measurement_keys:
            _issue(
                issues,
                prepared["row_number"],
                "component",
                "Duplicate measurement for this sample, group, component, basis, and method.",
            )
        else:
            measurement_keys[measurement_key] = prepared["row_number"]

    if issues:
        raise SampleImportValidationError(issues)

    samples = []
    for sample_name, group_data in grouped.items():
        first_row = group_data["rows"][0]
        sample_source_ids = [source.pk for source in first_row["sample_sources"]]
        measurements = []
        for prepared in group_data["rows"]:
            measurements.append(
                {
                    "row_number": prepared["row_number"],
                    "group_id": prepared["group"].pk,
                    "group_label": str(prepared["group"]),
                    "component_id": prepared["component"].pk,
                    "component_label": str(prepared["component"]),
                    "average": str(prepared["average"]),
                    "unit_id": prepared["unit"].pk,
                    "unit_label": str(prepared["unit"]),
                    "basis_component_id": (
                        prepared["basis_component"].pk
                        if prepared["basis_component"]
                        else None
                    ),
                    "basis_component_label": (
                        str(prepared["basis_component"])
                        if prepared["basis_component"]
                        else ""
                    ),
                    "analytical_method_id": (
                        prepared["analytical_method"].pk
                        if prepared["analytical_method"]
                        else None
                    ),
                    "analytical_method_label": (
                        str(prepared["analytical_method"])
                        if prepared["analytical_method"]
                        else ""
                    ),
                    "standard_deviation": (
                        str(prepared["standard_deviation"])
                        if prepared["standard_deviation"] is not None
                        else None
                    ),
                    "sample_size": prepared["sample_size"],
                    "source_ids": [
                        source.pk for source in prepared["measurement_sources"]
                    ],
                    "source_labels": [
                        _display_source(source)
                        for source in prepared["measurement_sources"]
                    ],
                }
            )
        samples.append(
            {
                "name": sample_name,
                "sampling_datetime": (
                    first_row["sampling_datetime"].isoformat()
                    if first_row["sampling_datetime"]
                    else None
                ),
                "datetime_precision": first_row["datetime_precision"],
                "material_id": first_row["material"].pk,
                "material_label": str(first_row["material"]),
                "series_id": first_row["series"].pk if first_row["series"] else None,
                "series_label": str(first_row["series"]) if first_row["series"] else "",
                "timestep_id": (
                    first_row["timestep"].pk if first_row["timestep"] else None
                ),
                "timestep_label": (
                    str(first_row["timestep"]) if first_row["timestep"] else ""
                ),
                "standalone": first_row["series"] is None,
                "location": first_row["location"],
                "description": first_row["description"],
                "source_ids": sample_source_ids,
                "source_labels": [
                    _display_source(source) for source in first_row["sample_sources"]
                ],
                "measurements": measurements,
            }
        )

    payload = {"version": SAMPLE_IMPORT_VERSION, "samples": samples}
    return SampleImportPlan(
        payload=payload,
        file_name=getattr(uploaded_file, "name", "") or "upload",
        row_count=len(rows),
    )


@dataclass
class SampleImportResult:
    samples: list
    measurement_count: int

    @property
    def sample_count(self):
        return len(self.samples)


def _payload_error(message, *, row_number=None, field=None):
    return SampleImportValidationError(
        [SampleImportIssue(row_number=row_number, field=field, message=message)]
    )


def _object_by_id(model, object_id, user, *, queryset=None):
    if object_id is None:
        return None
    queryset = queryset if queryset is not None else _visible_queryset(model, user)
    return queryset.filter(pk=object_id).first()


def _required_object(
    model,
    object_id,
    user,
    *,
    label,
    row_number,
    field,
    queryset=None,
):
    obj = _object_by_id(model, object_id, user, queryset=queryset)
    if obj is None:
        raise _payload_error(
            f"{label} no longer exists or is not accessible.",
            row_number=row_number,
            field=field,
        )
    return obj


def _sources_by_ids(source_ids, user, *, row_number, field):
    sources = []
    for source_id in source_ids:
        source = _object_by_id(Source, source_id, user)
        if source is None:
            raise _payload_error(
                "A referenced source no longer exists or is not accessible.",
                row_number=row_number,
                field=field,
            )
        sources.append(source)
    return sources


def _parse_payload_datetime(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_default_timezone())
    return parsed


def _measurement_fractions_of(measurement_rows):
    """Choose the composition basis using the same rule as the sample UI."""
    other_name = getattr(settings, "DEFAULT_OTHER_MATERIAL_NAME", "Other")
    other_component = MaterialComponent.objects.filter(
        name=other_name, owner=get_default_owner()
    ).first()
    other_id = other_component.pk if other_component is not None else None
    basis_ids = set()
    for row in measurement_rows:
        component = row["component"]
        if component.pk != other_id and not component.is_aggregate:
            basis_ids.add(row["basis_component"].pk if row["basis_component"] else None)
    if len(basis_ids) == 1 and None not in basis_ids:
        return MaterialComponent.objects.get(pk=next(iter(basis_ids)))
    return None


def _load_execution_row(measurement_data, user, row_number):
    group = _required_object(
        MaterialComponentGroup,
        measurement_data.get("group_id"),
        user,
        label="The component group",
        row_number=row_number,
        field="component_group",
    )
    component = _required_object(
        MaterialComponent,
        measurement_data.get("component_id"),
        user,
        label="The component",
        row_number=row_number,
        field="component",
    )
    unit = _required_object(
        Unit,
        measurement_data.get("unit_id"),
        user,
        label="The unit",
        row_number=row_number,
        field="unit",
    )
    if not unit.is_weight_fraction:
        raise _payload_error(
            "Component measurements require a weight-fraction unit.",
            row_number=row_number,
            field="unit",
        )
    basis_component = None
    if measurement_data.get("basis_component_id") is not None:
        basis_component = _required_object(
            MaterialComponent,
            measurement_data.get("basis_component_id"),
            user,
            label="The basis component",
            row_number=row_number,
            field="basis_component",
        )
    analytical_method = None
    if measurement_data.get("analytical_method_id") is not None:
        analytical_method = _required_object(
            AnalyticalMethod,
            measurement_data.get("analytical_method_id"),
            user,
            label="The analytical method",
            row_number=row_number,
            field="analytical_method",
        )
    try:
        average = Decimal(str(measurement_data.get("average")))
    except (InvalidOperation, TypeError):
        raise _payload_error(
            "Enter a valid measurement value.",
            row_number=row_number,
            field="average",
        ) from None
    if not average.is_finite() or average < 0:
        raise _payload_error(
            "The measurement value cannot be negative.",
            row_number=row_number,
            field="average",
        )
    standard_deviation = measurement_data.get("standard_deviation")
    if standard_deviation is not None:
        try:
            standard_deviation = Decimal(str(standard_deviation))
        except (InvalidOperation, TypeError):
            raise _payload_error(
                "Enter a valid standard deviation.",
                row_number=row_number,
                field="standard_deviation",
            ) from None
        if not standard_deviation.is_finite() or standard_deviation < 0:
            raise _payload_error(
                "The standard deviation cannot be negative.",
                row_number=row_number,
                field="standard_deviation",
            )
    return {
        "row_number": row_number,
        "group": group,
        "component": component,
        "average": average,
        "unit": unit,
        "basis_component": basis_component,
        "analytical_method": analytical_method,
        "standard_deviation": standard_deviation,
        "sample_size": measurement_data.get("sample_size"),
        "sources": _sources_by_ids(
            measurement_data.get("source_ids") or [],
            user,
            row_number=row_number,
            field="measurement_sources",
        ),
    }


def execute_sample_import(payload, user):
    """Execute a validated import plan atomically through governed writes."""
    if payload.get("version") != SAMPLE_IMPORT_VERSION:
        raise _payload_error("The import preview has expired; upload the file again.")

    created_samples = []
    measurement_count = 0
    with transaction.atomic():
        actor = authorize_create(user, Sample)
        indexed_samples = sorted(
            enumerate(payload.get("samples") or []),
            key=lambda item: (
                item[1].get("series_id") is not None,
                item[1].get("series_id") or 0,
                item[0],
            ),
        )
        locked_series = {}
        for original_index, sample_data in indexed_samples:
            measurements = sample_data.get("measurements") or []
            first_row_number = (
                measurements[0].get("row_number") if measurements else None
            )
            material = _required_object(
                Material,
                sample_data.get("material_id"),
                user,
                label="The material",
                row_number=first_row_number,
                field="material",
                queryset=_sample_material_queryset(user),
            )
            series = None
            if sample_data.get("series_id") is not None:
                series_id = sample_data["series_id"]
                if series_id not in locked_series:
                    locked_series[series_id] = (
                        SampleSeries._base_manager.select_for_update()
                        .filter(pk=series_id)
                        .first()
                    )
                series = _required_object(
                    SampleSeries,
                    sample_data.get("series_id"),
                    user,
                    label="The sample series",
                    row_number=first_row_number,
                    field="series",
                )
                series = locked_series.get(series.pk) or series
            timestep = None
            if sample_data.get("timestep_id") is not None:
                timestep = _required_object(
                    Timestep,
                    sample_data.get("timestep_id"),
                    user,
                    label="The timestep",
                    row_number=first_row_number,
                    field="timestep",
                )
            if timestep is not None and series is None:
                raise _payload_error(
                    "A timestep requires a sample series.",
                    row_number=first_row_number,
                    field="timestep",
                )
            if (
                series is not None
                and timestep is not None
                and not series.temporal_distributions.filter(
                    pk=timestep.distribution_id
                ).exists()
            ):
                raise _payload_error(
                    "The timestep is not part of the selected series distribution.",
                    row_number=first_row_number,
                    field="timestep",
                )
            sample_sources = _sources_by_ids(
                sample_data.get("source_ids") or [],
                user,
                row_number=first_row_number,
                field="sample_sources",
            )
            measurement_rows = [
                _load_execution_row(
                    measurement_data,
                    user,
                    measurement_data.get("row_number"),
                )
                for measurement_data in measurements
            ]
            if not measurement_rows:
                raise _payload_error(
                    "Every imported sample requires at least one measurement.",
                    row_number=first_row_number,
                    field="component",
                )

            validate_references(
                actor,
                {
                    "material": material,
                    "series": series,
                    "timestep": timestep,
                    "sources": sample_sources,
                },
            )
            sample = Sample(
                owner=actor,
                name=sample_data.get("name") or "",
                material=material,
                datetime=_parse_payload_datetime(sample_data.get("sampling_datetime")),
                datetime_precision=sample_data.get("datetime_precision") or "",
                location=sample_data.get("location") or "",
                description=sample_data.get("description") or "",
                series=series,
                standalone=series is None,
                timestep=timestep,
            )
            sample.full_clean()
            sample._skip_default_composition = True
            sample.save()
            sample.sources.set(sample_sources)

            rows_by_group = {}
            for measurement_row in measurement_rows:
                rows_by_group.setdefault(measurement_row["group"], []).append(
                    measurement_row
                )
            for group, group_rows in rows_by_group.items():
                composition_actor = authorize_create(actor, Composition, parent=sample)
                fractions_of = _measurement_fractions_of(group_rows)
                references = {"group": group}
                if fractions_of is not None:
                    references["fractions_of"] = fractions_of
                validate_references(composition_actor, references)
                composition = sample.compositions.filter(group=group).first()
                if composition is None:
                    composition = Composition(
                        owner=composition_actor,
                        sample=sample,
                        group=group,
                        fractions_of=fractions_of,
                    )
                    composition.save()
                    validate_created_parent(composition, parent=sample)
                elif composition.fractions_of_id != (
                    fractions_of.pk if fractions_of is not None else None
                ):
                    composition.fractions_of = fractions_of
                    composition.save(update_fields=["fractions_of"])

            record_creation(actor, sample)

            for measurement_row in measurement_rows:
                measurement_actor = authorize_create(
                    actor, ComponentMeasurement, parent=sample
                )
                validate_references(
                    measurement_actor,
                    {
                        "group": measurement_row["group"],
                        "component": measurement_row["component"],
                        "basis_component": measurement_row["basis_component"],
                        "analytical_method": measurement_row["analytical_method"],
                        "unit": measurement_row["unit"],
                        "sources": measurement_row["sources"],
                    },
                )
                measurement = ComponentMeasurement(
                    owner=measurement_actor,
                    sample=sample,
                    group=measurement_row["group"],
                    component=measurement_row["component"],
                    average=measurement_row["average"],
                    unit=measurement_row["unit"],
                    basis_component=measurement_row["basis_component"],
                    analytical_method=measurement_row["analytical_method"],
                    standard_deviation=measurement_row["standard_deviation"],
                    sample_size=measurement_row["sample_size"],
                )
                measurement.full_clean()
                measurement.save()
                measurement.sources.set(measurement_row["sources"])
                validate_created_parent(measurement, parent=sample)
                record_creation(measurement_actor, measurement)
                measurement_count += 1
            created_samples.append((original_index, sample))

    return SampleImportResult(
        samples=[sample for _, sample in sorted(created_samples)],
        measurement_count=measurement_count,
    )
