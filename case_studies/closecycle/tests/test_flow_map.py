from django.contrib.auth import get_user_model
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.test import TestCase
from django.urls import reverse

from inventories.models import InventoryAlgorithm, Scenario, ScenarioStatus
from layer_manager.models import Layer
from maps.models import GeoDataset, Region
from materials.models import Material
from sources.sotasen.inventory.algorithms import (
    GRASS_TO_PROTEIN_FUNCTION,
    SOURCE_MODULE_PATH,
)

from ..models import Showcase


class ShowcaseFlowMapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        region = Region.objects.create(name="Töreboda", country="SE")
        cls.showcase = Showcase.objects.create(
            name="SC14 – Green biorefinery",
            geom=Point(14.126, 58.7074, srid=4326),
            region=region,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="Sötåsen grass-to-protein demo",
            region=region,
            showcase=cls.showcase,
            publication_status="published",
        )
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="Grass-to-protein",
            source_module=SOURCE_MODULE_PATH,
            function_name=GRASS_TO_PROTEIN_FUNCTION,
            geodataset=GeoDataset.objects.create(name="Land use", region=region),
        )
        cls.field = Polygon.from_bbox((14.11, 58.67, 14.12, 58.68))
        cls.layer, _ = Layer.objects.create_or_replace(
            scenario=cls.scenario,
            algorithm=cls.algorithm,
            feedstock=Material.objects.create(name="Clover grass"),
            name="Grassland",
            results={
                "features": [
                    {
                        "geom": MultiPolygon(cls.field, srid=4326),
                        "dry_matter_mg_a": 47.0484,
                        "recovered_protein_mg_a": 1.1291616,
                    }
                ]
            },
        )
        cls.scenario.set_status(ScenarioStatus.Status.FINISHED)

    def setUp(self):
        self.detail_url = reverse("showcase-detail", args=[self.showcase.pk])
        self.url = reverse("showcase-flow-map", args=[self.showcase.pk, self.layer.pk])

    def test_scenario_card_opens_parcel_to_installation_flows(self):
        self.assertContains(self.client.get(self.detail_url), self.url)
        response = self.client.get(self.url)
        self.assertContains(response, self.scenario.name)
        network = response.context["network"]
        self.assertEqual(network["schemaVersion"], "1.0")
        self.assertEqual(network["unit"], "Mg DM/a")
        nodes = {node["id"]: node for node in network["nodes"]}
        (link,) = network["links"]
        source = nodes[link["source"]]["geometry"]
        self.assertEqual(source["type"], "Polygon")
        self.assertEqual(source["coordinates"], self.field.coords)
        self.assertEqual(
            nodes[link["target"]]["geometry"],
            {"type": "Point", "coordinates": self.showcase.geom.coords},
        )
        self.assertEqual(link["value"], 47.0484)
        self.assertContains(response, "47.0484")
        self.assertContains(response, self.detail_url)

    def assert_flow_unavailable(self):
        self.assertNotContains(self.client.get(self.detail_url), self.url)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_private_scenario_is_available_only_to_authorized_users(self):
        owner = get_user_model().objects.create_user(username="flow-owner")
        self.scenario.owner = owner
        self.scenario.publication_status = "private"
        self.scenario.save()
        self.assert_flow_unavailable()
        self.client.force_login(owner)
        self.assertContains(self.client.get(self.detail_url), self.url)
        response = self.client.get(self.url)
        self.assertContains(response, self.scenario.name)
        self.assertIn("no-store", response["Cache-Control"])

    def test_private_showcase_protects_even_a_public_scenario(self):
        self.showcase.publication_status = "private"
        self.showcase.save()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(self.scenario.name, response.content.decode())

    def test_other_showcase_cannot_substitute_its_point(self):
        other = Showcase.objects.create(
            name="Unrelated showcase",
            geom=Point(10, 53),
            publication_status="published",
        )
        self.url = reverse("showcase-flow-map", args=[other.pk, self.layer.pk])
        self.detail_url = reverse("showcase-detail", args=[other.pk])
        self.assert_flow_unavailable()

    def test_no_region_centroid_in_place_of_missing_installation(self):
        self.showcase.geom = None
        self.showcase.save()
        self.assert_flow_unavailable()

    def test_unfinished_scenario_hides_previous_result(self):
        self.scenario.set_status(ScenarioStatus.Status.CHANGED)
        self.assert_flow_unavailable()

    def test_staged_layer_is_excluded(self):
        self.layer.staged = True
        self.layer.save()
        self.assert_flow_unavailable()

    def test_unrelated_algorithm_is_excluded(self):
        self.algorithm.function_name = "another_inventory"
        self.algorithm.save()
        self.assert_flow_unavailable()

    def test_empty_layer_has_no_map(self):
        self.layer.layer_fields.clear()
        self.assert_flow_unavailable()

    def test_no_positive_yields_shows_empty_state(self):
        self.layer.get_feature_collection().objects.update(dry_matter_mg_a=0)
        response = self.client.get(self.url)
        self.assertContains(response, "No grassland parcels")
        self.assertIsNone(response.context["network"])
        self.assertNotContains(response, "geo-sankey.js")

    def test_separate_polygon_layer_retains_interior_rings_and_own_yield(self):
        hole = Polygon.from_bbox((14.112, 58.672, 14.114, 58.674))
        field = Polygon(self.field[0], hole[0], srid=4326)
        layer, _ = Layer.objects.create_or_replace(
            scenario=self.scenario,
            algorithm=self.algorithm,
            feedstock=Material.objects.create(name="Grass"),
            name="Second grassland layer",
            results={"features": [{"geom": field, "dry_matter_mg_a": 15.5}]},
        )
        second_url = reverse("showcase-flow-map", args=[self.showcase.pk, layer.pk])
        detail = self.client.get(self.detail_url)
        self.assertContains(detail, self.url)
        self.assertContains(detail, second_url)
        response = self.client.get(second_url)
        network = response.context["network"]
        (link,) = network["links"]
        nodes = {node["id"]: node for node in network["nodes"]}
        self.assertEqual(nodes[link["source"]]["geometry"]["coordinates"], field.coords)
        self.assertEqual(response.context["total"], 15.5)

    def test_multipart_parcel_keeps_geometry_and_allocates_yield_once(self):
        second = Polygon.from_bbox((14.13, 58.67, 14.15, 58.68))
        self.layer.get_feature_collection().objects.update(
            geom=MultiPolygon(self.field, second, srid=4326),
            dry_matter_mg_a=90,
        )
        response = self.client.get(self.url)
        network = response.context["network"]
        first_link, second_link = network["links"]
        self.assertNotEqual(first_link["source"], second_link["source"])
        self.assertAlmostEqual(first_link["value"], 30)
        self.assertAlmostEqual(second_link["value"], 60)
        self.assertAlmostEqual(response.context["total"], 90)
        areas = [
            node["geometry"]["coordinates"]
            for node in network["nodes"]
            if node["geometry"]["type"] == "Polygon"
        ]
        self.assertEqual(areas, [self.field.coords, second.coords])
