from django.db.models import Q

from distributions.models import TemporalDistribution
from inventories import evaluator
from inventories.algorithms import (
    InventoryAlgorithmsBase,
    point_yield_result,
    resolve_feedstock_series,
)
from inventories.models import Scenario
from sources.greenhouses.models import Greenhouse, NantesGreenhouses


class InventoryAlgorithms(InventoryAlgorithmsBase):
    @staticmethod
    def nantes_greenhouse_yield(**kwargs):
        """Report point yields in kg with a seasonal distribution per component."""
        result = point_yield_result(
            kwargs["catchment_id"],
            kwargs["source_model"],
            kwargs["point_yield"],
            unit="kg",
        )
        result["aggregated_distributions"] = [
            {
                "name": component,
                "type": "seasonal",
                "distribution": kwargs.get("seasonal_distribution"),
            }
            for component in kwargs["materialcomponent-list"]
        ]
        return result

    @classmethod
    def nantes_greenhouse_production(cls, **kwargs):
        scenario = Scenario.objects.get(id=kwargs.get("scenario_id"))
        feedstock = resolve_feedstock_series(**kwargs)
        catchment_geom = scenario.catchment.geom if feedstock is not None else None
        greenhouse_types = Greenhouse.objects.none()
        lookups = ()
        if feedstock is not None:
            filter_kwargs = {}
            for parameter, field in (
                ("heated", "heated"),
                ("lit", "lighted"),
                ("high_wire", "high_wire"),
                ("above_ground", "above_ground"),
            ):
                value = kwargs[parameter]["value"]
                if value < 2:
                    filter_kwargs[field] = bool(value)
            greenhouse_types = Greenhouse.objects.filter(**filter_kwargs)
            temporal_distribution = TemporalDistribution.objects.get(
                name="Months of the year"
            )

        map_filter = Q(pk__in=[])
        production_groups = []
        entries = []
        if greenhouse_types:
            culture_name = feedstock.culture_set.first().name
            for greenhouse_type in greenhouse_types:
                signature = greenhouse_type.filter_kwargs
                map_filter |= Q(**signature)
                if culture_name not in signature.values():
                    continue
                production_groups.append((greenhouse_type.pk, signature))
                entries.extend(
                    evaluator.LookupEntrySpec(
                        key=(greenhouse_type.pk,),
                        value=share.average,
                        timestep=share.timestepset.timestep,
                        component=share.component,
                    )
                    for share in greenhouse_type.shares.filter(
                        timestepset__growth_cycle__culture__residue=feedstock
                    ).select_related("timestepset__timestep", "component")
                )

        if feedstock is not None:
            lookups = (
                evaluator.LookupFactor(
                    "growth_share",
                    ("greenhouse_type",),
                    tuple(entries),
                    unit="Mg / ha / year",
                    temporal_distribution=temporal_distribution,
                ),
            )

        production_ids = []

        def greenhouse_rows(geometry, _filters):
            for type_id, signature in production_groups:
                rows = NantesGreenhouses.objects.filter(
                    geom__intersects=geometry, **signature
                ).values_list("pk", "geom", "surface_ha")
                for pk, geom, area in rows:
                    production_ids.append(pk)
                    yield evaluator.FeatureRow(
                        geom,
                        attributes={"surface_ha": area, "greenhouse_type": type_id},
                    )

        spec = evaluator.StreamSpec(
            base_kind=evaluator.BaseKind.COLUMN_SUM,
            base_column="surface_ha",
            base_unit="ha",
            lookup_factors=lookups,
            factors=(evaluator.Term("zero_production", 0, unit="Mg / ha / year"),)
            if feedstock is None
            else (),
            row_source=greenhouse_rows,
        )
        result = evaluator.evaluate(spec, catchment_geom)
        count = len(result["features"])
        result["aggregated_values"][0]["name"] = "Total growth area"
        result["aggregated_values"].insert(
            0, {"name": "Number of considered greenhouses", "value": count, "unit": ""}
        )
        for distribution in result["aggregated_distributions"]:
            distribution["name"] = "Seasonal production per component"
        # The map also includes context outside the contributing catchment.
        # Match by source row, since several greenhouses can share a point.
        amounts = {}
        for pk, feature in zip(production_ids, result["features"], strict=True):
            amounts[pk] = amounts.get(pk, 0.0) + feature["production"]
        result["features"] = [
            {"geom": geom, "production": amounts[pk]}
            if pk in amounts
            else {"geom": geom}
            for pk, geom in NantesGreenhouses.objects.filter(
                map_filter, geom__isnull=False
            ).values_list("pk", "geom")
        ]
        result["geom_type"] = "Point"
        return result


__all__ = ["InventoryAlgorithms"]
