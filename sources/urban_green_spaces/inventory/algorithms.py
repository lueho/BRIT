from inventories import evaluator
from inventories.algorithms import InventoryAlgorithmsBase
from maps.models import Catchment
from sources.urban_green_spaces.models import HamburgGreenAreas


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
