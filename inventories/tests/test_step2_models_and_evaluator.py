"""Tests for Step 2: factor library, factor origins, lookup tables,
temporal profiles, composition splitting, and stream templates.
"""

from decimal import Decimal
from uuid import uuid4

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import TestCase

from bibliography.models import Source
from distributions.models import TemporalDistribution, Timestep
from inventories.algorithms import PRODUCTION_DEVIATION_NAME
from inventories.evaluator import BaseKind, FactorOrigin
from inventories.exceptions import BlockedRunningScenario
from inventories.models import (
    FactorLookupEntry,
    FactorLookupTable,
    InventoryFactor,
    InventoryStream,
    Scenario,
    ScenarioStatus,
    StreamFactor,
    StreamFilter,
    TemporalProfile,
    TemporalProfileShare,
)
from maps.models import Catchment, GeoDataset, Region
from materials.models import (
    ComponentMeasurement,
    Material,
    MaterialComponent,
    MaterialComponentGroup,
    MaterialProperty,
    MaterialPropertyValue,
    Sample,
    SampleSeries,
)
from sources.greenhouses.models import NantesGreenhouses
from utils.object_management.models import User
from utils.object_management.registry import OWNED_CHILDREN
from utils.properties.models import Unit

CATCHMENT = MultiPolygon(
    Polygon(((-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1)), srid=4326), srid=4326
)


def aggregated_value(result, name):
    return next(entry for entry in result["aggregated_values"] if entry["name"] == name)


def distribution_share_map(dist):
    """Map (timestep_id, component_id) -> average from Distribution.serialize()."""
    mapping = {}
    for entry in dist["sets"]:
        ts_id = entry["timestep"]
        for share in entry["shares"]:
            mapping[(ts_id, share["component"])] = share["average"]
    return mapping


class Step2TestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="step2_owner", password="pw")
        cls.region = Region.objects.create(name="Step2 Region", country="DE")
        cls.region.geom = CATCHMENT
        cls.region.save()
        cls.catchment = Catchment.objects.create(
            name="Step2 Catchment", region=cls.region
        )
        cls.material = Material.objects.create(name="Step2 Biomass", owner=cls.user)
        cls.scenario = Scenario.objects.create(
            name="Step2 Scenario",
            region=cls.region,
            catchment=cls.catchment,
            owner=cls.user,
        )
        cls.dataset = GeoDataset.objects.create(
            name="Step2 Greenhouses",
            region=cls.region,
            model_name="NantesGreenhouses",
        )
        # Three features inside the catchment, one outside.
        NantesGreenhouses.objects.create(
            geom=Point(0.2, 0.2, srid=4326),
            culture_1="Tomato",
            heated=True,
            surface_ha=2.0,
            nb_cycles=3,
        )
        NantesGreenhouses.objects.create(
            geom=Point(-0.2, 0.2, srid=4326),
            culture_1="Cucumber",
            heated=True,
            surface_ha=4.0,
            nb_cycles=2,
        )
        NantesGreenhouses.objects.create(
            geom=Point(0.1, -0.2, srid=4326),
            culture_1="Tomato",
            heated=False,
            surface_ha=5.0,
            nb_cycles=1,
        )
        NantesGreenhouses.objects.create(
            geom=Point(5.0, 5.0, srid=4326),
            culture_1="Tomato",
            heated=True,
            surface_ha=10.0,
            nb_cycles=5,
        )
        cls.source = Source.objects.create(
            title="Biomass Yield Reference 2025", owner=cls.user
        )
        cls.months_dist, _ = TemporalDistribution.objects.get_or_create(
            name="Months of the year"
        )
        cls.jan, _ = Timestep.objects.get_or_create(
            name="January", distribution=cls.months_dist
        )
        cls.feb, _ = Timestep.objects.get_or_create(
            name="February", distribution=cls.months_dist
        )
        cls.avg_dist, _ = TemporalDistribution.objects.get_or_create(name="Average")
        cls.avg_ts, _ = Timestep.objects.get_or_create(
            name="Average", distribution=cls.avg_dist
        )

    def set_status(self, status, run_id=None):
        st = self.scenario.scenariostatus
        st.status = status
        st.run_id = run_id
        st.save(update_fields=["status", "run_id"])

    def status(self):
        return ScenarioStatus.objects.get(scenario=self.scenario).status


