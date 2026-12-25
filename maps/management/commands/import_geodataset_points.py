"""Register point captures using the generic GeoDataset runtime and review workflow."""

import csv
import zlib
from datetime import datetime
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.text import normalize_newlines

from bibliography.models import Licence, Source
from maps.models import (
    GeoDataset,
    GeoDatasetColumnPolicy,
    GeoDatasetImportRun,
    GeoDatasetRuntimeConfiguration,
    GeoDatasetSnapshot,
    GeoDatasetSource,
    LauRegion,
    NutsRegion,
)
from maps.point_import import (
    SCHEMA,
    create_collection_view,
    create_table,
    prepare_schema,
    read_bundle,
    relation_name,
)


def _region(code):
    if ":" in code:
        country, local_id = code.split(":", 1)
        return LauRegion.objects.current().get(
            cntr_code=country, lau_id=local_id, publication_status="published"
        )
    return NutsRegion.objects.in_vintage().get(
        nuts_id=code, publication_status="published"
    )


def _licence(item, owner):
    if "rights_statement" in item:
        return None
    licence = Licence.objects.filter(
        Q(owner=owner) | Q(publication_status="published"),
        reference_url=item["license_url"],
    ).first()
    if not licence:
        licence = Licence(
            owner=owner, name=item["license"], reference_url=item["license_url"]
        )
        licence.full_clean()
        licence.save()
    return licence


def _attribution(item, *, bibliography=False):
    text = item["attribution"]
    if bibliography:
        text = item.get("bibliography_attribution", text)
    if "rights_statement" in item:
        text += f" — {item['rights_statement']} ({item['rights_url']})"
    return text


def _bibliography(item, owner):
    licence = _licence(item, owner)
    url = item["metadata_url"]
    # A combined feed can credit multiple providers while the primary
    # bibliography entry credits only the publisher of that specific release.
    attribution = _attribution(item, bibliography=True)
    existing = Source.objects.filter(
        Q(owner=owner) | Q(publication_status="published"),
        type="dataset",
        title=item["title"],
        url=url,
        attributions=attribution,
        licence=licence,
    ).first()
    if existing:
        return existing
    reference = Source(
        owner=owner,
        type="dataset",
        title=item["title"],
        url=url,
        attributions=attribution,
        licence=licence,
    )
    reference.full_clean()
    reference.save()
    return reference


def _credits(item, *, separator=" — "):
    # A dataset can pass review while its bibliography entries remain private.
    # Copy only the public citation fields into the reviewable description.
    lines = []
    for ref in [item, *item.get("additional_references", [])]:
        credit = _attribution(ref)
        if "license" in ref:
            credit += f"{separator}{ref['license']} ({ref['license_url']})"
        lines.append(f"{ref['title']} — {credit} — {ref['metadata_url']}")
    return "\n".join(lines)


def _provider(item, owner):
    references = [
        _bibliography(ref, owner)
        for ref in [item, *item.get("additional_references", [])]
    ]
    expected = {
        "name": item["title"],
        "bibliography_source_id": references[0].pk,
        "connector_type": item["connector_type"],
        "endpoint_url": item["endpoint_url"],
        "feature_type": item["feature_type"],
        "attribution": _attribution(item),
        "license_url": item.get("license_url", ""),
    }
    source = (
        GeoDatasetSource.objects.select_for_update().filter(slug=item["slug"]).first()
    )
    if source is None:
        source = GeoDatasetSource(slug=item["slug"], is_enabled=True, **expected)
        source.full_clean()
        source.save()
    elif not source.is_enabled or any(
        getattr(source, k) != v for k, v in expected.items()
    ):
        raise CommandError(f"Disabled or changed provider configuration: {source.slug}")
    return source, references


def _existing(cursor, relation, owner, count):
    config = (
        GeoDatasetRuntimeConfiguration.objects.filter(
            schema_name=SCHEMA, relation_name=relation
        )
        .select_related("dataset")
        .first()
    )
    if config is None:
        return None
    if config.dataset.owner_id != owner.pk:
        raise CommandError("This capture is registered to a different owner.")
    cursor.execute(f"SELECT count(*) FROM {SCHEMA}.{relation}")
    if cursor.fetchone()[0] != count:
        raise CommandError(f"Stored row count changed for {relation}.")
    return config.dataset


