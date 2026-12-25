import datetime
import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from django.core.exceptions import BadRequest, ImproperlyConfigured
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.http import Http404, QueryDict

from maps.filters import NutsRegionFilterSet
from maps.models import NutsRegion
from maps.registry import get_source_domain_dataset_runtime_compatibility

LEGACY_DATASET_RUNTIME_COMPATIBILITY = {
    "NutsRegion": {
        "model": NutsRegion,
        "filterset_class": NutsRegionFilterSet,
        "template_name": "nuts_region_map.html",
        "features_api_basename": "api-nuts-region",
        "apply_user_visibility_filter": True,
    }
}

IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# The hyphen keeps this lookup distinct from every valid column name.
FEATURE_ID_PARAM = "feature-id"
MAX_LOCAL_RELATION_ROWS = 1000
MAX_LOCAL_RELATION_FILTER_OPTIONS = 100
MAX_LOCAL_RELATION_FILTER_SEARCH_RESULTS = 50

INTEGER_DATA_TYPES = {"smallint", "integer", "bigint"}
DECIMAL_DATA_TYPES = {"numeric", "real", "double precision"}
DATE_DATA_TYPES = {"date"}
TIMESTAMP_DATA_TYPES = {"timestamp without time zone", "timestamp with time zone"}
BOOLEAN_DATA_TYPES = {"boolean"}
BOOLEAN_FILTER_VALUES = {"true": True, "false": False}
RANGE_FILTER_VALUE_TYPES = {"integer", "decimal", "date", "timestamp"}
RANGE_FILTER_SUFFIXES = (("_min", ">="), ("_max", "<="))
MAX_LOCAL_RELATION_FILTER_SEARCH_LENGTH = 100


@dataclass(frozen=True)
class LocalRelationFilterSpec:
    column_name: str
    kind: str
    value_type: str
    options: tuple = ()
    minimum: object = None
    maximum: object = None

    @property
    def is_range(self):
        return self.kind in {"range", "date_range"}


def get_filter_value_type(data_type):
    if data_type in INTEGER_DATA_TYPES:
        return "integer"
    if data_type in DECIMAL_DATA_TYPES:
        return "decimal"
    if data_type in DATE_DATA_TYPES:
        return "date"
    if data_type in TIMESTAMP_DATA_TYPES:
        return "timestamp"
    if data_type in BOOLEAN_DATA_TYPES:
        return "boolean"
    return "text"


def parse_filter_value(column_name, value_type, value):
    try:
        if value_type == "integer":
            return int(value)
        if value_type == "decimal":
            parsed = Decimal(value)
            if not parsed.is_finite():
                raise InvalidOperation
            return parsed
        if value_type == "date":
            return datetime.date.fromisoformat(value)
        if value_type == "timestamp":
            return datetime.datetime.fromisoformat(value)
        if value_type == "boolean":
            return BOOLEAN_FILTER_VALUES[value.lower()]
    except (ValueError, InvalidOperation, KeyError) as err:
        raise BadRequest(f"Invalid filter value for {column_name}: {value!r}.") from err
    return value


def _get_query_param_values(query_params, name):
    if isinstance(query_params, QueryDict):
        values = query_params.getlist(name)
    else:
        values = [query_params.get(name)]
    return [value for value in values if value is not None and value.strip() != ""]


def feature_id_parameter(query_params, filterable_columns):
    """Accept old ?id= links only where id is not a configured column filter."""
    if (
        query_params
        and "id" in query_params
        and "id" not in filterable_columns
        and not _get_query_param_values(query_params, FEATURE_ID_PARAM)
    ):
        return "id"
    return FEATURE_ID_PARAM


