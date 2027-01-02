"""Move the result schema in one transaction, including per-layer PostGIS tables.

The old table definitions cannot represent arbitrary JSON or process steps.
Drain evaluation workers and take a backup before migrating; rollback requires
restoring that backup rather than recreating empty legacy tables.
"""

import re

from django.core.management.color import no_style
from django.db import migrations, models


def _flow_unit(unit):
    # Freeze the historical annual mass labels; never infer a period for kg/Mg.
    rate = re.fullmatch(
        r"(mg|milligrams?|g|grams?|kg|kilograms?|Mg|megagrams?|t|tonnes?)"
        r"(?:\s*/\s*|\s+per\s+)(?:a|yr|year)",
        (unit or "").strip(),
    )
    if rate:
        mass = rate[1]
        if mass == "mg" or mass.startswith("milli"):
            return "Mg/a", 1e-9
        return "Mg/a", {"g": 1e-6, "k": 0.001}.get(mass[0], 1)
    return unit or "", 1


def _matches_algorithm(apps, alias, layer, algorithm_id):
    if layer.algorithm_id is not None:
        return algorithm_id == layer.algorithm_id

    # The generic inventory conversion kept the old table and method name,
    # replacing only the algorithm FK with a stream on the same dataset.
    base_kind = {
        "count_based_production": "feature_count",
        "area_based_production": "area",
    }.get(layer.name)
    if not base_kind or not layer.stream_id:
        return False
    stream = layer.stream
    return (
        stream.scenario_id == layer.scenario_id
        and stream.material_id == layer.feedstock_id
        and stream.base_kind == base_kind
        and apps.get_model("inventories", "InventoryAlgorithm")
        .objects.using(alias)
        .filter(
            pk=algorithm_id,
            source_module="inventories.algorithms",
            function_name=layer.name,
            geodataset_id=stream.geodataset_id,
        )
        .exists()
    )


def _matches_deleted_series(apps, db, layer, algorithm_id, series_id):
    # The series-to-material switch predated run IDs. SET_NULL removed the
    # series, but the unique table registration and column definitions remain.
    if layer.sample_series_id is not None or layer.run_id is not None:
        return False
    if (
        apps.get_model("materials", "SampleSeries")
        .objects.using(db.alias)
        .filter(pk=series_id)
        .exists()
    ):
        return False
    if (
        apps.get_model("inventories", "ScenarioInventoryConfiguration")
        .objects.using(db.alias)
        .filter(
            scenario_id=layer.scenario_id,
            inventory_algorithm_id=algorithm_id,
            feedstock_id=series_id,
        )
        .exists()
    ):
        return False

    fields = (
        apps.get_model("layer_manager", "LayerField")
        .objects.using(db.alias)
        .filter(layer=layer.pk)
        .values_list("field_name", "data_type")
    )
    types = {
        "float": "double precision",
        "int": "integer",
        "str": "character varying(200)",
    }
    expected = {name: types.get(kind) for name, kind in fields}
    expected["geom"] = f"geometry({layer.geom_type},4326)"
    with db.cursor() as cursor:
        cursor.execute(
            """
            SELECT attname, format_type(atttypid, atttypmod)
            FROM pg_attribute
            WHERE attrelid = to_regclass(%s) AND attnum > 0 AND NOT attisdropped
            """,
            [layer.table_name],
        )
        actual = dict(cursor.fetchall())
    return actual.pop("id", None) in ("integer", "bigint") and actual == expected


def _matches_legacy_table(apps, db, layer):
    prefix = f"result_of_scenario_{layer.scenario_id}_"
    if layer.algorithm_id is None:
        # Deleting the source stream sets its FK to NULL on the historical result.
        stream_id = layer.stream_id or r"[0-9]+"
        if re.fullmatch(rf"{prefix}stream_{stream_id}(?:_alt)?", layer.table_name):
            return True
    match = re.fullmatch(
        rf"{prefix}algorithm_([0-9]+)_feedstock_([0-9]+)(?:_alt)?", layer.table_name
    )
    if not match or not _matches_algorithm(apps, db.alias, layer, int(match[1])):
        return False
    # Older keys used the sample series ID before feedstock became Material.
    if int(match[2]) in (layer.feedstock_id, layer.sample_series_id):
        return True
    return _matches_deleted_series(apps, db, layer, int(match[1]), int(match[2]))


