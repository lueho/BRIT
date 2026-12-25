"""Read a trusted operator's point bundle into immutable, versioned PostGIS relations."""

import csv
import gzip
import hashlib
import json
import re
from datetime import datetime

from django.core.management.base import CommandError
from django.core.validators import URLValidator
from django.db import connection

SCHEMA = "geodataset_snapshots"
COLUMN_TYPES = {
    "text": "text",
    "integer": "integer",
    "float": "double precision",
    "json": "jsonb",
}
REQUIRED_COLUMNS = {
    "feature_id": "text",
    "source_key": "text",
    "longitude": "float",
    "latitude": "float",
}
RESERVED_COLUMNS = {"id", "geom", "tableoid", "xmin", "xmax", "cmin", "cmax", "ctid"}
FLAGS = {"filter", "search", "popup", "private"}
validate_url = URLValidator(schemes=["http", "https"])


def _require_text(item, *fields):
    if not isinstance(item, dict):
        raise CommandError("Expected a metadata object.")
    for field in fields:
        if not isinstance(item.get(field), str) or not item[field].strip():
            raise CommandError(f"Missing or invalid metadata field: {field}.")


def _validate_columns(columns, label):
    if not isinstance(columns, dict) or len(columns) > 100:
        raise CommandError("Expected at most 100 point columns.")
    for name, options in columns.items():
        if name in RESERVED_COLUMNS or not re.fullmatch("[a-z][a-z0-9_]{0,62}", name):
            raise CommandError(f"Invalid column name: {name}")
        if not isinstance(options, dict) or options.get("type") not in COLUMN_TYPES:
            raise CommandError(f"Invalid type for column: {name}")
        if set(options) - FLAGS - {"type", "label"} or any(
            not isinstance(options[flag], bool) for flag in FLAGS if flag in options
        ):
            raise CommandError(f"Invalid column policy: {name}")
        if name == "properties" and options["type"] != "json":
            raise CommandError("Original properties must be JSON.")
        if options["type"] == "json" and not options.get("private"):
            raise CommandError("Original JSON properties must be private.")
        if "label" in options or not options.get("private"):
            _require_text(options, "label")
            if len(options["label"]) > 100:
                raise CommandError(f"Invalid label for column: {name}")
    for name, kind in REQUIRED_COLUMNS.items():
        if columns.get(name, {}).get("type") != kind:
            raise CommandError(f"Missing or invalid required column: {name}")
    if label not in columns or columns[label].get("private"):
        raise CommandError("The label field must be a visible column.")


def _validate_reference(reference, schema_version):
    _require_text(reference, "title", "attribution", "metadata_url")
    if "bibliography_attribution" in reference:
        _require_text(reference, "bibliography_attribution")
    if "display_attribution" in reference:
        _require_text(reference, "display_attribution")
        if (
            schema_version == "1.0"
            or reference["display_attribution"] not in reference["attribution"]
        ):
            raise CommandError(
                "Include the display attribution in the version 1.1 credit."
            )
    validate_url(reference["metadata_url"])
    if "rights_statement" in reference or "rights_url" in reference:
        if (
            schema_version == "1.0"
            or "license" in reference
            or "license_url" in reference
        ):
            raise CommandError(
                "Use either a licence or a version 1.1 rights statement."
            )
        _require_text(reference, "rights_statement", "rights_url")
        validate_url(reference["rights_url"])
    else:
        _require_text(reference, "license", "license_url")
        validate_url(reference["license_url"])