@dataclass(frozen=True)
class DatasetRuntimeAdapter:
    dataset: object
    runtime_model_name: str
    model: type
    filterset_class: type
    template_name: str
    features_api_basename: str
    apply_user_visibility_filter: bool = True

    def configure_view(self, view, *, template_name=None):
        view.model = self.model
        view.filterset_class = self.filterset_class
        view.template_name = template_name or self.template_name
        view.apply_user_visibility_filter = self.apply_user_visibility_filter
        view.model_name = self.runtime_model_name
        view.features_layer_api_basename = self.features_api_basename

    def get_visible_column_policies(self):
        return list(
            self.dataset.column_policies.filter(is_visible=True).order_by("column_name")
        )

    def get_filterable_column_policies(self):
        return list(
            self.dataset.column_policies.filter(is_filterable=True).order_by(
                "column_name"
            )
        )

    @staticmethod
    def get_policy_label(policy):
        return policy.display_label or policy.column_name.replace("_", " ").title()

    @staticmethod
    def get_column_value(obj, column_name):
        value = obj
        for attr in column_name.split("__"):
            value = getattr(value, attr, None)
            if value is None:
                return ""
        return value


class LocalRelationRecord:
    def __init__(self, pk, label, values):
        self.pk = pk
        self._label = label
        self._values = values

    def __getattr__(self, name):
        try:
            return self._values[name]
        except KeyError as err:
            raise AttributeError(name) from err

    def __str__(self):
        return str(self._label or self.pk)


@dataclass(frozen=True)
class LocalRelationTableRows:
    """Django Paginator asks for a count and one bounded slice per page."""

    adapter: "LocalRelationDatasetRuntimeAdapter"
    query_params: QueryDict
    feature_id: object = None

    def count(self):
        return self.adapter.get_record_count(
            query_params=self.query_params, pk=self.feature_id
        )

    def __getitem__(self, page):
        if not isinstance(page, slice) or page.stop is None or page.step is not None:
            raise TypeError("Expected a bounded page slice.")
        start = page.start or 0
        return list(
            self.adapter._iter_records(
                query_params=self.query_params,
                pk=self.feature_id,
                limit=page.stop - start,
                offset=start,
            )
        )


