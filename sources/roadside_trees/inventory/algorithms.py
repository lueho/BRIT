from inventories import evaluator
from inventories.algorithms import (
    InventoryAlgorithmsBase,
    resolve_feedstock_series,
    yield_in_megagrams,
)
from inventories.models import Scenario, measurement_fraction
from maps.models import Catchment, GeoDataset
from materials.models import ComponentMeasurement
from sources.roadside_trees.models import HamburgRoadsideTrees


class InventoryAlgorithms(InventoryAlgorithmsBase):
    @classmethod
    def hamburg_roadside_tree_production(cls, **kwargs):
        catchment = Catchment.objects.get(id=kwargs.get("catchment_id"))
        point_yield = kwargs["point_yield"]
        yield_mg = yield_in_megagrams(
            point_yield["value"], kwargs.get("yield_unit", "kg")
        )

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
