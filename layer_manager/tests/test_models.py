"""Keep the retired app's upgrade covered on a disposable PostGIS database."""

from uuid import uuid4

from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor

from brit.tests.test_schema_only_bootstrap import ControlledDatabaseBootstrapBase
from inventories.evaluations import ScenarioResult
from inventories.models import Layer, Scenario
from materials.models import MaterialComponent


def _legacy_scenario(db):
    executor = MigrationExecutor(db)
    targets = [
        node
        for node in executor.loader.graph.leaf_nodes()
        if node[0] not in {"inventories", "layer_manager"}
    ] + [
        ("inventories", "0015_step2_factors_lookups_profiles_templates"),
        ("layer_manager", "0008_aggregated_value_unit_length"),
    ]
    executor.migrate(targets)
    apps = executor.loader.project_state(targets).apps
    owner = apps.get_model("auth", "User").objects.create(username="upgrade")
    region = apps.get_model("maps", "Region").objects.create(name="Region", owner=owner)
    scenario = apps.get_model("inventories", "Scenario").objects.create(
        name="Scenario", region=region, owner=owner
    )
    material = apps.get_model("materials", "Material").objects.create(
        name="Wood", owner=owner
    )
    return apps, targets, scenario, material


class DeletedSeriesUpgradeTests(ControlledDatabaseBootstrapBase):
    def test_deleted_series_key_requires_matching_legacy_metadata(self):
        db = self._controlled_database()
        apps, _, scenario, material = _legacy_scenario(db)
        dataset = apps.get_model("maps", "GeoDataset").objects.create(
            name="Parks", region=scenario.region, owner=scenario.owner
        )
        algorithm = apps.get_model("inventories", "InventoryAlgorithm").objects.create(
            name="Parks", function_name="hamburg_park_production", geodataset=dataset
        )
        series = apps.get_model("materials", "SampleSeries").objects.create(
            pk=material.pk + 10,
            name="Old samples",
            material=material,
            owner=scenario.owner,
        )
        key = f"result_of_scenario_{scenario.pk}_algorithm_{algorithm.pk}_feedstock_{series.pk}_alt"
        layer = apps.get_model("layer_manager", "Layer").objects.create(
            name=algorithm.function_name,
            scenario=scenario,
            algorithm=algorithm,
            feedstock=material,
            geom_type="MultiPolygon",
            table_name=key,
        )
        layer.layer_fields.create(field_name="yield_average", data_type="float")
        with db.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{key}" (id serial PRIMARY KEY, geom geometry(MultiPolygon, 4326), '
                "yield_average double precision)"
            )
            cursor.execute(
                f'INSERT INTO "{key}" VALUES '  # noqa: S608
                "(1, ST_Multi(ST_MakeEnvelope(1, 1, 2, 2, 4326)), 12)"
            )

        def reject_unrelated_table():
            executor = MigrationExecutor(db)
            with self.assertRaisesRegex(ValueError, f"table for layer {layer.pk}"):
                executor.migrate(executor.loader.graph.leaf_nodes())
            self.assertIn(key, db.introspection.table_names())

        # A surviving series is not evidence of a deleted profile.
        reject_unrelated_table()
        layer.sample_series = series
        layer.save(update_fields=["sample_series"])
        series_id = series.pk
        series.delete()
        layer.refresh_from_db()
        self.assertIsNone(layer.sample_series_id)
        other = apps.get_model("materials", "Material").objects.create(
            pk=series_id, name="Other", owner=scenario.owner
        )
        conflict = apps.get_model(
            "inventories", "ScenarioInventoryConfiguration"
        ).objects.create(
            scenario=scenario,
            feedstock=other,
            inventory_algorithm=algorithm,
            geodataset=dataset,
        )
        reject_unrelated_table()
        conflict.delete()
        layer.run_id = uuid4()
        layer.save(update_fields=["run_id"])
        reject_unrelated_table()
        layer.run_id = None
        layer.geom_type = "Point"
        layer.save(update_fields=["run_id", "geom_type"])
        reject_unrelated_table()
        layer.geom_type = "MultiPolygon"
        layer.save(update_fields=["geom_type"])
        layer.layer_fields.update(field_name="other")
        reject_unrelated_table()
        layer.layer_fields.update(field_name="yield_average")

        executor = MigrationExecutor(db)
        executor.migrate(executor.loader.graph.leaf_nodes())
        migrated = Layer.objects.get(pk=layer.pk)
        self.assertEqual(migrated.table_name, key)
        self.assertIsNone(migrated.sample_series_id)
        self.assertEqual(migrated.feedstock_id, material.pk)
        self.assertEqual(migrated.features.get().amount, 12)
        self.assertNotIn(key, db.introspection.table_names())