@dataclass(frozen=True)
class LocalRelationDatasetRuntimeAdapter:
    dataset: object
    runtime_configuration: object
    uses_local_relation: bool = True
    apply_user_visibility_filter: bool = False

    def __post_init__(self):
        missing_fields = [
            field_name
            for field_name in (
                "schema_name",
                "relation_name",
                "geometry_column",
                "primary_key_column",
            )
            if not getattr(self.runtime_configuration, field_name)
        ]
        if missing_fields:
            raise ImproperlyConfigured(
                "Local relation dataset runtime configuration is missing: "
                f"{', '.join(missing_fields)}."
            )
        self._validate_identifier(self.runtime_configuration.schema_name)
        self._validate_identifier(self.runtime_configuration.relation_name)
        self._validate_identifier(self.runtime_configuration.geometry_column)
        self._validate_identifier(self.runtime_configuration.primary_key_column)
        if self.runtime_configuration.label_field:
            self._validate_identifier(self.runtime_configuration.label_field)

    @staticmethod
    def _validate_identifier(identifier):
        if not IDENTIFIER_PATTERN.fullmatch(identifier):
            raise ImproperlyConfigured(
                f"Invalid local relation identifier: {identifier}."
            )

    @property
    def relation_identifier(self):
        return ".".join(
            [
                connection.ops.quote_name(self.runtime_configuration.schema_name),
                connection.ops.quote_name(self.runtime_configuration.relation_name),
            ]
        )

    @property
    def features_api_basename(self):
        return self.runtime_configuration.features_api_basename

    def configure_view(self, view, *, template_name=None):
        view.model = None
        view.filterset_class = None
        view.template_name = template_name or "filtered_map.html"
        view.apply_user_visibility_filter = self.apply_user_visibility_filter
        view.model_name = ""
        view.features_layer_api_basename = self.features_api_basename

    def get_visible_column_policies(self):
        return list(
            self.dataset.column_policies.filter(is_visible=True).order_by("column_name")
        )

    def get_filterable_column_names(self):
        return set(
            self.dataset.column_policies.filter(is_filterable=True).values_list(
                "column_name", flat=True
            )
        )

    def get_filterable_column_policies(self):
        return list(
            self.dataset.column_policies.filter(is_filterable=True).order_by(
                "column_name"
            )
        )

    def get_filter_specs(self):
        self._validate_configured_columns()
        value_types = self._get_filter_value_types()
        return {
            column_name: self._build_filter_spec(
                column_name,
                value_type,
                supports_range=bool(
                    self._get_range_param_names(column_name, value_types)
                ),
            )
            for column_name, value_type in value_types.items()
        }

    def get_filter_query_param_names(self):
        value_types = self._get_filter_value_types()
        names = {FEATURE_ID_PARAM, "id", *value_types}
        for column_name in value_types:
            names.update(self._get_range_param_names(column_name, value_types))
        return names

    def get_feature_id_from_query(self, query_params):
        if FEATURE_ID_PARAM not in query_params and "id" not in query_params:
            return None
        name = feature_id_parameter(query_params, self.get_filterable_column_names())
        values = _get_query_param_values(query_params, name)
        if not values:
            return None
        primary_key = self.runtime_configuration.primary_key_column
        for column in self._get_existing_columns():
            if column["column_name"] == primary_key:
                value_type = get_filter_value_type(column["data_type"])
                return parse_filter_value(name, value_type, values[-1])
        raise ImproperlyConfigured(f"Missing primary key column: {primary_key}.")

    def search_filter_values(self, column_name, query):
        if column_name not in self.get_filterable_column_names():
            raise Http404("Column is not filterable.")
        self._validate_configured_columns()
        quoted_column = connection.ops.quote_name(column_name)
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        sql = (
            f"SELECT DISTINCT {quoted_column} FROM {self.relation_identifier}"
            f" WHERE {quoted_column} IS NOT NULL"
            f" AND {quoted_column}::text ILIKE %s"
            f" ORDER BY {quoted_column}"
            " LIMIT %s"
        )
        with connection.cursor() as cursor:
            cursor.execute(
                sql, [f"%{escaped}%", MAX_LOCAL_RELATION_FILTER_SEARCH_RESULTS]
            )
            return [row[0] for row in cursor.fetchall()]

    def get_relation_columns(self):
        policies = {
            policy.column_name: policy for policy in self.dataset.column_policies.all()
        }
        return [
            {
                "name": column["column_name"],
                "data_type": column["data_type"],
                "udt_name": column["udt_name"],
                "is_geometry": (
                    column["column_name"] == self.runtime_configuration.geometry_column
                ),
                "is_primary_key": (
                    column["column_name"]
                    == self.runtime_configuration.primary_key_column
                ),
                "is_label": (
                    column["column_name"] == self.runtime_configuration.label_field
                ),
                "is_configured": column["column_name"] in policies,
                "is_visible": (
                    policies[column["column_name"]].is_visible
                    if column["column_name"] in policies
                    else False
                ),
                "is_filterable": (
                    policies[column["column_name"]].is_filterable
                    if column["column_name"] in policies
                    else False
                ),
                "is_searchable": (
                    policies[column["column_name"]].is_searchable
                    if column["column_name"] in policies
                    else False
                ),
                "is_exportable": (
                    policies[column["column_name"]].is_exportable
                    if column["column_name"] in policies
                    else False
                ),
            }
            for column in self._get_existing_columns()
        ]

    @staticmethod
    def get_policy_label(policy):
        return policy.display_label or policy.column_name.replace("_", " ").title()

    @staticmethod
    def get_column_value(obj, column_name):
        return getattr(obj, column_name, "")

    def get_records(self, query_params=None):
        return self._fetch_records(query_params=query_params)

    def get_record(self, pk):
        records = self._fetch_records(pk=pk)
        if not records:
            raise Http404("Feature not found.")
        return records[0]

    def get_record_count(self, query_params=None, pk=None):
        return self._fetch_record_count(query_params=query_params, pk=pk)

    def get_data_version(self, query_params=None, pk=None):
        self._validate_configured_columns()
        where_sql, params = self._build_record_where_clause(
            query_params=query_params,
            pk=pk,
        )
        selected_columns = self._get_selected_columns()
        row_sql = ", ".join(
            connection.ops.quote_name(column)
            for column in [
                *selected_columns,
                self.runtime_configuration.geometry_column,
            ]
        )
        sql = (
            f"SELECT COUNT(*), SUM(hashtextextended(ROW({row_sql})::text, 0)) "
            f"FROM {self.relation_identifier}"
            f"{' WHERE ' + ' AND '.join(where_sql) if where_sql else ''}"
        )
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            count, content_hash = cursor.fetchone()
        base = (
            f"local-relation-stream-v2:{self.dataset.pk}:{self.relation_identifier}:"
            f"{','.join(selected_columns)}:{count}:{content_hash}"
        )
        return hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]

    def get_geojson_feature_collection(self, query_params=None, pk=None):
        records = self._fetch_records(
            query_params=query_params,
            pk=pk,
            include_geometry=True,
        )
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": record.pk,
                    "geometry": record.geometry,
                    "properties": record.properties,
                }
                for record in records
            ],
        }

    def stream_geojson_feature_collection(
        self, query_params=None, pk=None, *, credits_url=None
    ):
        yield '{"type":"FeatureCollection","features":['
        first = True
        for record in self._iter_records(
            query_params=query_params,
            pk=pk,
            include_geometry=True,
            limit=None,
        ):
            if not first:
                yield ","
            first = False
            yield json.dumps(
                {
                    "type": "Feature",
                    "id": record.pk,
                    "geometry": record.geometry,
                    "properties": record.properties,
                },
                cls=DjangoJSONEncoder,
            )
        yield "]"
        # Keep citation information with saved GeoJSON, even without HTTP headers.
        if credits_url:
            yield ',"credits":' + json.dumps(credits_url)
        if self.dataset.display_attribution:
            yield ',"attribution":' + json.dumps(self.dataset.display_attribution)
        yield "}"

    def _fetch_records(
        self, query_params=None, pk=None, include_geometry=False, limit=None
    ):
        limit = MAX_LOCAL_RELATION_ROWS if limit is None else limit
        return list(
            self._iter_records(
                query_params=query_params,
                pk=pk,
                include_geometry=include_geometry,
                limit=limit,
            )
        )

    def _iter_records(
        self, query_params=None, pk=None, include_geometry=False, limit=None, offset=0
    ):
        self._validate_configured_columns()
        selected_columns = self._get_selected_columns()
        select_sql = [
            f"{connection.ops.quote_name(column)} AS {connection.ops.quote_name(column)}"
            for column in selected_columns
        ]
        if include_geometry:
            select_sql.append(
                "ST_AsGeoJSON("
                "ST_Transform("
                f"{connection.ops.quote_name(self.runtime_configuration.geometry_column)}"
                ", 4326)"
                ") AS __geometry_geojson"
            )
        where_sql, params = self._build_record_where_clause(
            query_params=query_params,
            pk=pk,
        )
        sql = (
            f"SELECT {', '.join(select_sql)} FROM {self.relation_identifier}"
            f"{' WHERE ' + ' AND '.join(where_sql) if where_sql else ''}"
            f" ORDER BY {connection.ops.quote_name(self.runtime_configuration.primary_key_column)}"
        )
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        if offset:
            sql += " OFFSET %s"
            params.append(offset)
        # A regular PostgreSQL cursor buffers the entire result in the client,
        # even if the HTTP response then streams one feature at a time.
        stream = limit is None and not connection.settings_dict.get(
            "DISABLE_SERVER_SIDE_CURSORS"
        )
        with connection.chunked_cursor() if stream else connection.cursor() as cursor:
            cursor.execute(sql, params)
            for row in cursor:
                yield self._build_record(
                    row, selected_columns, include_geometry=include_geometry
                )

    def _fetch_record_count(self, query_params=None, pk=None):
        self._validate_configured_columns()
        where_sql, params = self._build_record_where_clause(
            query_params=query_params,
            pk=pk,
        )
        sql = (
            f"SELECT COUNT(*) FROM {self.relation_identifier}"
            f"{' WHERE ' + ' AND '.join(where_sql) if where_sql else ''}"
        )
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()[0]

    def _build_record_where_clause(self, query_params=None, pk=None):
        conditions, params = self._build_filter_where_clause(query_params=query_params)
        if pk is not None:
            conditions.append(
                f"{connection.ops.quote_name(self.runtime_configuration.primary_key_column)} = %s"
            )
            params.append(pk)
        return conditions, params

    def _get_filter_value_types(self):
        filterable_columns = self.get_filterable_column_names()
        return {
            column["column_name"]: get_filter_value_type(column["data_type"])
            for column in self._get_existing_columns()
            if column["column_name"] in filterable_columns
        }

    @staticmethod
    def _get_range_param_names(column_name, value_types):
        if value_types.get(column_name) not in RANGE_FILTER_VALUE_TYPES:
            return set()
        names = {column_name + suffix for suffix, _ in RANGE_FILTER_SUFFIXES}
        if names & value_types.keys():
            return set()
        return names

    def _build_filter_spec(self, column_name, value_type, supports_range):
        if value_type == "boolean":
            return LocalRelationFilterSpec(column_name, "boolean", value_type)
        if supports_range and value_type in {"date", "timestamp"}:
            minimum, maximum = self._get_filter_value_bounds(column_name, value_type)
            return LocalRelationFilterSpec(
                column_name, "date_range", value_type, minimum=minimum, maximum=maximum
            )
        if supports_range and value_type == "decimal":
            minimum, maximum = self._get_filter_value_bounds(column_name, value_type)
            return LocalRelationFilterSpec(
                column_name, "range", value_type, minimum=minimum, maximum=maximum
            )
        options = self._get_distinct_filter_values(column_name)
        if len(options) <= MAX_LOCAL_RELATION_FILTER_OPTIONS:
            return LocalRelationFilterSpec(
                column_name, "choice", value_type, options=tuple(options)
            )
        if supports_range and value_type == "integer":
            minimum, maximum = self._get_filter_value_bounds(column_name, value_type)
            return LocalRelationFilterSpec(
                column_name, "range", value_type, minimum=minimum, maximum=maximum
            )
        return LocalRelationFilterSpec(column_name, "autocomplete", value_type)

    def _get_filter_value_bounds(self, column_name, value_type):
        quoted_column = connection.ops.quote_name(column_name)
        if value_type == "timestamp":
            quoted_column = f"{quoted_column}::date"
        sql = (
            f"SELECT MIN({quoted_column}), MAX({quoted_column}) "
            f"FROM {self.relation_identifier}"
        )
        with connection.cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchone()

    def _get_distinct_filter_values(self, column_name):
        self._validate_identifier(column_name)
        quoted_column = connection.ops.quote_name(column_name)
        sql = (
            f"SELECT DISTINCT {quoted_column} FROM {self.relation_identifier}"
            f" WHERE {quoted_column} IS NOT NULL"
            f" ORDER BY {quoted_column}"
            " LIMIT %s"
        )
        with connection.cursor() as cursor:
            cursor.execute(sql, [MAX_LOCAL_RELATION_FILTER_OPTIONS + 1])
            return [row[0] for row in cursor.fetchall()]

    def _build_filter_where_clause(self, query_params=None):
        where_sql = []
        params = []
        if not query_params:
            return where_sql, params
        value_types = self._get_filter_value_types()
        for column, value_type in sorted(value_types.items()):
            self._validate_identifier(column)
            quoted_column = connection.ops.quote_name(column)
            values = [
                parse_filter_value(column, value_type, value)
                for value in _get_query_param_values(query_params, column)
            ]
            if values:
                where_sql.append(
                    f"{quoted_column} IN ({', '.join(['%s'] * len(values))})"
                )
                params.extend(values)
            if not self._get_range_param_names(column, value_types):
                continue
            compared_column = quoted_column
            range_value_type = value_type
            if value_type == "timestamp":
                compared_column = f"{quoted_column}::date"
                range_value_type = "date"
            for suffix, operator in RANGE_FILTER_SUFFIXES:
                for value in _get_query_param_values(query_params, column + suffix):
                    where_sql.append(f"{compared_column} {operator} %s")
                    params.append(parse_filter_value(column, range_value_type, value))
        return where_sql, params

    def _get_selected_columns(self):
        columns = [
            self.runtime_configuration.primary_key_column,
            *[
                policy.column_name
                for policy in self.get_visible_column_policies()
                if policy.column_name != self.runtime_configuration.primary_key_column
            ],
        ]
        if (
            self.runtime_configuration.label_field
            and self.runtime_configuration.label_field not in columns
        ):
            columns.append(self.runtime_configuration.label_field)
        return columns

    def _build_record(self, row, selected_columns, *, include_geometry=False):
        value_count = len(selected_columns)
        values = dict(zip(selected_columns, row[:value_count], strict=True))
        pk = values[self.runtime_configuration.primary_key_column]
        label = (
            values.get(self.runtime_configuration.label_field)
            if self.runtime_configuration.label_field
            else pk
        )
        record = LocalRelationRecord(pk=pk, label=label, values=values)
        if include_geometry:
            geometry_json = row[value_count]
            record.geometry = json.loads(geometry_json) if geometry_json else None
            record.properties = {
                column: value
                for column, value in values.items()
                if column != self.runtime_configuration.primary_key_column
            }
        return record

    def _validate_configured_columns(self):
        existing_column_metadata = self._get_existing_columns()
        existing_columns = {
            column["column_name"] for column in existing_column_metadata
        }
        for column_name in self.dataset.column_policies.values_list(
            "column_name", flat=True
        ):
            self._validate_identifier(column_name)
        configured_columns = {
            self.runtime_configuration.primary_key_column,
            self.runtime_configuration.geometry_column,
            *self.dataset.column_policies.values_list("column_name", flat=True),
        }
        if self.runtime_configuration.label_field:
            configured_columns.add(self.runtime_configuration.label_field)
        missing_columns = sorted(configured_columns - existing_columns)
        if missing_columns:
            raise ImproperlyConfigured(
                "Local relation dataset references missing columns: "
                f"{', '.join(missing_columns)}."
            )
        geometry_column = next(
            column
            for column in existing_column_metadata
            if column["column_name"] == self.runtime_configuration.geometry_column
        )
        if geometry_column["udt_name"] != "geometry":
            raise ImproperlyConfigured(
                "Local relation dataset geometry column is not a geometry column: "
                f"{self.runtime_configuration.geometry_column}."
            )

    def _get_existing_columns(self):
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT column_name, data_type, udt_name
                FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s
                ORDER BY ordinal_position
                """,
                [
                    self.runtime_configuration.schema_name,
                    self.runtime_configuration.relation_name,
                ],
            )
            columns = [
                {
                    "column_name": row[0],
                    "data_type": row[1],
                    "udt_name": row[2],
                }
                for row in cursor.fetchall()
            ]
        if not columns:
            raise ImproperlyConfigured(
                "Local relation dataset runtime relation was not found: "
                f"{self.runtime_configuration.schema_name}."
                f"{self.runtime_configuration.relation_name}."
            )
        return columns


def get_dataset_runtime_compatibility(runtime_model_name):
    compatibility = LEGACY_DATASET_RUNTIME_COMPATIBILITY.get(runtime_model_name)
    if compatibility is not None:
        return compatibility
    return get_source_domain_dataset_runtime_compatibility(runtime_model_name)


def get_dataset_runtime_adapter(dataset):
    runtime_configuration = dataset.get_runtime_configuration()
    if (
        runtime_configuration is not None
        and runtime_configuration.backend_type == "local_relation"
    ):
        return LocalRelationDatasetRuntimeAdapter(
            dataset=dataset,
            runtime_configuration=runtime_configuration,
        )
    runtime_model_name = dataset.get_runtime_model_name()
    compatibility = get_dataset_runtime_compatibility(runtime_model_name)
    if compatibility is None:
        raise ImproperlyConfigured(
            f"No dataset runtime compatibility registered for {runtime_model_name}."
        )
    if isinstance(compatibility, dict):
        model = compatibility["model"]
        filterset_class = compatibility["filterset_class"]
        template_name = compatibility["template_name"]
        apply_user_visibility_filter = compatibility["apply_user_visibility_filter"]
        features_api_basename = compatibility["features_api_basename"]
    else:
        model = compatibility.resolve_model()
        filterset_class = compatibility.resolve_filterset_class()
        template_name = compatibility.template_name
        apply_user_visibility_filter = compatibility.apply_user_visibility_filter
        features_api_basename = compatibility.features_api_basename
    return DatasetRuntimeAdapter(
        dataset=dataset,
        runtime_model_name=runtime_model_name,
        model=model,
        filterset_class=filterset_class,
        template_name=template_name,
        features_api_basename=(
            dataset.get_features_api_basename() or features_api_basename
        ),
        apply_user_visibility_filter=apply_user_visibility_filter,
    )