class FactorLibraryAndOriginsTestCase(Step2TestBase):
    def test_library_factor_evaluates_and_invalidates_scenario_on_edit(self):
        lib = InventoryFactor.objects.create(
            owner=self.user,
            name="Standard tree yield",
            symbol="unit_yield",
            value=200.0,
            standard_deviation=20.0,
            unit="kg / year",
            material=self.material,
            region=self.region,
            source=self.source,
            source_note="Table 3",
        )
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.FEATURE_COUNT,
            geodataset=self.dataset,
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="unit_yield",
            origin=FactorOrigin.LIBRARY,
            library_factor=lib,
        )

        result = stream.evaluate()
        # 3 features in catchment * 200 kg/yr = 0.6 Mg/a
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 0.6
        )
        self.assertEqual(aggregated_value(result, "Total production")["unit"], "Mg/a")

        # Editing the library factor invalidates a FINISHED scenario.
        self.set_status(ScenarioStatus.Status.FINISHED)
        lib.value = 300.0
        lib.save()
        self.assertEqual(self.status(), ScenarioStatus.Status.CHANGED)

        # Editing the library factor while scenario is RUNNING is blocked.
        self.set_status(ScenarioStatus.Status.RUNNING, run_id=uuid4())
        lib.value = 400.0
        with self.assertRaises(BlockedRunningScenario):
            lib.save()

    def test_material_property_and_component_measurement_factors(self):
        pct_unit, _ = Unit.objects.get_or_create(
            name="Percent", defaults={"symbol": "%", "owner": self.user}
        )
        if not pct_unit.symbol:
            pct_unit.symbol = "%"
            pct_unit.save(update_fields=["symbol"])

        series = SampleSeries.objects.create(
            name="Grass series", material=self.material, owner=self.user
        )
        sample = Sample.objects.create(
            name="Grass avg",
            material=self.material,
            series=series,
            timestep=self.avg_ts,
            owner=self.user,
        )
        dm_prop = MaterialProperty.objects.create(
            name="Dry Matter Content", owner=self.user
        )
        dm_val = MaterialPropertyValue.objects.create(
            owner=self.user,
            sample=sample,
            property=dm_prop,
            unit=pct_unit,
            average=Decimal("25.0"),
            standard_deviation=Decimal("2.5"),
        )
        group = MaterialComponentGroup.objects.create(
            name="Nutritional", owner=self.user
        )
        protein = MaterialComponent.objects.create(
            name="Crude Protein", owner=self.user
        )
        cp_meas = ComponentMeasurement.objects.create(
            owner=self.user,
            sample=sample,
            group=group,
            component=protein,
            unit=pct_unit,
            average=Decimal("20.0"),
            standard_deviation=Decimal("1.0"),
        )

        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.DIRECT,
            base_value=100.0,
            base_unit="Mg / year",
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="dm",
            origin=FactorOrigin.MATERIAL_PROPERTY,
            material_property_value=dm_val,
            order=1,
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="cp",
            origin=FactorOrigin.COMPONENT_MEASUREMENT,
            component_measurement=cp_meas,
            order=2,
        )

        result = stream.evaluate()
        # 100 Mg/a * 0.25 * 0.20 = 5.0 Mg/a
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 5.0
        )

    def test_feature_column_factor_multiplies_per_feature(self):
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.COLUMN_SUM,
            geodataset=self.dataset,
            base_column="surface_ha",
            base_unit="hectare",
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="cycles",
            origin=FactorOrigin.FEATURE_COLUMN,
            feature_column="nb_cycles",
            order=1,
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="yield_per_cycle",
            origin=FactorOrigin.MANUAL,
            value=10.0,
            unit="Mg / hectare / year",
            order=2,
        )
        result = stream.evaluate()
        # Feature 1: 2 ha * 3 * 10 = 60
        # Feature 2: 4 ha * 2 * 10 = 80
        # Feature 3: 5 ha * 1 * 10 = 50
        # Total = 190 Mg/a
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 190.0
        )
        self.assertEqual(
            sorted(f["production"] for f in result["features"]), [50.0, 60.0, 80.0]
        )

    def test_feature_column_rejected_on_direct_stream(self):
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.DIRECT,
            base_value=10.0,
            base_unit="Mg / year",
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="cycles",
            origin=FactorOrigin.FEATURE_COLUMN,
            feature_column="nb_cycles",
        )
        with self.assertRaises(ImproperlyConfigured):
            stream.evaluate()

    def test_factor_origin_validation(self):
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.DIRECT,
            base_value=10.0,
            base_unit="Mg / year",
        )
        for origin in (
            FactorOrigin.MANUAL,
            FactorOrigin.LIBRARY,
            FactorOrigin.MATERIAL_PROPERTY,
            FactorOrigin.COMPONENT_MEASUREMENT,
            FactorOrigin.FEATURE_COLUMN,
            FactorOrigin.LOOKUP_TABLE,
        ):
            factor = StreamFactor(stream=stream, symbol="f", origin=origin)
            with self.assertRaises(ValidationError):
                factor.full_clean()