class SeasonalUpgradeTests(ControlledDatabaseBootstrapBase):
    def test_summary_distinguishes_placeholder_from_recorded_uncertainty(self):
        db = self._controlled_database()
        apps, _, scenario, material = _legacy_scenario(db)
        calendar = apps.get_model(
            "distributions", "TemporalDistribution"
        ).objects.create(name="Harvest", owner=scenario.owner)
        layer = apps.get_model("layer_manager", "Layer").objects.create(
            name="Harvest",
            scenario=scenario,
            feedstock=material,
            geom_type="Point",
            table_name=f"result_of_scenario_{scenario.pk}_stream_1",
        )
        apps.get_model("layer_manager", "LayerAggregatedValue").objects.create(
            layer=layer, name="Total production", value=250, unit="kg/year"
        )
        distribution = apps.get_model(
            "layer_manager", "LayerAggregatedDistribution"
        ).objects.create(layer=layer, name="Seasonal production", distribution=calendar)
        component = apps.get_model("materials", "MaterialComponent").objects.create(
            name="Wood fraction", type="component", owner=scenario.owner
        )
        for name, deviation in (("Spring", 0), ("Autumn", 2)):
            step = apps.get_model("distributions", "Timestep").objects.create(
                name=name, distribution=calendar, owner=scenario.owner
            )
            group = apps.get_model("layer_manager", "DistributionSet").objects.create(
                aggregated_distribution=distribution, timestep=step
            )
            apps.get_model("layer_manager", "DistributionShare").objects.create(
                distribution_set=group,
                component=component,
                average=125,
                standard_deviation=deviation,
            )
        executor = MigrationExecutor(db)
        executor.migrate(executor.loader.graph.leaf_nodes())
        MaterialComponent.objects.get(pk=component.pk).delete()
        summary = ScenarioResult(Scenario.objects.get(pk=scenario.pk)).summary_dict()
        self.assertEqual(
            {
                step["name"]: step["composition"]["materials"][0]["standard_deviation"]
                for step in summary["timesteps"]
            },
            {"Spring": None, "Autumn": 0.002},
        )
        for step in summary["timesteps"]:
            share = step["composition"]["materials"][0]
            self.assertEqual(share["component_id"], component.pk)
            self.assertEqual(share["component"], component.name)