def _validate_captures(key, source):
    files = source["files"]
    if not isinstance(files, list) or not files:
        raise CommandError(f"{key}: missing raw file provenance.")
    for entry in files:
        _require_text(entry, "sha256", "retrieved")
        if ("url" in entry) == ("relation" in entry):
            raise CommandError(f"{key}: expected exactly one capture URL or relation.")
        if "url" in entry:
            _require_text(entry, "url")
            validate_url(entry["url"])
        elif (
            entry["relation"] != source["feature_type"]
            or source["connector_type"] != "local_relation"
        ):
            raise CommandError(f"{key}: unexpected source relation.")
        if not re.fullmatch("[0-9a-f]{64}", entry["sha256"]):
            raise CommandError(f"{key}: invalid capture checksum.")
        if datetime.fromisoformat(entry["retrieved"]).tzinfo is None:
            raise CommandError(f"{key}: retrieval timestamp requires a time zone.")
    if source["connector_type"] == "local_relation" and "relation" not in files[0]:
        raise CommandError(f"{key}: missing local capture.")


def _validate_source(key, source, schema_version):
    if key == "collection" or not re.fullmatch("[a-z0-9][a-z0-9_-]{0,49}", key):
        raise CommandError("Invalid point source key.")
    _require_text(
        source,
        "slug",
        "area",
        "region",
        "endpoint_url",
        "feature_type",
        "connector_type",
        "selection",
    )
    validate_url(source["endpoint_url"])
    if type(source.get("original_epsg")) is not int or source["original_epsg"] <= 0:
        raise CommandError(f"{key}: expected a positive original EPSG code.")
    if "version" in source:
        _require_text(source, "version")
    additional = source.get("additional_references", [])
    if not isinstance(additional, list):
        raise CommandError(f"{key}: expected a list of additional references.")
    for reference in [source, *additional]:
        _validate_reference(reference, schema_version)
    _validate_captures(key, source)
    counts = source["counts"]
    if (
        not isinstance(counts, dict)
        or any(type(n) is not int or n < 0 for n in counts.values())
        or not counts.get("accepted")
        or counts["read"] != sum(n for k, n in counts.items() if k != "read")
    ):
        raise CommandError(f"{key}: inconsistent source counts.")


def read_bundle(directory):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    _require_text(manifest, "name", "label_field")
    if manifest["schema_version"] not in ("1.0", "1.1") or manifest["epsg"] != 4326:
        raise CommandError("Expected a version 1.0 or 1.1 point bundle in EPSG:4326.")
    _validate_columns(manifest["columns"], manifest["label_field"])
    sources = manifest["sources"]
    if not sources or not isinstance(sources, dict):
        raise CommandError("Empty point bundle.")
    for key, source in sources.items():
        _validate_source(key, source, manifest["schema_version"])
        with (directory / f"{key}.csv.gz").open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != source["sha256"]:
                raise CommandError(f"{key}: file checksum mismatch.")
    if len({s["slug"] for s in sources.values()}) != len(sources):
        raise CommandError("Each provider must have a distinct source slug.")
    if "collection" in manifest:
        _require_text(manifest["collection"], "name", "description", "region")
        members = manifest["collection"]["members"]
        if (
            not isinstance(members, list)
            or len(members) < 2
            or len(set(members)) != len(members)
            or set(members) - sources.keys()
        ):
            raise CommandError("Invalid collection membership.")
    return manifest


def relation_name(kind, specification):
    # No user-controlled names enter relation identifiers.
    payload = json.dumps(specification, sort_keys=True).encode()
    return f"{kind}_{hashlib.sha256(payload).hexdigest()[:32]}"


def prepare_schema(cursor):
    cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    cursor.execute("SELECT to_regprocedure(%s)", [f"{SCHEMA}.reject_write()"])
    if cursor.fetchone()[0] is None:
        cursor.execute(f"""
            CREATE FUNCTION {SCHEMA}.reject_write() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Imported dataset snapshots are read-only';
            END;
            $$
        """)


def _column_sql(name, options):
    column = connection.ops.quote_name(name)
    definition = f"{column} {COLUMN_TYPES[options['type']]}"
    if name in REQUIRED_COLUMNS:
        definition += " NOT NULL"
    if name == "longitude":
        return definition + " CHECK (longitude BETWEEN -180 AND 180)"
    if name == "latitude":
        return definition + " CHECK (latitude BETWEEN -90 AND 90)"
    if name == "feature_id":
        return definition + " UNIQUE CHECK (btrim(feature_id) <> '')"
    if options["type"] == "float":
        definition += (
            f" CHECK ({column} > '-Infinity'::float8 AND {column} < 'Infinity'::float8)"
        )
    return definition