def _display_attribution(items):
    notices = (
        ref["display_attribution"]
        for item in items
        for ref in [item, *item.get("additional_references", [])]
        if ref.get("display_attribution")
    )
    return "\n".join(dict.fromkeys(notices))


def _whole_lines(text):
    # Match complete citation lines, including the final URL on the last line.
    return f"\n{normalize_newlines(text)}\n"


def _verify_credits(dataset, references, items):
    # A previous registration may have been edited independently of its run.
    # Never propagate missing or unrelated references to another collection.
    actual_sources = set(dataset.sources.values_list("pk", flat=True))
    description = _whole_lines(dataset.description or "")
    display = normalize_newlines(dataset.display_attribution)
    # The original 1.0 importer separated the attribution and licence with a comma.
    missing_credit = any(
        _whole_lines(_credits(item)) not in description
        and _whole_lines(_credits(item, separator=", ")) not in description
        for item in items
    )
    if (
        missing_credit
        or actual_sources != {ref.pk for ref in references}
        or display != normalize_newlines(_display_attribution(items))
    ):
        raise CommandError(f"Source credits have changed for dataset #{dataset.pk}.")


def _register(manifest, owner, region, name, description, relation, references, items):
    dataset = GeoDataset(
        name=name,
        description=description,
        display_attribution=_display_attribution(items),
        region=region,
        owner=owner,
        publication_status=GeoDataset.STATUS_PRIVATE,
    )
    # Generic local relations have none of the legacy model/map links.
    dataset.full_clean(
        exclude=["data_content_type", "data_object_id", "map_configuration"]
    )
    dataset.save()
    dataset.sources.set(references)
    GeoDatasetRuntimeConfiguration.objects.create(
        dataset=dataset,
        backend_type="local_relation",
        schema_name=SCHEMA,
        relation_name=relation,
        primary_key_column="id",
        geometry_column="geom",
        label_field=manifest["label_field"],
    )
    policies = []
    for column, spec in manifest["columns"].items():
        visible = not spec.get("private")
        policies.append(
            GeoDatasetColumnPolicy(
                dataset=dataset,
                column_name=column,
                display_label=spec.get("label", ""),
                is_visible=visible,
                is_filterable=visible and spec.get("filter", False),
                is_popup=visible and spec.get("popup", False),
                is_searchable=visible and spec.get("search", False),
                is_orderable=visible,
                is_exportable=visible,
            )
        )
    GeoDatasetColumnPolicy.objects.bulk_create(policies)
    return dataset


def _date(item):
    return max(datetime.fromisoformat(f["retrieved"]) for f in item["files"]).date()


def _collection(cursor, manifest, owner, datasets, relations):
    collection = manifest["collection"]
    keys = collection["members"]
    sources = manifest["sources"]
    members = [(relations[k], sources[k]["counts"]["accepted"]) for k in keys]
    name = relation_name("collection", [collection, members])
    items = [sources[key] for key in keys]
    references = Source.objects.filter(
        geodatasets__in=[datasets[k] for k in keys]
    ).distinct()
    existing = _existing(cursor, name, owner, sum(count for _, count in members))
    if existing:
        _verify_credits(existing, references, items)
        return existing
    create_collection_view(cursor, name, manifest["columns"], members)
    description = [collection["description"]]
    for key in keys:
        item = sources[key]
        version = f", version {item['version']}" if item.get("version") else ""
        description.append(
            f"{item['area']} (dataset #{datasets[key].pk}{version}, captured {_date(item)}) "
            f"— {item['counts']['accepted']:,} points. {item['selection']}\n{_credits(item)}"
        )
    return _register(
        manifest,
        owner,
        _region(collection["region"]),
        collection["name"],
        "\n\n".join(description),
        name,
        references,
        items,
    )


