from unittest.mock import patch

from django.contrib.gis.geos import GEOSGeometry, Point
from django.test import TestCase

from distributions.models import TemporalDistribution, Timestep
from inventories import evaluator
from inventories.algorithms import InventoryAlgorithmsBase
from inventories.models import InventoryAlgorithm, Scenario
from maps.models import Catchment, GeoDataset, Region
from materials.models import Material, MaterialComponent, SampleSeries
from sources.greenhouses.inventory.algorithms import InventoryAlgorithms
from sources.greenhouses.models import (
    Culture,
    Greenhouse,
    GreenhouseGrowthCycle,
    GrowthShare,
    GrowthTimeStepSet,
    NantesGreenhouses,
)

CATCHMENT_WKT = "MULTIPOLYGON(((-2 47, -1 47, -1 48, -2 48, -2 47)))"


def aggregated_value(result, name):
    return next(
        entry["value"] for entry in result["aggregated_values"] if entry["name"] == name
    )


class NantesGreenhouseProductionTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.region = Region.objects.create(name="Nantes")
        cls.region.geom = GEOSGeometry(CATCHMENT_WKT, srid=4326)
        cls.region.save(update_fields=["borders"])
        cls.catchment = Catchment.objects.create(name="Nantes", region=cls.region)
        cls.scenario = Scenario.objects.create(
            name="Nantes scenario", region=cls.region, catchment=cls.catchment
        )
        distribution = TemporalDistribution.objects.get(name="Months of the year")
        cls.timestep = Timestep.objects.create(name="Jan", distribution=distribution)
        cls.feedstock = SampleSeries.objects.create(
            name="Tomato residues",
            material=Material.objects.create(name="Greenhouse residues"),
        )
        cls.culture = Culture.objects.create(name="Tomato", residue=cls.feedstock)
        cls.greenhouse_type = Greenhouse.objects.create(
            name="Tomato greenhouse",
            heated=True,
            lighted=False,
            high_wire=False,
            above_ground=True,
        )
        cycle = GreenhouseGrowthCycle.objects.create(
            greenhouse=cls.greenhouse_type, culture=cls.culture, cycle_number=1
        )
        timestepset = GrowthTimeStepSet.objects.create(
            timestep=cls.timestep, growth_cycle=cycle
        )
        GrowthShare.objects.create(
            component=MaterialComponent.objects.create(name="Dry matter"),
            timestepset=timestepset,
            average=0.5,
        )

    def _greenhouse(self, surface_ha):
        return NantesGreenhouses.objects.create(
            geom=Point(-1.5, 47.5, srid=4326),
            surface_ha=surface_ha,
            culture_1="Tomato",
            heated=True,
            lighted=False,
            high_wire=False,
            above_ground=True,
        )

    def _run(self):
        return InventoryAlgorithms.nantes_greenhouse_production(
            scenario_id=self.scenario.id,
            feedstock_id=self.feedstock.material_id,
            sample_series_id=self.feedstock.id,
            heated={"value": 2},
            lit={"value": 2},
            high_wire={"value": 2},
            above_ground={"value": 2},
        )

    def test_saved_point_yield_uses_the_greenhouse_provider(self):
        self._greenhouse(2)
        self._greenhouse(3)
        algorithm = InventoryAlgorithm.objects.create(
            name="Nantes point yield",
            source_module="inventories.algorithms",
            function_name="nantes_greenhouse_yield",
            geodataset=GeoDataset.objects.create(
                name="Nantes", region=self.region, model_name="NantesGreenhouses"
            ),
        )
        self.assertFalse(hasattr(InventoryAlgorithmsBase, algorithm.function_name))
        self.assertEqual(algorithm.module_path, InventoryAlgorithms.__module__)
        self.assertEqual(
            InventoryAlgorithm.from_task_reference(algorithm.task_reference), algorithm
        )
        result = algorithm.execute(
            catchment_id=self.catchment.pk,
            source_model=NantesGreenhouses,
            point_yield={"value": 25, "standard_deviation": 2},
            seasonal_distribution=self.timestep.distribution_id,
            **{"materialcomponent-list": ["Dry matter", "Water"]},
        )
        self.assertEqual(
            result["aggregated_values"],
            [
                {"name": "Count", "value": 2, "unit": ""},
                {"name": "Total production", "value": 50, "unit": "kg"},
            ],
        )
        self.assertEqual(
            result["aggregated_distributions"],
            [
                {
                    "name": component,
                    "type": "seasonal",
                    "distribution": self.timestep.distribution_id,
                }
                for component in ("Dry matter", "Water")
            ],
        )
        self.assertEqual(len(result["features"]), 2)
        self.assertEqual(result["features"][0]["point_yield_standard_deviation"], 2)

    def test_group_with_null_surface_counts_as_zero_area(self):
        """surface_ha is nullable; Sum over all-NULL rows returns None and must
        not crash the aggregation."""
        self._greenhouse(surface_ha=None)

        result = self._run()

        self.assertEqual(
            aggregated_value(result, "Number of considered greenhouses"), 1
        )
        self.assertEqual(aggregated_value(result, "Total growth area"), 0)
        self.assertEqual(aggregated_value(result, "Total production"), 0)

    @patch("inventories.evaluator.evaluate", wraps=evaluator.evaluate)
    def test_group_surface_and_production_are_aggregated(self, evaluate):
        self._greenhouse(surface_ha=2.0)
        self._greenhouse(surface_ha=3.0)

        result = self._run()

        evaluate.assert_called_once()
        self.assertEqual(
            evaluate.call_args.args[0].base_kind, evaluator.BaseKind.COLUMN_SUM
        )
        self.assertEqual(
            aggregated_value(result, "Number of considered greenhouses"), 2
        )
        self.assertEqual(aggregated_value(result, "Total growth area"), 5.0)
        self.assertEqual(aggregated_value(result, "Total production"), 2.5)
        self.assertEqual(
            sorted(f["production"] for f in result["features"]), [1.0, 1.5]
        )
        self.assertEqual(
            [value["unit"] for value in result["aggregated_values"]],
            ["", "ha", "Mg/a"],
        )

    def test_outside_features_are_shown_but_excluded_from_production(self):
        self._greenhouse(surface_ha=2.0)
        outside = self._greenhouse(surface_ha=5.0)
        outside.geom = Point(-0.5, 47.5, srid=4326)
        outside.save(update_fields=["geom"])
        unlocated = self._greenhouse(surface_ha=8.0)
        unlocated.geom = None
        unlocated.save(update_fields=["geom"])

        result = self._run()

        self.assertEqual(len(result["features"]), 2)
        self.assertEqual(
            {f["geom"].x: f.get("production") for f in result["features"]},
            {-1.5: 1.0, -0.5: None},
        )
        self.assertEqual(
            aggregated_value(result, "Number of considered greenhouses"), 1
        )
        self.assertEqual(aggregated_value(result, "Total growth area"), 2.0)
        self.assertEqual(aggregated_value(result, "Total production"), 1.0)

    def test_group_surface_is_spread_over_growth_shares(self):
        """Pins the seasonal production per component: surface x growth share."""
        self._greenhouse(surface_ha=2.0)
        self._greenhouse(surface_ha=3.0)

        (distribution,) = self._run()["aggregated_distributions"]

        self.assertEqual(distribution["name"], "Seasonal production per component")
        self.assertEqual(distribution["distribution"], self.timestep.distribution_id)
        (entry,) = distribution["sets"]
        self.assertEqual(entry["timestep"], self.timestep.id)
        (share,) = entry["shares"]
        self.assertEqual(share["average"], 2.5)

    def test_no_matching_greenhouses_returns_empty_result(self):
        result = self._run()

        self.assertEqual(
            aggregated_value(result, "Number of considered greenhouses"), 0
        )
        self.assertEqual(aggregated_value(result, "Total growth area"), 0)
        self.assertEqual(aggregated_value(result, "Total production"), 0)
        self.assertEqual(result["aggregated_distributions"][0]["sets"], [])

    def test_material_without_sample_series_returns_zero_result(self):
        """A feedstock material without a temporal profile yields a complete
        zero result — with geom_type — instead of failing layer creation."""
        self._greenhouse(surface_ha=2.0)
        bare_material = Material.objects.create(name="Series-less residue")

        result = InventoryAlgorithms.nantes_greenhouse_production(
            scenario_id=self.scenario.id,
            feedstock_id=bare_material.id,
            heated={"value": 2},
            lit={"value": 2},
            high_wire={"value": 2},
            above_ground={"value": 2},
        )

        self.assertEqual(result["geom_type"], "Point")
        self.assertEqual(result["features"], [])
        self.assertEqual(result["aggregated_distributions"], [])
        self.assertEqual(
            aggregated_value(result, "Number of considered greenhouses"), 0
        )
        self.assertEqual(aggregated_value(result, "Total production"), 0)
