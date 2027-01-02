from unittest.mock import patch

from django.contrib.gis.geos import GEOSGeometry, MultiPolygon, Polygon
from django.test import TestCase

from inventories import evaluator
from maps.models import Catchment, Region
from sources.urban_green_spaces.inventory.algorithms import InventoryAlgorithms
from sources.urban_green_spaces.models import HamburgGreenAreas

CATCHMENT_WKT = "MULTIPOLYGON(((9.9 53.4, 10.2 53.4, 10.2 53.7, 9.9 53.7, 9.9 53.4)))"


class HamburgParkProductionTestCase(TestCase):
    """Pins totals and units of the park area method."""

    @classmethod
    def setUpTestData(cls):
        cls.region = Region.objects.create(name="Hamburg")
        cls.region.geom = GEOSGeometry(CATCHMENT_WKT, srid=4326)
        cls.region.save(update_fields=["borders"])
        cls.catchment = Catchment.objects.create(name="Hamburg", region=cls.region)
        # The western half of this park lies outside the catchment.
        cls.park = HamburgGreenAreas.objects.create(
            anlagenname="Border park",
            geom=MultiPolygon(
                Polygon(
                    (
                        (9.89, 53.5),
                        (9.91, 53.5),
                        (9.91, 53.51),
                        (9.89, 53.51),
                        (9.89, 53.5),
                    ),
                    srid=4326,
                )
            ),
        )
        HamburgGreenAreas.objects.create(
            anlagenname="Remote park",
            geom=MultiPolygon(
                Polygon(
                    (
                        (11, 53.5),
                        (11.01, 53.5),
                        (11.01, 53.51),
                        (11, 53.51),
                        (11, 53.5),
                    ),
                    srid=4326,
                )
            ),
        )

    @patch("inventories.evaluator.evaluate", wraps=evaluator.evaluate)
    def test_area_is_clipped_to_catchment_and_multiplied_with_yield(self, evaluate):
        result = InventoryAlgorithms.hamburg_park_production(
            catchment_id=self.catchment.id,
            area_yield={"value": 0.5, "standard_deviation": 0.1},
        )

        evaluate.assert_called_once()
        self.assertEqual(evaluate.call_args.args[0].base_kind, evaluator.BaseKind.AREA)
        entries = {entry["name"]: entry for entry in result["aggregated_values"]}
        park_area = self.park.geom.transform(6933, clone=True).area
        area = entries["Total area"]["value"]
        self.assertEqual(entries["Total area"]["unit"], "m²")
        self.assertAlmostEqual(area / park_area, 0.5, places=2)
        self.assertEqual(entries["Total production"]["unit"], "kg")
        self.assertAlmostEqual(entries["Total production"]["value"], area * 0.5)
        (feature,) = result["features"]
        self.assertEqual(
            sorted(feature), ["area", "geom", "production", "yield_average"]
        )
        self.assertAlmostEqual(feature["production"], area * 0.5)
        self.assertAlmostEqual(feature["area"], area)
        self.assertAlmostEqual(feature["yield_average"], area * 0.5)