class ResultUpgradeTests(ControlledDatabaseBootstrapBase):
    def _converted_stream(self, apps, db, scenario, material, dataset):
        # The generic-to-stream conversion re-attached the live layer without
        # renaming its original algorithm table.
        algorithm = apps.get_model("inventories", "InventoryAlgorithm").objects.create(
            name="Count",
            source_module="inventories.algorithms",
            function_name="count_based_production",
            geodataset=dataset,
        )
        stream = apps.get_model("inventories", "InventoryStream").objects.create(
            scenario=scenario,
            material=material,
            geodataset=dataset,
            base_kind="feature_count",
        )
        key = f"result_of_scenario_{scenario.pk}_algorithm_{algorithm.pk}_feedstock_{material.pk}"
        layer = apps.get_model("layer_manager", "Layer").objects.create(
            name=algorithm.function_name,
            scenario=scenario,
            stream=stream,
            feedstock=material,
            geom_type="Point",
            table_name=key,
        )
        with db.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{key}" (id serial PRIMARY KEY, geom geometry(Point, 4326), '
                "production double precision)"
            )
            cursor.execute(
                f'INSERT INTO "{key}" VALUES '  # noqa: S608
                "(1, ST_SetSRID(ST_Point(0, 1), 4326), 2.5)"
            )
        return layer

    def test_existing_maps_values_and_staged_run_survive(self):
        db = self._controlled_database()
        apps, targets, scenario, material = _legacy_scenario(db)
        owner, region = scenario.owner, scenario.region
        stream = apps.get_model("inventories", "InventoryStream").objects.create(
            scenario=scenario,
            material=material,
            base_kind="direct",
            base_value=250,
            base_unit="kg / year",
        )
        calendar = apps.get_model(
            "distributions", "TemporalDistribution"
        ).objects.create(name="Harvest", owner=owner)
        timestep = apps.get_model("distributions", "Timestep").objects.create(
            name="Autumn", distribution=calendar, owner=owner
        )
        legacy = apps.get_model("layer_manager", "Layer")
        key = f"result_of_scenario_{scenario.pk}_stream_{stream.pk}"
        run_id = uuid4()
        for staged, table in ((False, key), (True, key + "_alt")):
            old = legacy.objects.create(
                name="sotasen_grass_to_protein",
                scenario=scenario,
                stream=stream,
                feedstock=material,
                geom_type="Point",
                table_name=table,
                staged=staged,
                run_id=run_id,
            )
            with db.cursor() as cursor:
                cursor.execute(
                    f'CREATE TABLE "{table}" (id serial PRIMARY KEY, geom geometry(Point, 4326), '
                    "production double precision, production_standard_deviation double precision, "
                    "label text, count integer)"
                )
                if not staged:
                    cursor.execute(
                        f'INSERT INTO "{table}" VALUES '  # noqa: S608
                        "(1, ST_SetSRID(ST_Point(1, 2), 4326), 250, 5, NULL, 0)"
                    )
                    live_pk = old.pk
            for name, value, unit in (
                ("Count", 1, ""),
                ("Total production", 250, "kilograms / year"),
                ("Total production standard deviation", 5, "kg/year"),
            ):
                apps.get_model("layer_manager", "LayerAggregatedValue").objects.create(
                    layer=old, name=name, value=value, unit=unit
                )
            distribution = apps.get_model(
                "layer_manager", "LayerAggregatedDistribution"
            ).objects.create(
                layer=old, name="Seasonal production", distribution=calendar
            )
            step = apps.get_model("layer_manager", "DistributionSet").objects.create(
                aggregated_distribution=distribution, timestep=timestep
            )
            apps.get_model("layer_manager", "DistributionShare").objects.create(
                distribution_set=step, average=125, standard_deviation=2
            )

        dataset = apps.get_model("maps", "GeoDataset").objects.create(
            name="Fields", region=region, owner=owner
        )
        algorithm = apps.get_model("inventories", "InventoryAlgorithm").objects.create(
            name="Grass", function_name="sotasen_grass_to_protein", geodataset=dataset
        )
        grass_key = f"result_of_scenario_{scenario.pk}_algorithm_{algorithm.pk}_feedstock_{material.pk}_alt"
        grass = legacy.objects.create(
            name="Grass",
            scenario=scenario,
            algorithm=algorithm,
            feedstock=material,
            geom_type="MultiPolygon",
            table_name=grass_key,
        )
        apps.get_model("layer_manager", "LayerAggregatedValue").objects.create(
            layer=grass,
            name="Total production",
            value=10,
            unit="Mg/a",
        )
        with db.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{grass_key}" (id serial PRIMARY KEY, geom geometry(MultiPolygon, 4326), '
                "dry_matter_mg_a double precision, recovered_protein_mg_a double precision)"
            )
            cursor.execute(
                f'INSERT INTO "{grass_key}" VALUES '  # noqa: S608
                "(1, ST_Multi(ST_MakeEnvelope(0, 0, 1, 1, 4326)), 10, 0.75)"
            )

        # Before the feedstock migration the key used the sample series ID.
        series = apps.get_model("materials", "SampleSeries").objects.create(
            pk=material.pk + 10, name="Park samples", material=material, owner=owner
        )
        sample = apps.get_model("materials", "Sample").objects.create(
            name="Average", series=series, material=material, owner=owner
        )
        group = apps.get_model("materials", "MaterialComponentGroup").objects.create(
            name="Macro components", owner=owner
        )
        wood = apps.get_model("materials", "MaterialComponent").objects.create(
            name="Wood fraction", type="component", owner=owner
        )
        unit = apps.get_model("properties", "Unit").objects.create(
            name="Fraction", owner=owner
        )
        apps.get_model("materials", "ComponentMeasurement").objects.create(
            sample=sample,
            component=wood,
            group=group,
            average=0.5,
            owner=owner,
            unit=unit,
        )
        other = apps.get_model("auth", "User").objects.create(username="other")
        for author in (owner, other):
            ambiguous = apps.get_model("materials", "MaterialComponent").objects.create(
                name="Unclear", type="component", owner=author
            )
            apps.get_model("materials", "ComponentMeasurement").objects.create(
                sample=sample,
                component=ambiguous,
                group=group,
                average=0.25,
                owner=owner,
                unit=unit,
            )
        stream.sample_series = series
        stream.composition_group = group
        stream.save(update_fields=["sample_series", "composition_group"])
        legacy.objects.filter(pk=live_pk).update(sample_series=series)
        for label in (wood.name, "Unknown measurement", "Unclear"):
            apps.get_model("layer_manager", "LayerAggregatedValue").objects.create(
                layer_id=live_pk, name=label, value=125, unit="kg/year"
            )
        park_algorithm = apps.get_model(
            "inventories", "InventoryAlgorithm"
        ).objects.create(
            name="Parks", function_name="hamburg_park_production", geodataset=dataset
        )
        park_key = f"result_of_scenario_{scenario.pk}_algorithm_{park_algorithm.pk}_feedstock_{series.pk}"
        park = legacy.objects.create(
            name="Parks",
            scenario=scenario,
            feedstock=material,
            sample_series=series,
            algorithm=park_algorithm,
            geom_type="MultiPolygon",
            table_name=park_key,
        )
        apps.get_model("layer_manager", "LayerAggregatedValue").objects.create(
            layer=park, name="Total production", value=12, unit="kg"
        )
        with db.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{park_key}" (id serial PRIMARY KEY, geom geometry(MultiPolygon, 4326), '
                "yield_average double precision, area double precision)"
            )
            cursor.execute(
                f'INSERT INTO "{park_key}" VALUES '  # noqa: S608
                "(1, ST_Multi(ST_MakeEnvelope(1, 1, 2, 2, 4326)), 12, 100)"
            )

        converted = self._converted_stream(apps, db, scenario, material, dataset)
        summary = legacy.objects.create(
            name="Deleted stream",
            scenario=scenario,
            feedstock=material,
            geom_type="Point",
            table_name=f"result_of_scenario_{scenario.pk}_stream_{converted.stream_id + 1}",
        )
        apps.get_model("layer_manager", "LayerAggregatedValue").objects.create(
            layer=summary, name="Total production", value=5, unit="kg/day"
        )

        # Never take ownership of a table from another scenario. A failed
        # attempt must also roll back all previously copied and dropped tables.
        wrong_key = f"result_of_scenario_{scenario.pk + 1}_stream_{stream.pk}"
        wrong = legacy.objects.create(
            name="Mismatched key",
            scenario=scenario,
            feedstock=material,
            stream=stream,
            geom_type="Point",
            table_name=wrong_key,
        )
        with db.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{wrong_key}" (id serial PRIMARY KEY, geom geometry(Point, 4326))'
            )
        executor = MigrationExecutor(db)
        with self.assertRaisesRegex(ValueError, f"table for layer {wrong.pk}"):
            executor.migrate(executor.loader.graph.leaf_nodes())
        self.assertTrue(
            {key, key + "_alt", grass_key, wrong_key}.issubset(
                db.introspection.table_names()
            )
        )
        self.assertEqual(Layer.all_objects.count(), 0)
        wrong.delete()
        wrong_material_key = f"result_of_scenario_{scenario.pk}_algorithm_{park_algorithm.pk}_feedstock_{series.pk + 1}"
        with db.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{wrong_material_key}" (id serial PRIMARY KEY, geom geometry(Point, 4326))'
            )
        park.table_name = wrong_material_key
        park.save(update_fields=["table_name"])
        executor = MigrationExecutor(db)
        with self.assertRaisesRegex(ValueError, f"table for layer {park.pk}"):
            executor.migrate(executor.loader.graph.leaf_nodes())
        self.assertIn(wrong_material_key, db.introspection.table_names())
        park.table_name = park_key
        park.save(update_fields=["table_name"])

        converted_stream = converted.stream
        converted_stream.base_kind = "area"
        converted_stream.save(update_fields=["base_kind"])
        executor = MigrationExecutor(db)
        with self.assertRaisesRegex(ValueError, f"table for layer {converted.pk}"):
            executor.migrate(executor.loader.graph.leaf_nodes())
        self.assertIn(converted.table_name, db.introspection.table_names())
        converted_stream.base_kind = "feature_count"
        converted_stream.save(update_fields=["base_kind"])

        executor = MigrationExecutor(db)
        executor.migrate(executor.loader.graph.leaf_nodes())
        self.assertIn(wrong_key, db.introspection.table_names())
        migrated_stream = Layer.objects.get(table_name=converted.table_name)
        self.assertEqual(migrated_stream.stream_id, converted_stream.pk)
        self.assertIsNone(migrated_stream.algorithm_id)
        self.assertEqual(migrated_stream.features.get().amount, 2.5)
        self.assertNotIn(converted.table_name, db.introspection.table_names())
        migrated_park = Layer.objects.get(table_name=park_key)
        self.assertEqual(migrated_park.sample_series_id, series.pk)
        self.assertEqual(migrated_park.result_values.get(kind="total").unit, "kg")
        polygon = migrated_park.features.get()
        self.assertEqual(polygon.amount, 12)
        self.assertEqual(polygon.properties, {"area": 100, "yield_average": 12})
        migrated_summary = Layer.objects.get(pk=summary.pk)
        self.assertFalse(migrated_summary.features.exists())
        amount = migrated_summary.result_values.get(kind="total")
        self.assertEqual((amount.amount, amount.unit), (5, "kg/day"))
        migrated_grass = Layer.objects.get(pk=grass.pk)
        self.assertEqual(migrated_grass.mass_basis, "dry")
        self.assertEqual(migrated_grass.table_name, grass_key)
        field = migrated_grass.features.get()
        self.assertEqual(field.amount, 10)
        self.assertEqual(
            field.properties, {"dry_matter_mg_a": 10, "recovered_protein_mg_a": 0.75}
        )
        layer = Layer.objects.get(stream_id=stream.pk)
        self.assertEqual(
            (layer.pk, layer.table_name, layer.stream_id), (live_pk, key, stream.pk)
        )
        self.assertEqual(layer.mass_basis, "unspecified")
        feature = layer.features.get()
        self.assertEqual(feature.geom.coords, (1, 2))
        self.assertEqual(feature.properties, {"label": None, "count": 0})
        self.assertEqual((feature.amount, feature.standard_deviation), (0.25, 0.005))
        total = layer.result_values.get(kind="total")
        self.assertEqual(
            (total.amount, total.standard_deviation, total.unit), (0.25, 0.005, "Mg/a")
        )
        self.assertEqual(layer.result_values.get(kind="metric", name="Count").amount, 1)
        component = layer.result_values.get(kind="component")
        self.assertEqual(component.component_id, wood.pk)
        self.assertEqual((component.amount, component.unit), (0.125, "Mg/a"))
        for name in ("Unknown measurement", "Unclear"):
            unknown = layer.result_values.get(name=name)
            self.assertEqual(
                (unknown.kind, unknown.amount, unknown.unit), ("metric", 125, "kg/year")
            )
            self.assertIsNone(unknown.component_id)
        share = layer.result_values.get(timestep_id=timestep.pk)
        self.assertEqual(
            (share.amount, share.standard_deviation, share.unit), (0.125, 0.002, "Mg/a")
        )
        staged = Layer.all_objects.get(staged=True)
        self.assertEqual(staged.run_id, run_id)
        self.assertFalse(staged.features.exists())
        tables = db.introspection.table_names()
        for retired in (key, key + "_alt", grass_key, park_key, "layer_manager_layer"):
            self.assertNotIn(retired, tables)
        staged.publish()
        self.assertEqual(Layer.objects.get(table_name=key).pk, staged.pk)
        next_layer = Layer.all_objects.create(
            name="Next",
            geom_type="Point",
            table_name=key + "_staged",
            scenario_id=scenario.pk,
            feedstock_id=material.pk,
            stream_id=stream.pk,
            staged=True,
        )
        self.assertGreater(next_layer.pk, summary.pk)

        with self.assertRaises(IrreversibleError):
            MigrationExecutor(db).migrate(targets)
        self.assertTrue(Layer.objects.get(pk=park.pk).features.exists())