class Command(BaseCommand):
    help = "Validate a local point bundle and register private PostGIS snapshots."

    def add_arguments(self, parser):
        parser.add_argument("directory", type=Path)
        parser.add_argument("--owner-id", type=int, required=True)
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Commit the import (default: roll back)",
        )

    def handle(self, directory, owner_id, apply, **options):
        try:
            owner = get_user_model().objects.get(pk=owner_id, is_active=True)
            manifest = read_bundle(directory)
            self._import(directory, manifest, owner, apply)
        except (
            KeyError,
            TypeError,
            ValueError,
            ObjectDoesNotExist,
            ValidationError,
            OSError,
            EOFError,
            csv.Error,
            zlib.error,
        ) as exc:
            raise CommandError(
                f"Invalid point bundle or registration data: {exc}"
            ) from exc
        except DatabaseError as exc:
            raise CommandError("Point import failed database validation.") from exc
        if not apply:
            self.stdout.write("Dry run complete. Changes rolled back.")

    def _import(self, directory, manifest, owner, apply):
        sources = manifest["sources"]
        common = {
            k: manifest[k]
            for k in ("name", "schema_version", "columns", "epsg", "label_field")
        }
        datasets, relations, pending = {}, {}, {}
        failure = None
        with transaction.atomic(), connection.cursor() as cursor:
            # Serialize registration as well as creation of shared schema objects.
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [SCHEMA])
            prepare_schema(cursor)
            for key, item in sources.items():
                specification = {**common, "key": key, "source": item}
                relation = relation_name("points", specification)
                relations[key] = relation
                existing = _existing(
                    cursor, relation, owner, item["counts"]["accepted"]
                )
                # Reused snapshots can become members of a new collection.
                # Apply the same provider checks as for a fresh capture.
                provider, references = _provider(item, owner)
                if existing:
                    run = existing.external_snapshot.import_run
                    if (
                        run.source_id != provider.pk
                        or run.bibliography_source_id != provider.bibliography_source_id
                        or run.extraction_specification != specification
                    ):
                        raise CommandError(f"Snapshot provenance mismatch for {key}.")
                    _verify_credits(existing, references, [item])
                    datasets[key] = existing
                    continue
                region = _region(item["region"])
                run = GeoDatasetImportRun.objects.create(
                    source=provider,
                    extraction_specification=specification,
                )
                pending[key] = run, region, references

            # All physical relations and accepted snapshots are one savepoint.
            # A rejected bundle retains failed runs without any partial publication.
            try:
                with transaction.atomic(), connection.wrap_database_errors:
                    for key, (run, region, references) in pending.items():
                        item = sources[key]
                        create_table(
                            cursor,
                            directory,
                            key,
                            relations[key],
                            manifest["columns"],
                            item,
                        )
                        version = item.get("version") or _date(item)
                        dataset = _register(
                            manifest,
                            owner,
                            region,
                            f"{manifest['name']} — {item['area']} ({version})",
                            f"{item['selection']}\n{_credits(item)}",
                            relations[key],
                            references,
                            [item],
                        )
                        run.status = GeoDatasetImportRun.Status.SUCCEEDED
                        run.finished_at = timezone.now()
                        run.save()
                        GeoDatasetSnapshot.objects.create(
                            dataset=dataset, import_run=run
                        )
                        datasets[key] = dataset
                    if "collection" in manifest:
                        datasets["collection"] = _collection(
                            cursor, manifest, owner, datasets, relations
                        )
            except (
                DatabaseError,
                CommandError,
                UnicodeError,
                ObjectDoesNotExist,
                OSError,
                EOFError,
                csv.Error,
                zlib.error,
                ValidationError,
            ) as exc:
                failure = exc
                for run, _, _ in pending.values():
                    run.status = GeoDatasetImportRun.Status.FAILED
                    run.finished_at = timezone.now()
                    run.error_message = f"Bundle rolled back ({type(exc).__name__})."
                    run.save()
            if not apply:
                transaction.set_rollback(True)
        if failure is not None:
            raise failure
        for key, dataset in datasets.items():
            self.stdout.write(
                f"{key}: dataset #{dataset.pk} ({dataset.publication_status})"
            )