class LookupTableEvaluatorTestCase(Step2TestBase):
    def test_scalar_lookup_table_with_default(self):
        table = FactorLookupTable.objects.create(
            owner=self.user,
            name="Crop yield by culture",
            key_columns=["culture_1"],
            unit="Mg / hectare / year",
            default_value=1.0,
            material=self.material,
            source=self.source,
        )
        FactorLookupEntry.objects.create(
            table=table, key={"culture_1": "Tomato"}, value=10.0
        )

        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.COLUMN_SUM,
            geodataset=self.dataset,
            base_column="surface_ha",
            base_unit="hectare",
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="crop_yield",
            origin=FactorOrigin.LOOKUP_TABLE,
            lookup_table=table,
        )

        result = stream.evaluate()
        # Tomato heated: 2 * 10 = 20
        # Cucumber heated (default 1.0): 4 * 1 = 4
        # Tomato unheated: 5 * 10 = 50
        # Total = 74 Mg/a
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 74.0
        )

    def test_multi_column_temporal_and_component_lookup(self):
        leaf = MaterialComponent.objects.create(name="Leaf", owner=self.user)
        stem = MaterialComponent.objects.create(name="Stem", owner=self.user)
        table = FactorLookupTable.objects.create(
            owner=self.user,
            name="Greenhouse seasonal yield",
            key_columns=["culture_1", "heated"],
            unit="Mg / hectare / year",
            temporal_distribution=self.months_dist,
            material=self.material,
        )
        # Heated Tomato: Jan Leaf=2, Jan Stem=1, Feb Leaf=3
        FactorLookupEntry.objects.create(
            table=table,
            key={"culture_1": "Tomato", "heated": True},
            timestep=self.jan,
            component=leaf,
            value=2.0,
        )
        FactorLookupEntry.objects.create(
            table=table,
            key={"culture_1": "Tomato", "heated": True},
            timestep=self.jan,
            component=stem,
            value=1.0,
        )
        FactorLookupEntry.objects.create(
            table=table,
            key={"culture_1": "Tomato", "heated": True},
            timestep=self.feb,
            component=leaf,
            value=3.0,
        )
        # Unheated Tomato: Feb Leaf=0.5
        FactorLookupEntry.objects.create(
            table=table,
            key={"culture_1": "Tomato", "heated": False},
            timestep=self.feb,
            component=leaf,
            value=0.5,
        )

        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.COLUMN_SUM,
            geodataset=self.dataset,
            base_column="surface_ha",
            base_unit="hectare",
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="gh_yield",
            origin=FactorOrigin.LOOKUP_TABLE,
            lookup_table=table,
        )

        result = stream.evaluate()
        # Heated Tomato (2 ha): Jan Leaf=4, Jan Stem=2, Feb Leaf=6 => 12
        # Unheated Tomato (5 ha): Feb Leaf=2.5 => 2.5
        # Cucumber (4 ha): unmatched, no default => 0
        # Total = 14.5 Mg/a
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 14.5
        )
        self.assertEqual(len(result["aggregated_distributions"]), 1)
        dist = result["aggregated_distributions"][0]
        self.assertEqual(dist["name"], "Seasonal production per component")
        self.assertEqual(dist["distribution"], self.months_dist.id)
        shares = distribution_share_map(dist)
        self.assertAlmostEqual(shares[(self.jan.id, leaf.id)], 4.0)
        self.assertAlmostEqual(shares[(self.jan.id, stem.id)], 2.0)
        self.assertAlmostEqual(shares[(self.feb.id, leaf.id)], 8.5)

        # Editing the lookup table invalidates the scenario.
        self.set_status(ScenarioStatus.Status.FINISHED)
        table.default_value = 0.0
        table.save()
        self.assertEqual(self.status(), ScenarioStatus.Status.CHANGED)