def _move_features(apps, schema_editor, layer, scale, tables, function_name):
    db = schema_editor.connection
    name = layer.table_name
    if name[: db.ops.max_name_length()] not in tables:
        # Some historical layers only have a summary, not a physical table.
        return
    if not _matches_legacy_table(apps, db, layer):
        raise ValueError(f"Unexpected legacy inventory table for layer {layer.pk}.")
    amount_key = {
        "sotasen_grass_to_protein": "dry_matter_mg_a",
        "hamburg_park_production": "yield_average",
        "avg_area_yield": "yield_average",
    }.get(function_name, "production")
    table = db.ops.quote_name(name)
    schema_editor.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    schema_editor.execute(
        f"""
        INSERT INTO inventories_resultfeature
            (layer_id, geom, amount, standard_deviation, properties)
        SELECT %s, geom,
               COALESCE(props->>'production', props->>%s)::double precision * %s,
               (props->>'production_standard_deviation')::double precision * %s,
               props - array_remove(ARRAY[
                   CASE WHEN props->>'production' IS NOT NULL THEN 'production' END,
                   CASE WHEN props->>'production_standard_deviation' IS NOT NULL
                        THEN 'production_standard_deviation' END
               ], NULL)
        FROM (
            SELECT f.id, f.geom, to_jsonb(f) - 'id' - 'geom' AS props
            FROM {table} f
        ) features ORDER BY id
        """,  # noqa: S608
        [layer.pk, amount_key, scale, scale],
    )
    schema_editor.execute(f"DROP TABLE {table}")


def _component_ids(apps, alias, layer):
    """Old stream aggregates stored only the measured component's name."""
    if not layer.stream_id or not layer.sample_series_id:
        return {}
    measurements = apps.get_model("materials", "ComponentMeasurement")
    matches = (
        measurements.objects.using(alias)
        .filter(
            sample__series_id=layer.sample_series_id,
            group__inventory_streams__pk=layer.stream_id,
            group__inventory_streams__sample_series_id=layer.sample_series_id,
        )
        .order_by()
        .values("component__name")
        .annotate(
            candidates=models.Count("component_id", distinct=True),
            matched_id=models.Min("component_id"),
        )
        .filter(candidates=1)
    )
    return {row["component__name"]: row["matched_id"] for row in matches}


