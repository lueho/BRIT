from inventories import evaluator
from inventories.algorithms import InventoryAlgorithmsBase, resolve_feedstock_series
from inventories.models import Scenario, measurement_fraction
from maps.models import Catchment, GeoDataset
from materials.models import ComponentMeasurement
from sources.roadside_trees.models import HamburgRoadsideTrees
from sources.urban_green_spaces.models import HamburgGreenAreas
from utils.properties.units import get_unit_registry


class InventoryAlgorithms(InventoryAlgorithmsBase):
    @classmethod
    def hamburg_park_production(cls, **kwargs):
        catchment = Catchment.objects.get(id=kwargs.get("catchment_id"))
        area_yield = kwargs["area_yield"]["value"]

        def park_rows(geometry, _filters):
            for park in cls.clip_polygons(HamburgGreenAreas.objects.all(), geometry):
                yield evaluator.FeatureRow(park["geom"], area_m2=park["area"])

        spec = evaluator.StreamSpec(
            base_kind=evaluator.BaseKind.AREA,
            factors=(evaluator.Term("area_yield", area_yield, unit="kg / m**2"),),
            row_source=park_rows,
        )
        result = evaluator.evaluate(spec, catchment.geom)
        area, production = result["aggregated_values"]
        kg_per_result_unit = 1000 if production["unit"] == "Mg" else 1
        area.update(value=area["value"] * 10000, unit="m²")
        production.update(value=production["value"] * kg_per_result_unit, unit="kg")
        for feature in result["features"]:
            feature["area"] = feature.pop("area_ha") * 10000
            feature["yield_average"] = feature.pop("production") * kg_per_result_unit
        result.pop("geom_type")
        return result

    @classmethod
    def hamburg_roadside_tree_production(cls, **kwargs):
        catchment = Catchment.objects.get(id=kwargs.get("catchment_id"))
        point_yield = kwargs["point_yield"]
        registry = get_unit_registry()
        yield_mg = point_yield["value"] / 1000
        if registry is not None:
            try:
                yield_mg = (
                    registry.Quantity(
                        point_yield["value"], kwargs.get("yield_unit", "kg")
                    )
                    .to("megagram")
                    .magnitude
                )
            except (ValueError, TypeError, AttributeError, LookupError):
                pass

        scenario = Scenario.objects.get(id=kwargs.get("scenario_id"))
        profile, composition = _tree_profile(
            scenario, resolve_feedstock_series(**kwargs)
        )
        spec = evaluator.StreamSpec(
            base_kind=evaluator.BaseKind.FEATURE_COUNT,
            geodataset=GeoDataset(model_name=HamburgRoadsideTrees.__name__),
            factors=(evaluator.Term("point_yield", yield_mg, unit="Mg / year"),),
            temporal_profile=profile,
            composition=composition,
        )
        result = evaluator.evaluate(spec, catchment.geom)
        for feature in result["features"]:
            feature.pop("production")
            feature["point_yield_average"] = point_yield["value"]
            feature["point_yield_standard_deviation"] = point_yield[
                "standard_deviation"
            ]
        result.pop("geom_type")
        return result


def _tree_profile(scenario, feedstock):
    if feedstock is None:
        return None, None
    inv_shares = list(
        feedstock.inventoryamountshare_set.filter(scenario=scenario)
        .select_related("timestep__distribution")
        .order_by("pk")
    )
    if not inv_shares:
        return None, None

    distribution = inv_shares[0].timestep.distribution
    profile = evaluator.TemporalProfileSpec(
        distribution,
        tuple(
            evaluator.TemporalShareSpec(share.timestep, share.average)
            for share in inv_shares
        ),
    )
    measurements = ComponentMeasurement.objects.filter(
        sample__series=feedstock,
        group__name="Macro Components",
        sample__timestep__isnull=False,
    ).select_related("sample__timestep__distribution", "component", "unit")
    composition = evaluator.CompositionSpec(
        tuple(
            evaluator.CompositionMeasurementSpec(
                component=m.component,
                fraction=measurement_fraction(m),
                timestep=m.sample.timestep,
                distribution_id=m.sample.timestep.distribution_id,
                distribution_name=m.sample.timestep.distribution.name,
            )
            for m in measurements
            if m.sample.timestep.distribution_id == distribution.id
            or m.sample.timestep.distribution.name == "Average"
        )
    )
    return profile, composition


__all__ = ["InventoryAlgorithms"]
