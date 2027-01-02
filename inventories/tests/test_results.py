"""Storage, publication and consumption of fixed inventory results."""

from uuid import uuid4

from django.apps import apps
from django.contrib.auth.models import User
from django.contrib.gis.geos import Point
from django.db import connection
from django.db.models.deletion import ProtectedError
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from distributions.models import TemporalDistribution, Timestep
from inventories.evaluations import ScenarioResult
from inventories.models import InventoryAlgorithm, Layer, ScenarioInventoryConfiguration
from inventories.tests.test_streams import StreamTestBase
from materials.models import Material, MaterialComponent
from utils.exceptions import UnitMismatchError


class FixedResultTests(StreamTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.scenario.owner = User.objects.create_user(username="results-owner")
        cls.scenario.save()

    def store(self, stream, results=None, **kwargs):
        return Layer.objects.create_or_replace(
            name=stream.label,
            scenario=self.scenario,
            feedstock=stream.material,
            stream=stream,
            results=results if results is not None else stream.evaluate(),
            run_id=kwargs.pop("run_id", uuid4()),
            **kwargs,
        )

    def test_both_live_and_staged_results_protect_their_algorithm(self):
        for staged in (False, True):
            with self.subTest(staged=staged):
                algorithm = InventoryAlgorithm.objects.create(
                    name=f"Protected {staged}", geodataset=self.dataset
                )
                layer = Layer.objects.create_or_replace(
                    algorithm=algorithm,
                    name="Protected",
                    scenario=self.scenario,
                    feedstock=self.material,
                    staged=staged,
                    results={"features": [], "geom_type": "Point"},
                )
                with self.assertRaises(ProtectedError):
                    algorithm.delete()
                self.assertTrue(Layer.all_objects.filter(pk=layer.pk).exists())

    def test_no_runtime_schema_changes_or_model_registration(self):
        stream = self.yielding_count_stream()
        before = set(apps.get_models())
        with CaptureQueriesContext(connection) as queries:
            layer = self.store(stream)
        self.assertEqual(
            [
                q["sql"]
                for q in queries
                if q["sql"].startswith(("CREATE ", "ALTER ", "DROP "))
            ],
            [],
        )
        self.assertEqual(set(apps.get_models()), before)
        self.assertEqual(layer._meta.app_label, "inventories")
        self.assertEqual(
            layer.features.model, apps.get_model("inventories", "ResultFeature")
        )
        self.assertEqual(
            layer.result_values.model, apps.get_model("inventories", "ResultValue")
        )
        self.assertEqual(layer.features.count(), 2)
        self.assertNotIn(layer.table_name, connection.introspection.table_names())

    def test_normalizes_flows_not_indicators_and_retains_sparse_properties(self):
        stream = self.direct_stream()
        run_id = uuid4()
        geom = Point(0, 0, srid=4326)
        results = {
            "features": [
                {"geom": geom, "production": 0, "extra": None, "count": 0},
                {
                    "geom": geom,
                    "production": 250,
                    "production_standard_deviation": 5,
                    "late": {"data": [False, "a"]},
                },
            ],
            "aggregated_values": [
                {"name": "Count", "value": 2, "unit": ""},
                {"name": "Harvest", "kind": "total", "value": 250, "unit": "kg/year"},
                {
                    "name": "Total production standard deviation",
                    "value": 5,
                    "unit": "kg/year",
                },
            ],
        }
        layer = self.store(stream, results, run_id=run_id)
        first, last = layer.features.order_by("pk")
        self.assertTrue(first.geom.equals(geom))
        self.assertEqual(first.amount, 0)
        self.assertIsNone(first.standard_deviation)
        self.assertEqual(first.properties, {"extra": None, "count": 0})
        self.assertAlmostEqual(last.amount, 0.25)
        self.assertAlmostEqual(last.standard_deviation, 0.005)
        self.assertEqual(last.properties, {"late": {"data": [False, "a"]}})
        self.assertEqual(results["features"][1]["production"], 250)
        total = layer.result_values.get(kind="total")
        self.assertEqual(total.layer.run_id, run_id)
        self.assertEqual(total.layer.stream, stream)
        self.assertEqual(total.layer.feedstock, self.material)
        self.assertFalse(total.process_step)
        self.assertEqual(total.unit, "Mg/a")
        self.assertAlmostEqual(total.amount, 0.25)
        self.assertAlmostEqual(total.standard_deviation, 0.005)
        self.assertEqual(layer.result_values.get(name="Count").amount, 2)
        self.assertEqual(layer.result_values.count(), 2)
        self.assertEqual(
            ScenarioResult(self.scenario).total_production().data, {"Total": 0.25}
        )

    def test_seasonal_and_component_rows_never_inflate_the_annual_total(self):
        calendar = TemporalDistribution.objects.create(name="Harvest windows")
        early = Timestep.objects.create(name="Early", distribution=calendar, order=1)
        late = Timestep.objects.create(name="Late", distribution=calendar, order=2)
        wood = MaterialComponent.objects.create(name="Wood")
        stream = self.direct_stream()
        results = stream.evaluate()
        results["aggregated_values"].append(
            {"name": "Wood", "component": wood.pk, "value": 60, "unit": "Mg/a"}
        )
        results["aggregated_distributions"] = [
            {
                "name": "Harvest windows",
                "distribution": calendar.pk,
                "sets": [
                    {
                        "timestep": early.pk,
                        "shares": [
                            {
                                "component": wood.pk,
                                "average": 20,
                                "standard_deviation": 0.0125,
                            }
                        ],
                    },
                    {
                        "timestep": late.pk,
                        "shares": [{"component": wood.pk, "average": 40}],
                    },
                ],
            }
        ]
        layer = self.store(stream, results)
        layer.result_values.filter(kind="total").update(name="Biomass")
        self.assertEqual(layer.result_values.get(kind="component").component, wood)
        share = layer.result_values.get(timestep=early, component=wood)
        self.assertEqual(share.amount, 20)
        self.assertEqual(share.standard_deviation, 0.0125)
        result = ScenarioResult(self.scenario)
        self.assertEqual(
            result.total_production_per_feedstock().data, {self.material.name: 100}
        )
        (series,) = result.seasonal_production_per_component()
        self.assertEqual(series.data, {"Early": 20, "Late": 40})
        self.assertEqual(series.label, f"{self.material.name}: Wood")
        summary = result.summary_dict()
        self.assertEqual(summary["totals"][0]["amount"], 100)
        exported = summary["timesteps"][0]["composition"]["materials"][0]
        self.assertEqual(exported["amount"], 20)
        self.assertEqual(exported["component"], "Wood")
        self.assertEqual(exported["standard_deviation"], 0.0125)

    def test_deleting_components_preserves_annual_and_seasonal_breakdowns(self):
        calendar = TemporalDistribution.objects.create(name="Harvest")
        step = Timestep.objects.create(name="Autumn", distribution=calendar)
        stream = self.direct_stream()
        results = stream.evaluate()
        shares = []
        components = {}
        for owner, amount in ((self.scenario.owner, 40), (self.material.owner, 60)):
            wood = MaterialComponent.objects.create(name="Wood", owner=owner)
            components[wood.pk] = amount
            results["aggregated_values"].append(
                {
                    "name": wood.name,
                    "component": wood.pk,
                    "value": amount,
                    "unit": "Mg/a",
                }
            )
            shares.append(
                {"component": wood.pk, "average": amount, "standard_deviation": 0}
            )
        results["aggregated_distributions"] = [
            {"name": "Harvest", "sets": [{"timestep": step.pk, "shares": shares}]}
        ]
        layer = self.store(stream, results)
        MaterialComponent.objects.filter(pk__in=components).delete()
        self.assertFalse(layer.result_values.filter(component__isnull=False).exists())
        result = ScenarioResult(self.scenario)
        charts = result.get_charts()
        annual = charts["componentBarChart0"]
        self.assertEqual(len(set(annual["labels"])), 2)
        self.assertEqual(annual["data"][0]["data"], [40, 60])
        series = result.seasonal_production_per_component()
        self.assertEqual([s.data for s in series], [{"Autumn": 40}, {"Autumn": 60}])
        exported = result.summary_dict()["timesteps"][0]["composition"]["materials"]
        self.assertEqual({v["component_id"]: v["amount"] for v in exported}, components)
        self.assertEqual({v["component"] for v in exported}, {"Wood"})
        self.assertEqual({v["standard_deviation"] for v in exported}, {0})
        self.assertEqual(result.total_production().data, {"Total": 100})

    def test_partial_edits_only_change_the_snapshot_when_saving_the_component(self):
        layer = self.store(self.direct_stream())
        wood = MaterialComponent.objects.create(name="Wood")
        bark = MaterialComponent.objects.create(name="Bark")
        value = layer.result_values.create(
            kind="component", name="Fraction", component=wood, amount=12, unit="Mg/a"
        )
        value.component = bark
        value.amount = 10
        value.save(update_fields=["amount"])
        value.refresh_from_db()
        self.assertEqual(
            (value.source_component_id, value.component_name), (wood.pk, "Wood")
        )
        value.component = bark
        value.save(update_fields=["component"])
        value.refresh_from_db()
        self.assertEqual(
            (value.source_component_id, value.component_name), (bark.pk, "Bark")
        )

    def edit_result_value(self, value, **changes):
        self.client.force_login(User.objects.create_superuser(username="result-editor"))
        return self.client.post(
            reverse("admin:inventories_resultvalue_change", args=[value.pk]),
            {
                "layer": value.layer_id,
                "kind": value.kind,
                "name": value.name,
                "unit": value.unit,
                "amount": value.amount,
                "component": value.component_id or "",
                "timestep": value.timestep_id or "",
                "standard_deviation": "",
                "_save": "Save",
                **changes,
            },
        )

    def seasonal_value(self):
        calendar = TemporalDistribution.objects.create(name="Harvest")
        return self.store(self.direct_stream()).result_values.create(
            kind="seasonal",
            name="Seasonal production",
            component=MaterialComponent.objects.create(name="Wood"),
            timestep=Timestep.objects.create(name="Autumn", distribution=calendar),
            amount=12,
            unit="Mg/a",
        )

    def test_admin_clearing_a_component_removes_its_attribution(self):
        value = self.seasonal_value()
        response = self.edit_result_value(value, component="")
        self.assertEqual(response.status_code, 302)
        value.refresh_from_db()
        self.assertIsNone(value.component_id)
        result = ScenarioResult(self.scenario)
        (series,) = result.seasonal_production_per_component()
        self.assertEqual(series.label, self.material.name)
        (step,) = result.summary_dict()["timesteps"]
        (entry,) = step["composition"]["materials"]
        self.assertIsNone(entry["component"])
        self.assertIsNone(entry["component_id"])
        self.assertEqual(entry["amount"], 12)

    def test_admin_amount_edit_keeps_a_deleted_component_snapshot(self):
        value = self.seasonal_value()
        component_id = value.component_id
        value.component.delete()
        value.refresh_from_db()
        response = self.edit_result_value(value, amount="14")
        self.assertEqual(response.status_code, 302)
        value.refresh_from_db()
        self.assertEqual(value.amount, 14)
        self.assertEqual(value.source_component_id, component_id)
        self.assertEqual(value.component_name, "Wood")

    def test_admin_cannot_remove_the_timestep_from_a_seasonal_amount(self):
        value = self.seasonal_value()
        step = value.timestep_id
        response = self.edit_result_value(value, timestep="")
        self.assertEqual(response.status_code, 200)
        self.assertFormError(
            response.context["adminform"].form,
            "timestep",
            "Seasonal results require a timestep.",
        )
        value.refresh_from_db()
        self.assertEqual(value.timestep_id, step)

    def test_admin_can_edit_a_total_without_a_component_step_or_uncertainty(self):
        layer = self.store(self.direct_stream())
        total = layer.result_values.get(kind="total")
        response = self.edit_result_value(total, amount="45.5")
        self.assertRedirects(
            response,
            reverse("admin:inventories_resultvalue_changelist"),
            fetch_redirect_response=False,
        )
        total.refresh_from_db()
        self.assertEqual(total.amount, 45.5)
        self.assertIsNone(total.component_id)
        self.assertIsNone(total.timestep_id)
        self.assertIsNone(total.standard_deviation)

    def test_component_charts_show_source_values_separately_per_layer(self):
        wood = MaterialComponent.objects.create(name="Wood")
        for basis, amount in (("fresh", 100), ("dry", 45)):
            stream = self.direct_stream(mass_basis=basis)
            results = stream.evaluate()
            component = {
                "name": wood.name,
                "component": wood.pk,
                "value": amount,
                "unit": "kg/year",
            }
            results["aggregated_values"].extend(
                [component, {**component, "process_step": "grinder", "value": 2}]
            )
            self.store(stream, results)

        charts = ScenarioResult(self.scenario).get_charts()
        self.assertEqual(len(charts), 2)
        for chart, amount in zip(charts.values(), [0.1, 0.045], strict=True):
            self.assertIn("Production per component", chart["title"])
            self.assertEqual(chart["unit"], "Mg/a")
            self.assertEqual(chart["labels"], ["Wood"])
            self.assertEqual(chart["data"][0]["data"], [amount])

    def test_seasonal_legend_treats_component_labels_as_text(self):
        calendar = TemporalDistribution.objects.create(name="Harvest windows")
        step = Timestep.objects.create(name="Autumn", distribution=calendar)
        component = MaterialComponent.objects.create(name="Wood <fine> & chips")
        layer = self.store(self.direct_stream())
        layer.result_values.create(
            name="Seasonal production",
            kind="seasonal",
            component=component,
            timestep=step,
            amount=0.02,
            unit="Mg/a",
        )
        self.client.force_login(self.scenario.owner)
        response = self.client.get(reverse("scenario-result", args=[self.scenario.pk]))
        self.assertContains(response, "Stream Material: Wood &lt;fine&gt; &amp; chips")
        self.assertNotContains(response, "generateLegend()")

    def test_sparse_calendars_are_aligned_without_inventing_summary_values(self):
        calendar = TemporalDistribution.objects.create(name="Months")
        jan = Timestep.objects.create(name="Jan", distribution=calendar)
        feb = Timestep.objects.create(name="Feb", distribution=calendar)
        for timestep, amount in ((feb, 75), (jan, 25)):
            stream = self.direct_stream(mass_basis="dry")
            results = stream.evaluate()
            results["aggregated_values"][0].update(value=amount, unit="kg/year")
            results["aggregated_distributions"] = [
                {
                    "name": "Seasonal production",
                    "distribution": calendar.pk,
                    "sets": [
                        {
                            "timestep": timestep.pk,
                            "shares": [{"component": None, "average": amount}],
                        }
                    ],
                }
            ]
            self.store(stream, results)
        result = ScenarioResult(self.scenario)
        self.assertEqual(list(result.distributions()), [calendar])
        chart = result.get_charts()["seasonalFeedstockBarChart"]
        self.assertEqual(chart["labels"], ["Jan", "Feb"])
        self.assertEqual(chart["unit"], "Mg/a")
        self.assertEqual([d["data"] for d in chart["data"]], [[0, 0.075], [0.025, 0]])
        self.client.force_login(self.scenario.owner)
        url = reverse("scenario-download-result-summary", args=[self.scenario.pk])
        data = self.client.get(url).json()
        (total,) = data["totals"]
        self.assertEqual(
            (total["amount"], total["unit"], total["mass_basis"]), (0.1, "Mg/a", "dry")
        )
        for step, expected in zip(data["timesteps"], [0.025, 0.075], strict=True):
            (material,) = step["composition"]["materials"]
            self.assertEqual(material["amount"], expected)
            self.assertEqual(material["mass_basis"], "dry")
            self.assertEqual(material["unit"], "Mg/a")

    def test_staging_is_hidden_retries_replace_and_publish_cascades(self):
        stream = self.direct_stream()
        live = self.store(stream)
        first = live.features.get()
        total = live.result_values.get()
        run_id = uuid4()
        staged = self.store(stream, staged=True, run_id=run_id)
        replacement = stream.evaluate()
        replacement["aggregated_values"][0]["value"] = 120
        staged = self.store(stream, replacement, staged=True, run_id=run_id)
        self.assertEqual(Layer.all_objects.filter(stream=stream).count(), 2)
        self.assertEqual(list(self.scenario.layer_set.all()), [live])
        self.assertEqual(
            ScenarioResult(self.scenario).total_production().data, {"Total": 100}
        )
        staged.publish()
        self.assertEqual(list(self.scenario.layer_set.all()), [staged])
        self.assertEqual(
            ScenarioResult(self.scenario).total_production().data, {"Total": 120}
        )
        self.assertEqual(staged.features.count(), 1)
        self.assertFalse(type(first).objects.filter(pk=first.pk).exists())
        self.assertFalse(type(total).objects.filter(pk=total.pk).exists())

    def test_equal_names_do_not_merge_different_materials_or_timesteps(self):
        other_owner = User.objects.create_user(username="second-source")
        material = Material.objects.create(name=self.material.name, owner=other_owner)
        for source, amount in ((self.material, 40), (material, 30)):
            calendar = TemporalDistribution.objects.create(
                name="Harvest", owner=source.owner
            )
            step = Timestep.objects.create(
                name="Early", distribution=calendar, owner=source.owner
            )
            stream = self.direct_stream(base_value=amount)
            stream.material = source
            stream.save()
            layer = self.store(stream)
            layer.result_values.create(
                name="Seasonal production",
                kind="seasonal",
                timestep=step,
                amount=amount,
                unit="Mg/a",
            )
        results = ScenarioResult(self.scenario)
        charts = results.get_charts()
        annual = charts["productionPerFeedstockBarChart"]
        self.assertEqual(len(set(annual["labels"])), 2)
        self.assertEqual(annual["data"][0]["data"], [40, 30])
        seasonal = charts["seasonalFeedstockBarChart"]
        self.assertEqual(len(set(seasonal["labels"])), 2)
        self.assertEqual(len({ds["label"] for ds in seasonal["data"]}), 2)
        self.assertEqual([ds["data"] for ds in seasonal["data"]], [[40, 0], [0, 30]])
        summary = results.summary_dict()
        self.assertEqual(
            {t["material_id"]: t["amount"] for t in summary["totals"]},
            {self.material.pk: 40, material.pk: 30},
        )
        self.assertEqual(len({s["id"] for s in summary["timesteps"]}), 2)

    def test_equal_component_names_keep_both_measurements_in_the_chart(self):
        stream = self.direct_stream()
        results = stream.evaluate()
        for owner, amount in ((self.material.owner, 40), (self.scenario.owner, 60)):
            component = MaterialComponent.objects.create(name="Wood", owner=owner)
            results["aggregated_values"].append(
                {
                    "name": component.name,
                    "component": component.pk,
                    "value": amount,
                    "unit": "Mg/a",
                }
            )
        self.store(stream, results)
        chart = ScenarioResult(self.scenario).get_charts()["componentBarChart0"]
        self.assertEqual(len(set(chart["labels"])), 2)
        self.assertEqual(chart["data"][0]["data"], [40, 60])

    def test_new_material_does_not_reuse_another_materials_legacy_series_key(self):
        algorithm = InventoryAlgorithm.objects.create(
            name="Parks", geodataset=self.dataset
        )
        material = Material.objects.create(name="Grass")
        previous_key = (
            f"result_of_scenario_{self.scenario.pk}_algorithm_{algorithm.pk}"
            f"_feedstock_{material.pk}"
        )
        previous = Layer.objects.create(
            scenario=self.scenario,
            algorithm=algorithm,
            feedstock=self.material,
            table_name=previous_key,
            name="Previous",
            geom_type="Point",
        )
        new = Layer.objects.create_or_replace(
            scenario=self.scenario,
            algorithm=algorithm,
            feedstock=material,
            name="New",
            results={"features": [], "geom_type": "Point"},
            staged=True,
            run_id=uuid4(),
        )
        new.publish()
        self.assertEqual(Layer.objects.get(table_name=previous_key), previous)
        self.assertNotEqual(new.table_name, previous_key)
        self.assertEqual(Layer.objects.get(table_name=new.table_name), new)

    def test_failed_replacement_leaves_all_previous_rows_intact(self):
        stream = self.direct_stream()
        layer = self.store(stream)
        results = stream.evaluate()
        results["features"][0]["bad"] = object()
        with self.assertRaises(TypeError):
            self.store(stream, results)
        self.assertEqual(Layer.objects.get().run_id, layer.run_id)
        self.assertEqual(layer.features.get().amount, 100)
        self.assertEqual(layer.result_values.get().amount, 100)

    def test_non_annual_and_unknown_units_keep_their_labels_and_magnitudes(self):
        stream = self.direct_stream()
        for unit in (
            "kg",
            "Mg",
            "kg/day",
            "g / month",
            "kg DM/a",
            "m²",
            "unknown",
            "",
            "-",
            "kg/(",
            "1/0",
        ):
            with self.subTest(unit=unit):
                results = stream.evaluate()
                results["aggregated_values"][0]["unit"] = unit
                layer = self.store(stream, results)
                value = layer.result_values.get()
                self.assertEqual((value.amount, value.unit), (100, unit))
                self.assertEqual(layer.features.get().amount, 100)
                chart = ScenarioResult(self.scenario).get_charts()[
                    "productionPerFeedstockBarChart"
                ]
                self.assertNotIn("annual", chart["title"])

    def test_explicit_annual_rates_preserve_the_case_of_mass_prefixes(self):
        stream = self.direct_stream()
        for unit, expected in (
            ("kg / a", 0.1),
            ("kg per year", 0.1),
            ("g/year", 1e-4),
            ("mg/a", 1e-7),
            ("Mg/yr", 100),
            ("megagrams / year", 100),
            ("tonnes / yr", 100),
            ("t/a", 100),
        ):
            with self.subTest(unit=unit):
                results = stream.evaluate()
                results["aggregated_values"][0]["unit"] = unit
                layer = self.store(stream, results)
                total = layer.result_values.get()
                self.assertEqual(total.unit, "Mg/a")
                self.assertAlmostEqual(total.amount, expected)
                self.assertAlmostEqual(layer.features.get().amount, expected)

    def test_process_step_does_not_change_the_source_amount_or_unit(self):
        stream = self.direct_stream()
        results = stream.evaluate()
        calendar = TemporalDistribution.objects.create(name="Harvest")
        step = Timestep.objects.create(name="Early", distribution=calendar)
        results["aggregated_values"].append(
            {
                "kind": "total",
                "name": "Separated",
                "process_step": "separator",
                "value": 2500,
                "unit": "kg/year",
            }
        )
        results["aggregated_values"].append(
            {
                "name": "Total production standard deviation",
                "process_step": "separator",
                "value": 20,
                "unit": "kg/year",
            }
        )
        results["aggregated_distributions"] = [
            {
                "name": "Seasonal production",
                "process_step": "separator",
                "sets": [
                    {
                        "timestep": step.pk,
                        "shares": [
                            {
                                "component": None,
                                "average": 1200,
                                "standard_deviation": 10,
                            }
                        ],
                    }
                ],
            }
        ]
        layer = self.store(stream, results)
        output = layer.result_values.get(kind="total", process_step="separator")
        self.assertEqual((output.amount, output.standard_deviation), (2.5, 0.02))
        seasonal = layer.result_values.get(kind="seasonal")
        self.assertEqual(seasonal.process_step, "separator")
        self.assertEqual((seasonal.amount, seasonal.standard_deviation), (1.2, 0.01))
        self.assertEqual(layer.features.get().amount, 100)
        (source,) = layer.aggregates
        self.assertIsNone(source.standard_deviation)
        result = ScenarioResult(self.scenario)
        self.assertEqual(result.total_production().data, {"Total": 100})
        self.assertNotIn("seasonalFeedstockBarChart", result.get_charts())
        self.assertEqual(result.summary_dict()["timesteps"], [])

    def test_staging_does_not_replace_a_different_run(self):
        stream = self.direct_stream()
        old = self.store(stream, staged=True)
        current = self.store(stream, staged=True)
        current.publish()
        old.refresh_from_db()
        self.assertTrue(old.staged)
        self.assertNotEqual(old.pk, current.pk)
        self.assertEqual(Layer.objects.get(), current)

    def test_mass_basis_is_a_snapshot_and_mixed_bases_are_not_summed(self):
        fresh = self.direct_stream(mass_basis="fresh")
        dry = self.direct_stream(mass_basis="dry")
        layer = self.store(fresh)
        self.store(dry)
        fresh.mass_basis = "dry"
        fresh.save()
        layer.refresh_from_db()
        self.assertEqual(layer.mass_basis, "fresh")
        result = ScenarioResult(self.scenario)
        with self.assertRaises(UnitMismatchError):
            result.total_production()
        with self.assertRaises(UnitMismatchError):
            result.total_production_per_feedstock()
        self.assertNotIn("productionPerFeedstockBarChart", result.get_charts())
        self.client.force_login(self.scenario.owner)
        page = self.client.get(reverse("scenario-result", args=[self.scenario.pk]))
        self.assertContains(page, "Fresh matter")
        self.assertContains(page, "Dry matter")
        self.assertContains(page, "different mass bases")
        response = self.client.get(
            reverse("scenario-download-result-summary", args=[self.scenario.pk])
        )
        self.assertEqual(response.status_code, 400)

    def test_map_keeps_flat_properties_and_versions_are_scoped_to_the_layer(self):
        self.scenario.publication_status = "published"
        self.scenario.save()
        stream = self.direct_stream(base_standard_deviation=1.5)
        another = self.direct_stream()
        layer = self.store(stream)
        other = self.store(another)
        staged = self.store(stream, staged=True)

        def url(name, target):
            return reverse(name, kwargs={"layer_name": target.table_name})

        for name in ("data-result-layer", "data-result-layer-version"):
            self.assertEqual(self.client.get(url(name, staged)).status_code, 404)
        response = self.client.get(url("data-result-layer", layer))
        (feature,) = response.json()["features"]
        self.assertEqual(
            feature["properties"],
            {"production": 100, "production_standard_deviation": 1.5},
        )
        token_url = url("data-result-layer-version", layer)
        token = response["X-Data-Version"]
        other.features.update(amount=1)
        self.assertEqual(self.client.get(token_url).json()["version"], token)
        layer.features.update(properties={"new": 0})
        self.assertNotEqual(self.client.get(token_url).json()["version"], token)
        response = self.client.get(url("data-result-layer", layer))
        self.assertEqual(response.json()["features"][0]["properties"]["new"], 0)
        layer.result_values.update(standard_deviation=0)
        self.assertNotEqual(
            self.client.get(token_url).json()["version"], response["X-Data-Version"]
        )
        for changes in (
            {"amount": 0},
            {"standard_deviation": 0},
            {"geom": Point(1, 2, srid=4326)},
        ):
            with self.subTest(changes=changes):
                token = self.client.get(token_url).json()["version"]
                layer.features.update(**changes)
                self.assertNotEqual(self.client.get(token_url).json()["version"], token)

    def test_publishing_a_scenario_does_not_publish_its_private_dataset_name(self):
        self.scenario.publication_status = "published"
        self.scenario.save()
        self.dataset.owner = self.scenario.owner
        self.dataset.name = "Private source name"
        self.dataset.save()
        algorithm = InventoryAlgorithm.objects.create(
            name="Harvest", geodataset=self.dataset
        )
        ScenarioInventoryConfiguration.objects.create(
            scenario=self.scenario,
            feedstock=self.material,
            geodataset=self.dataset,
            inventory_algorithm=algorithm,
        )
        Layer.objects.create_or_replace(
            algorithm=algorithm,
            name=algorithm.name,
            scenario=self.scenario,
            feedstock=self.material,
            results={"features": [], "geom_type": "Point"},
        )
        layer = self.store(self.yielding_count_stream())
        urls = [
            reverse("scenario-detail", args=[self.scenario.pk]),
            reverse("scenario-result", args=[self.scenario.pk]),
            reverse(
                "scenario-result-map",
                args=[self.scenario.pk, algorithm.pk, self.material.pk],
            ),
            layer.feature_table_url(),
        ]
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, "Private reference")
                self.assertNotContains(response, self.dataset.name)
        self.client.force_login(self.scenario.owner)
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, self.dataset.name)
                self.assertIn("no-store", response.headers.get("Cache-Control", ""))

    def test_map_distinguishes_missing_production_from_explicit_null_and_zero(self):
        stream = self.direct_stream()
        results = stream.evaluate()
        properties = [
            {"label": "Not evaluated"},
            {"production": None, "production_standard_deviation": None},
            {"production": 0, "production_standard_deviation": 0},
        ]
        results["features"] = [
            {"geom": Point(i, 0, srid=4326), **attrs}
            for i, attrs in enumerate(properties)
        ]
        layer = self.store(stream, results)
        self.client.force_login(self.scenario.owner)
        url = reverse("data-result-layer", kwargs={"layer_name": layer.table_name})
        features = self.client.get(url).json()["features"]
        self.assertEqual([f["properties"] for f in features], properties)