class TemporalProfileAndCompositionTestCase(Step2TestBase):
    def test_temporal_profile_share_must_be_within_unit_interval(self):
        profile = TemporalProfile.objects.create(
            owner=self.user,
            name="Bounded",
            temporal_distribution=self.months_dist,
        )
        share = TemporalProfileShare(profile=profile, timestep=self.jan)
        for value in (-0.1, 1.1, float("nan"), float("inf")):
            with self.subTest(share=value):
                share.share = value
                with self.assertRaises(ValidationError) as ctx:
                    share.full_clean()
                self.assertIn("share", ctx.exception.message_dict)
        for value in (0.0, 0.5, 1.0):
            with self.subTest(share=value):
                share.share = value
                share.full_clean()
        for value in (None, "abc"):
            with self.subTest(share=value):
                share.share = value
                with self.assertRaises(ValidationError):
                    share.full_clean()

    def test_temporal_profile_distributes_annual_total(self):
        profile = TemporalProfile.objects.create(
            owner=self.user,
            name="Winter pruning",
            temporal_distribution=self.months_dist,
            material=self.material,
            source=self.source,
        )
        TemporalProfileShare.objects.create(
            profile=profile, timestep=self.jan, share=0.6
        )
        TemporalProfileShare.objects.create(
            profile=profile, timestep=self.feb, share=0.4
        )

        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.DIRECT,
            base_value=50.0,
            base_unit="Mg / year",
            temporal_profile=profile,
        )
        result = stream.evaluate()
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 50.0
        )
        self.assertEqual(len(result["aggregated_distributions"]), 1)
        dist = result["aggregated_distributions"][0]
        self.assertEqual(dist["name"], "Seasonal production")
        self.assertEqual(dist["distribution"], self.months_dist.id)
        shares = distribution_share_map(dist)
        self.assertAlmostEqual(shares[(self.jan.id, None)], 30.0)
        self.assertAlmostEqual(shares[(self.feb.id, None)], 20.0)

        # Editing the profile invalidates the scenario.
        self.set_status(ScenarioStatus.Status.FINISHED)
        profile.description = "Updated"
        profile.save()
        self.assertEqual(self.status(), ScenarioStatus.Status.CHANGED)

    def test_temporal_profile_with_sample_series_composition_average_fallback(self):
        profile = TemporalProfile.objects.create(
            owner=self.user,
            name="Tree pruning",
            temporal_distribution=self.months_dist,
            material=self.material,
        )
        TemporalProfileShare.objects.create(
            profile=profile, timestep=self.jan, share=0.25
        )
        TemporalProfileShare.objects.create(
            profile=profile, timestep=self.feb, share=0.75
        )

        series = SampleSeries.objects.create(
            name="Tree series", material=self.material, owner=self.user
        )
        avg_sample = Sample.objects.create(
            name="Tree avg",
            material=self.material,
            series=series,
            timestep=self.avg_ts,
            owner=self.user,
        )
        group = MaterialComponentGroup.objects.create(
            name="Macro Components", owner=self.user
        )
        wood = MaterialComponent.objects.create(name="Wood", owner=self.user)
        leaves = MaterialComponent.objects.create(name="Leaves", owner=self.user)
        ComponentMeasurement.objects.create(
            owner=self.user,
            sample=avg_sample,
            group=group,
            component=wood,
            average=Decimal("0.8"),
        )
        ComponentMeasurement.objects.create(
            owner=self.user,
            sample=avg_sample,
            group=group,
            component=leaves,
            average=Decimal("0.2"),
        )

        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            sample_series=series,
            composition_group=group,
            temporal_profile=profile,
            base_kind=BaseKind.DIRECT,
            base_value=100.0,
            base_unit="Mg / year",
        )
        result = stream.evaluate()
        self.assertEqual(len(result["aggregated_distributions"]), 1)
        dist = result["aggregated_distributions"][0]
        self.assertEqual(dist["name"], "Seasonal production per component")
        self.assertEqual(dist["distribution"], self.months_dist.id)
        shares = distribution_share_map(dist)
        self.assertAlmostEqual(shares[(self.jan.id, wood.id)], 20.0)
        self.assertAlmostEqual(shares[(self.jan.id, leaves.id)], 5.0)
        self.assertAlmostEqual(shares[(self.feb.id, wood.id)], 60.0)
        self.assertAlmostEqual(shares[(self.feb.id, leaves.id)], 15.0)

    def test_composition_without_temporal_profile_adds_component_totals(self):
        series = SampleSeries.objects.create(
            name="Grass composition", material=self.material, owner=self.user
        )
        avg_sample = Sample.objects.create(
            name="Grass avg",
            material=self.material,
            series=series,
            timestep=self.avg_ts,
            owner=self.user,
        )
        group = MaterialComponentGroup.objects.create(
            name="Protein Group", owner=self.user
        )
        cp = MaterialComponent.objects.create(name="Crude protein", owner=self.user)
        ComponentMeasurement.objects.create(
            owner=self.user,
            sample=avg_sample,
            group=group,
            component=cp,
            average=Decimal("0.2"),
        )

        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            sample_series=series,
            composition_group=group,
            base_kind=BaseKind.DIRECT,
            base_value=100.0,
            base_unit="Mg / year",
        )
        result = stream.evaluate()
        self.assertAlmostEqual(aggregated_value(result, "Crude protein")["value"], 20.0)
        self.assertEqual(aggregated_value(result, "Crude protein")["unit"], "Mg/a")