class _DigestReader:
    """Hash the exact compressed bytes consumed by COPY, even after preflight."""

    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size=-1):
        data = self.stream.read(size)
        self.digest.update(data)
        return data


def create_table(cursor, directory, key, relation, columns, source):
    qualified = f"{SCHEMA}.{relation}"
    definitions = ", ".join(_column_sql(name, spec) for name, spec in columns.items())
    cursor.execute(
        f"""
        CREATE TABLE {qualified} (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            {definitions},
            geom geometry(Point, 4326) GENERATED ALWAYS AS
                (ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)) STORED,
            CHECK (source_key = %s)
        )
    """,
        [key],
    )
    names = ", ".join(connection.ops.quote_name(name) for name in columns)
    with (directory / f"{key}.csv.gz").open("rb") as raw:
        reader = _DigestReader(raw)
        with gzip.GzipFile(fileobj=reader, mode="rb") as stream:
            header = stream.readline(8192).decode("utf-8")
            if next(csv.reader([header], strict=True)) != list(columns):
                raise CommandError(
                    f"{key}: CSV header does not match the column contract."
                )
            cursor.copy_expert(
                f"COPY {qualified} ({names}) FROM STDIN WITH (FORMAT CSV, ENCODING 'UTF8')",
                stream,
            )
        if reader.digest.hexdigest() != source["sha256"]:
            raise CommandError(f"{key}: file checksum changed during import.")
    cursor.execute(f"SELECT count(*) FROM {qualified}")
    if cursor.fetchone()[0] != source["counts"]["accepted"]:
        raise CommandError(f"{key}: imported row count does not match the manifest.")
    cursor.execute(f"CREATE INDEX ON {qualified} USING gist (geom)")
    for name, spec in columns.items():
        if spec.get("filter") and not spec.get("private") and name != "source_key":
            cursor.execute(
                f"CREATE INDEX ON {qualified} ({connection.ops.quote_name(name)})"
            )
    cursor.execute(f"""
        CREATE TRIGGER protect_snapshot
        BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON {qualified}
        FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.reject_write()
    """)
    cursor.execute(f"ANALYZE {qualified}")


def create_collection_view(cursor, relation, columns, members):
    # Each table has dense, immutable identity keys starting at 1. An offset
    # keeps the integer feature routes unique without copying the member rows.
    offset = 0
    selects = []
    names = ", ".join(connection.ops.quote_name(name) for name in columns)
    for table, count in members:
        selects.append(
            f"SELECT id + {offset} AS id, {names}, geom FROM {SCHEMA}.{table}"
        )
        offset += count
    qualified = f"{SCHEMA}.{relation}"
    query = " UNION ALL ".join(selects)
    cursor.execute("SELECT to_regclass(%s)", [qualified])
    if cursor.fetchone()[0] is None:
        cursor.execute(f"CREATE VIEW {qualified} AS {query}")
    else:
        # Deleting the private registration leaves the physical view behind.
        # Compare PostgreSQL's canonical definitions before reattaching it.
        cursor.execute(f"CREATE TEMP VIEW {relation} AS {query}")
        cursor.execute(
            "SELECT definition = pg_get_viewdef(%s::regclass) FROM pg_views "
            "WHERE schemaname = %s AND viewname = %s",
            [f"pg_temp.{relation}", SCHEMA, relation],
        )
        matches = cursor.fetchone()
        cursor.execute(f"DROP VIEW pg_temp.{relation}")
        if matches != (True,):
            raise CommandError("Stored collection view definition does not match.")
    cursor.execute(f"SELECT count(DISTINCT feature_id) FROM {qualified}")
    if cursor.fetchone()[0] != offset:
        raise CommandError("Collection members must have distinct feature_id values.")