def move_results(apps, schema_editor):
    db = schema_editor.connection
    legacy = apps.get_model("layer_manager", "Layer")
    aggregate = apps.get_model("layer_manager", "LayerAggregatedValue")
    share = apps.get_model("layer_manager", "DistributionShare")
    layer_model = apps.get_model("inventories", "Layer")
    value_model = apps.get_model("inventories", "ResultValue")
    tables = set(db.introspection.table_names())
    rows = (
        legacy.objects.using(db.alias)
        .annotate(function_name=models.F("algorithm__function_name"))
        .order_by("pk")
        .values()
    )
    for row in rows.iterator():
        function_name = row.pop("function_name")
        if function_name == "sotasen_grass_to_protein":
            row["mass_basis"] = "dry"
        layer = layer_model.objects.using(db.alias).create(**row)
        aggregates = list(
            aggregate.objects.using(db.alias).filter(layer_id=layer.pk).order_by("pk")
        )
        total = next((v for v in aggregates if v.name == "Total production"), None)
        unit, scale = _flow_unit(total.unit if total else "")
        deviation = next(
            (
                v
                for v in aggregates
                if v.name == "Total production standard deviation"
                and total
                and _flow_unit(v.unit)[0] == unit
            ),
            None,
        )
        components = _component_ids(apps, db.alias, layer)
        values = []
        for entry in aggregates:
            if entry is deviation:
                continue
            kind = "metric"
            component_id = None
            entry_unit, factor = entry.unit or "", 1
            if entry is total:
                kind = "total"
                entry_unit, factor = unit, scale
            elif total and entry.pk > total.pk and entry.name in components:
                # The evaluator appended splits after the total in its unit.
                if _flow_unit(entry.unit)[0] == unit:
                    kind = "component"
                    component_id = components[entry.name]
                    entry_unit, factor = _flow_unit(entry.unit)
            values.append(
                value_model(
                    layer_id=layer.pk,
                    name=entry.name,
                    kind=kind,
                    component_id=component_id,
                    amount=entry.value * factor,
                    unit=entry_unit,
                    standard_deviation=deviation.value * _flow_unit(deviation.unit)[1]
                    if entry is total and deviation
                    else None,
                )
            )
        shares = (
            share.objects.using(db.alias)
            .filter(distribution_set__aggregated_distribution__layer_id=layer.pk)
            .select_related("distribution_set__aggregated_distribution")
            .order_by("pk")
        )
        for item in shares:
            step = item.distribution_set
            values.append(
                value_model(
                    layer_id=layer.pk,
                    kind="seasonal",
                    name=step.aggregated_distribution.name or "Seasonal production",
                    timestep_id=step.timestep_id,
                    component_id=item.component_id,
                    amount=item.average * scale,
                    unit=unit,
                    # The old writer always supplied 0.0 for unknown uncertainty.
                    standard_deviation=float(item.standard_deviation) * scale
                    if item.standard_deviation
                    else None,
                )
            )
        value_model.objects.using(db.alias).bulk_create(values)
        _move_features(apps, schema_editor, layer, scale, tables, function_name)
    for sql in db.ops.sequence_reset_sql(no_style(), [layer_model]):
        schema_editor.execute(sql)


class Migration(migrations.Migration):
    dependencies = [
        ("inventories", "0016_fixed_results"),
        ("layer_manager", "0008_aggregated_value_unit_length"),
    ]

    operations = [
        migrations.RunPython(move_results),
        migrations.RemoveField(
            model_name="distributionset",
            name="aggregated_distribution",
        ),
        migrations.RemoveField(
            model_name="distributionset",
            name="timestep",
        ),
        migrations.RemoveField(
            model_name="distributionshare",
            name="distribution_set",
        ),
        migrations.RemoveField(
            model_name="distributionshare",
            name="component",
        ),
        migrations.RemoveConstraint(
            model_name="layer",
            name="unique table_name",
        ),
        migrations.RemoveField(
            model_name="layeraggregatedvalue",
            name="layer",
        ),
        migrations.RemoveField(
            model_name="layeraggregateddistribution",
            name="layer",
        ),
        migrations.RemoveField(
            model_name="layeraggregateddistribution",
            name="distribution",
        ),
        migrations.RemoveConstraint(
            model_name="layerfield",
            name="unique_layer_field_name_data_type",
        ),
        migrations.DeleteModel(
            name="DistributionSet",
        ),
        migrations.DeleteModel(
            name="DistributionShare",
        ),
        migrations.RemoveField(
            model_name="layer",
            name="algorithm",
        ),
        migrations.RemoveField(
            model_name="layer",
            name="feedstock",
        ),
        migrations.RemoveField(
            model_name="layer",
            name="layer_fields",
        ),
        migrations.RemoveField(
            model_name="layer",
            name="sample_series",
        ),
        migrations.RemoveField(
            model_name="layer",
            name="scenario",
        ),
        migrations.RemoveField(
            model_name="layer",
            name="stream",
        ),
        migrations.DeleteModel(
            name="LayerAggregatedValue",
        ),
        migrations.DeleteModel(
            name="LayerAggregatedDistribution",
        ),
        migrations.DeleteModel(
            name="LayerField",
        ),
        migrations.DeleteModel(
            name="Layer",
        ),
    ]