class StreamTemplateTestCase(Step2TestBase):
    def test_save_as_template_and_instantiate_round_trip(self):
        lib = InventoryFactor.objects.create(
            owner=self.user,
            name="Greenhouse yield",
            symbol="gh_yield",
            value=10.0,
            unit="Mg / hectare / year",
        )
        profile = TemporalProfile.objects.create(
            owner=self.user,
            name="Spring profile",
            temporal_distribution=self.months_dist,
        )
        TemporalProfileShare.objects.create(
            profile=profile, timestep=self.jan, share=1.0
        )

        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            name="Tomatoes",
            base_kind=BaseKind.COLUMN_SUM,
            geodataset=self.dataset,
            base_column="surface_ha",
            base_unit="hectare",
            temporal_profile=profile,
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="gh_yield",
            origin=FactorOrigin.LIBRARY,
            library_factor=lib,
            order=1,
        )
        StreamFilter.objects.create(
            stream=stream, column="culture_1", operator="eq", value="Tomato"
        )

        template = stream.save_as_template(
            owner=self.user, name="Tomato greenhouse method"
        )
        self.assertEqual(template.base_kind, BaseKind.COLUMN_SUM)
        self.assertEqual(template.factors.count(), 1)
        self.assertEqual(template.filters.count(), 1)
        self.assertEqual(template.temporal_profile, profile)

        other_scenario = Scenario.objects.create(
            name="Other Scenario",
            region=self.region,
            catchment=self.catchment,
            owner=self.user,
        )
        cloned = template.instantiate(other_scenario)
        self.assertEqual(cloned.template, template)
        self.assertEqual(cloned.scenario, other_scenario)
        self.assertEqual(cloned.factors.count(), 1)
        self.assertEqual(cloned.filters.count(), 1)
        self.assertEqual(
            aggregated_value(cloned.evaluate(), "Total production")["value"],
            aggregated_value(stream.evaluate(), "Total production")["value"],
        )

    def test_owned_children_registered(self):
        for label in (
            "inventories.factorlookupentry",
            "inventories.temporalprofileshare",
            "inventories.streamtemplatefactor",
            "inventories.streamtemplatefilter",
        ):
            self.assertIn(label, OWNED_CHILDREN)

    def test_numeric_string_lookup_key_matches_numeric_feature_column(self):
        table = FactorLookupTable.objects.create(
            owner=self.user,
            name="By surface area",
            key_columns=["surface_ha"],
            unit="Mg / (hectare * year)",
        )
        # Form-entered JSON keys arrive as strings (e.g. "2" for numeric 2.0).
        FactorLookupEntry.objects.create(
            table=table, key={"surface_ha": "2"}, value=10.0
        )
        FactorLookupEntry.objects.create(
            table=table, key={"surface_ha": "4"}, value=20.0
        )
        FactorLookupEntry.objects.create(
            table=table, key={"surface_ha": "5"}, value=30.0
        )

        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.COLUMN_SUM,
            geodataset=self.dataset,
            base_column="surface_ha",
            base_unit="hectare",
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="area_yield",
            origin=FactorOrigin.LOOKUP_TABLE,
            lookup_table=table,
            order=1,
        )
        result = stream.evaluate()
        # 2.0 * 10.0 + 4.0 * 20.0 + 5.0 * 30.0 = 250.0
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 250.0
        )

    def test_distinct_text_lookup_keys_do_not_collide(self):
        from inventories.evaluator import (
            LookupEntrySpec,
            LookupFactor,
            _index_lookup_entries,
            _match_lookup_entries,
        )

        lf = LookupFactor(
            symbol="code_factor",
            key_columns=("code",),
            entries=(
                LookupEntrySpec(key=("001",), value=10.0),
                LookupEntrySpec(key=("1",), value=25.0),
            ),
            unit="kg / year",
        )
        idx = _index_lookup_entries(lf)
        self.assertEqual(
            [e.value for e in _match_lookup_entries(idx, {"code": "001"}, ("code",))],
            [10.0],
        )
        self.assertEqual(
            [e.value for e in _match_lookup_entries(idx, {"code": "1"}, ("code",))],
            [25.0],
        )

        # Mixed text-code + Decimal key must match exact text and numeric Decimal.
        mixed_lf = LookupFactor(
            symbol="mixed_factor",
            key_columns=("code", "size"),
            entries=(
                LookupEntrySpec(key=("001", "2"), value=15.0),
                LookupEntrySpec(key=("1", "2"), value=30.0),
            ),
            unit="kg / year",
        )
        mixed_idx = _index_lookup_entries(mixed_lf)
        self.assertEqual(
            [
                e.value
                for e in _match_lookup_entries(
                    mixed_idx,
                    {"code": "001", "size": Decimal("2.00")},
                    ("code", "size"),
                )
            ],
            [15.0],
        )

    def test_seasonal_lookup_uses_default_value_when_feature_misses(self):
        table = FactorLookupTable.objects.create(
            owner=self.user,
            name="Seasonal with default",
            key_columns=["culture_1"],
            unit="Mg / (hectare * year)",
            temporal_distribution=self.months_dist,
            default_value=5.0,
            default_standard_deviation=1.0,
        )
        FactorLookupEntry.objects.create(
            table=table,
            key={"culture_1": "Tomato"},
            timestep=self.jan,
            value=10.0,
        )
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.COLUMN_SUM,
            geodataset=self.dataset,
            base_column="surface_ha",
            base_unit="hectare",
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="seasonal_yield",
            origin=FactorOrigin.LOOKUP_TABLE,
            lookup_table=table,
            order=1,
        )
        result = stream.evaluate()
        # Two Tomato greenhouses (2+5=7 ha * 10) + Cucumber fallback (4 ha * 5) = 90.0
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 90.0
        )
        self.assertAlmostEqual(
            aggregated_value(result, PRODUCTION_DEVIATION_NAME)["value"], 4.0
        )

    def test_shared_factor_uncertainty_is_correlated_across_features(self):
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.FEATURE_COUNT,
            geodataset=self.dataset,
        )
        # Per-feature column factor forces _evaluate_per_feature().
        StreamFactor.objects.create(
            stream=stream,
            symbol="area",
            origin=FactorOrigin.FEATURE_COLUMN,
            feature_column="surface_ha",
            unit="hectare",
            order=1,
        )
        # Shared scalar factor with std=2.0 on total base 11.0 ha -> correlated std = 22.0 Mg/a.
        StreamFactor.objects.create(
            stream=stream,
            symbol="yield_rate",
            origin=FactorOrigin.MANUAL,
            value=10.0,
            standard_deviation=2.0,
            unit="Mg / (hectare * year)",
            order=2,
        )
        result = stream.evaluate()
        self.assertAlmostEqual(
            aggregated_value(result, "Total production")["value"], 110.0
        )
        self.assertAlmostEqual(
            aggregated_value(result, PRODUCTION_DEVIATION_NAME)["value"], 22.0
        )

    def test_component_measurement_edit_invalidates_finished_scenario(self):
        series = SampleSeries.objects.create(
            name="Invalidation Series", material=self.material, owner=self.user
        )
        sample = Sample.objects.create(
            name="Invalidation Sample",
            material=self.material,
            series=series,
            owner=self.user,
        )
        comp_group = MaterialComponentGroup.objects.create(
            name="Invalidation Group", owner=self.user
        )
        comp = MaterialComponent.objects.create(
            name="Invalidation Comp", owner=self.user
        )
        unit = Unit.objects.create(name="percent_inv", symbol="%")
        meas = ComponentMeasurement.objects.create(
            sample=sample,
            group=comp_group,
            component=comp,
            average=50.0,
            unit=unit,
            owner=self.user,
        )
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.DIRECT,
            base_value=100.0,
            base_unit="Mg / year",
            sample_series=series,
            composition_group=comp_group,
        )
        self.set_status(ScenarioStatus.Status.FINISHED)
        meas.average = 45.0
        meas.save()
        self.scenario.scenariostatus.refresh_from_db()
        self.assertEqual(
            self.scenario.scenariostatus.status, ScenarioStatus.Status.CHANGED
        )
        stream.delete()

    def test_temporal_distribution_change_blocked_when_children_exist(self):
        from inventories.forms import FactorLookupTableForm, TemporalProfileForm

        other_dist = TemporalDistribution.objects.create(name="Quarters")
        profile = TemporalProfile.objects.create(
            owner=self.user,
            name="Monthly profile",
            temporal_distribution=self.months_dist,
        )
        TemporalProfileShare.objects.create(
            profile=profile, timestep=self.jan, share=1.0
        )
        form = TemporalProfileForm(
            data={
                "name": profile.name,
                "temporal_distribution": other_dist.pk,
            },
            instance=profile,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("temporal_distribution", form.errors)

        table = FactorLookupTable.objects.create(
            owner=self.user,
            name="Monthly table",
            key_columns=["culture_1"],
            unit="Mg / (hectare * year)",
            temporal_distribution=self.months_dist,
        )
        FactorLookupEntry.objects.create(
            table=table, key={"culture_1": "Tomato"}, timestep=self.jan, value=1.0
        )
        table_form = FactorLookupTableForm(
            data={
                "name": table.name,
                "key_columns": "culture_1",
                "unit": table.unit,
                "temporal_distribution": other_dist.pk,
            },
            instance=table,
        )
        self.assertFalse(table_form.is_valid())
        self.assertIn("temporal_distribution", table_form.errors)
