from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.test import TestCase
from django.urls import reverse

from distributions.models import TemporalDistribution, Timestep
from inventories.evaluator import BaseKind, FactorOrigin
from inventories.models import (
    FactorLookupEntry,
    FactorLookupTable,
    InventoryFactor,
    InventoryStream,
    Scenario,
    StreamFactor,
    StreamTemplate,
    TemporalProfile,
    TemporalProfileShare,
)
from maps.models import Catchment, GeoDataset, GeoPolygon, Region
from materials.models import Material, MaterialComponent, MaterialComponentGroup
from sources.roadside_trees.models import HamburgRoadsideTrees

User = get_user_model()

SQUARE = MultiPolygon(
    Polygon(((-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1)), srid=4326), srid=4326
)


class Step2ViewsAndAPITestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="step2-view-owner", password="secret"
        )
        cls.user.user_permissions.add(
            *Permission.objects.filter(
                codename__in=[
                    "change_scenario",
                    "add_inventoryfactor",
                    "change_inventoryfactor",
                    "add_factorlookuptable",
                    "change_factorlookuptable",
                    "add_temporalprofile",
                    "change_temporalprofile",
                    "add_streamtemplate",
                    "change_streamtemplate",
                ]
            )
        )
        cls.other_user = User.objects.create_user(
            username="step2-view-other", password="secret"
        )
        cls.borders = GeoPolygon.objects.create(geom=SQUARE)
        cls.region = Region.objects.create(
            name="Step2 View Region", borders=cls.borders, owner=cls.user
        )
        cls.catchment = Catchment.objects.create(
            name="Step2 View Catchment", region=cls.region, owner=cls.user
        )
        cls.material = Material.objects.create(
            name="Step2 View Material", owner=cls.user, publication_status="published"
        )
        cls.geodataset = GeoDataset.objects.create(
            name="Step2 View Trees",
            model_name="HamburgRoadsideTrees",
            region=cls.region,
            owner=cls.user,
            publication_status="published",
        )
        HamburgRoadsideTrees.objects.create(
            geom=Point(0, 0, srid=4326),
        )
        cls.scenario = Scenario.objects.create(
            name="Step2 View Scenario",
            region=cls.region,
            catchment=cls.catchment,
            owner=cls.user,
        )
        cls.months_dist = TemporalDistribution.objects.create(
            name="Months of the year", owner=cls.user, publication_status="published"
        )
        cls.jan = Timestep.objects.create(
            name="January",
            distribution=cls.months_dist,
            owner=cls.user,
            publication_status="published",
        )
        cls.comp_group = MaterialComponentGroup.objects.create(
            name="View Comp Group", owner=cls.user, publication_status="published"
        )
        cls.leaf = MaterialComponent.objects.create(
            name="View Leaf", owner=cls.user, publication_status="published"
        )

    def test_explorer_lists_step2_counts(self):
        InventoryFactor.objects.create(
            owner=self.user,
            name="Published Factor",
            symbol="pub_factor",
            value=1.0,
            unit="kg / year",
            publication_status="published",
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse("inventories-explorer"))
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(response.context["factor_count"], 1)
        self.assertIn("lookup_table_count", response.context)
        self.assertIn("temporal_profile_count", response.context)
        self.assertIn("template_count", response.context)

    def test_inventory_factor_crud_and_visibility(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("inventoryfactor-create"),
            {
                "name": "Pruning yield",
                "symbol": "pruning_yield",
                "value": "45.5",
                "standard_deviation": "3.0",
                "unit": "kg / year",
                "material": self.material.pk,
                "description": "Oak pruning yield",
            },
        )
        self.assertEqual(response.status_code, 302)
        factor = InventoryFactor.objects.get(symbol="pruning_yield")
        self.assertEqual(factor.owner, self.user)

        # Owner can view detail & update
        self.assertEqual(
            self.client.get(factor.get_absolute_url()).status_code,
            200,
        )
        # Other user cannot view private factor
        self.client.force_login(self.other_user)
        self.assertEqual(
            self.client.get(factor.get_absolute_url()).status_code,
            403,
        )
        # Once published, other user can view it
        factor.publication_status = "published"
        factor.save()
        self.assertEqual(
            self.client.get(factor.get_absolute_url()).status_code,
            200,
        )
        # List views render
        self.assertEqual(
            self.client.get(
                reverse("inventoryfactor-list"), {"scope": "published"}
            ).status_code,
            200,
        )

    def test_lookup_table_crud_and_entries(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("factorlookuptable-create"),
            {
                "name": "Yield by genus",
                "key_columns": "genus",
                "unit": "kg / year",
                "default_value": "10.0",
                "material": self.material.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        table = FactorLookupTable.objects.get(name="Yield by genus")
        self.assertEqual(table.key_columns, ["genus"])

        # Add an entry
        add_resp = self.client.post(
            reverse("factorlookuptable-add-entry", kwargs={"pk": table.pk}),
            {"key_values": "Quercus", "value": "50.0", "standard_deviation": "2.0"},
        )
        self.assertEqual(add_resp.status_code, 302)
        entry = FactorLookupEntry.objects.get(table=table)
        self.assertEqual(entry.key, {"genus": "Quercus"})
        self.assertAlmostEqual(entry.value, 50.0)

        # Other user cannot add or remove entries
        self.client.force_login(self.other_user)
        self.assertEqual(
            self.client.post(
                reverse("factorlookuptable-add-entry", kwargs={"pk": table.pk}),
                {"key_values": "Fagus", "value": "30.0"},
            ).status_code,
            403,
        )

        # Owner can remove entry
        self.client.force_login(self.user)
        rem_resp = self.client.post(
            reverse(
                "factorlookuptable-remove-entry",
                kwargs={"pk": table.pk, "entry_pk": entry.pk},
            )
        )
        self.assertEqual(rem_resp.status_code, 302)
        self.assertFalse(FactorLookupEntry.objects.filter(pk=entry.pk).exists())

    def test_temporal_profile_crud_and_shares(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("temporalprofile-create"),
            {
                "name": "Winter pruning profile",
                "temporal_distribution": self.months_dist.pk,
                "material": self.material.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        profile = TemporalProfile.objects.get(name="Winter pruning profile")

        add_resp = self.client.post(
            reverse("temporalprofile-add-share", kwargs={"pk": profile.pk}),
            {"timestep": self.jan.pk, "share": "0.6"},
        )
        self.assertEqual(add_resp.status_code, 302)
        share = TemporalProfileShare.objects.get(profile=profile)
        self.assertAlmostEqual(share.share, 0.6)

        rem_resp = self.client.post(
            reverse(
                "temporalprofile-remove-share",
                kwargs={"pk": profile.pk, "share_pk": share.pk},
            )
        )
        self.assertEqual(rem_resp.status_code, 302)
        self.assertFalse(TemporalProfileShare.objects.filter(pk=share.pk).exists())

    def test_temporal_profile_add_share_enforces_unit_interval(self):
        self.client.force_login(self.user)
        profile = TemporalProfile.objects.create(
            owner=self.user,
            name="Bounded profile",
            temporal_distribution=self.months_dist,
        )
        url = reverse("temporalprofile-add-share", kwargs={"pk": profile.pk})

        for raw in ("-0.1", "1.1", "nan", "inf"):
            with self.subTest(share=raw):
                response = self.client.post(
                    url, {"timestep": self.jan.pk, "share": raw}
                )
                self.assertContains(
                    response, "Share must be between 0 and 1.", status_code=400
                )
                self.assertFalse(profile.shares.exists())

        for raw in ("0", "1"):
            with self.subTest(share=raw):
                response = self.client.post(
                    url, {"timestep": self.jan.pk, "share": raw}
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(profile.shares.get().share, float(raw))

        response = self.client.post(url, {"timestep": self.jan.pk, "share": "2"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(profile.shares.get().share, 1.0)

    def test_save_stream_as_template_and_instantiate(self):
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            mass_basis="dry",
            base_kind=BaseKind.FEATURE_COUNT,
            geodataset=self.geodataset,
        )
        StreamFactor.objects.create(
            stream=stream,
            symbol="yield_per_tree",
            value=40.0,
            unit="kg / year",
        )
        self.client.force_login(self.user)
        save_resp = self.client.post(
            reverse(
                "scenario-save-stream-template",
                kwargs={"scenario_pk": self.scenario.pk, "stream_pk": stream.pk},
            ),
            {"name": "Saved Tree Method", "description": "Reusable method"},
        )
        self.assertEqual(save_resp.status_code, 302)
        template = StreamTemplate.objects.get(name="Saved Tree Method")
        self.assertEqual(template.mass_basis, "dry")
        self.assertEqual(template.factors.count(), 1)

        other_scenario = Scenario.objects.create(
            name="Target Scenario",
            region=self.region,
            catchment=self.catchment,
            owner=self.user,
        )
        inst_resp = self.client.post(
            reverse(
                "scenario-instantiate-template",
                kwargs={"scenario_pk": other_scenario.pk},
            ),
            {"template": template.pk},
        )
        self.assertEqual(inst_resp.status_code, 302)
        self.assertEqual(other_scenario.streams.count(), 1)
        cloned = other_scenario.streams.first()
        self.assertEqual(cloned.mass_basis, "dry")
        self.assertEqual(cloned.template, template)
        self.assertEqual(cloned.factors.count(), 1)

    def test_add_stream_with_library_factor_and_temporal_profile(self):
        lib = InventoryFactor.objects.create(
            owner=self.user,
            name="Tree biomass",
            symbol="tree_biomass",
            value=25.0,
            unit="kg / year",
            material=self.material,
        )
        profile = TemporalProfile.objects.create(
            owner=self.user,
            name="Annual split",
            temporal_distribution=self.months_dist,
            material=self.material,
        )
        TemporalProfileShare.objects.create(
            profile=profile, timestep=self.jan, share=1.0
        )

        self.client.force_login(self.user)
        response = self.client.post(
            reverse("scenario-add-configuration", kwargs={"pk": self.scenario.pk}),
            {
                "algorithm_choice": f"stream:{BaseKind.FEATURE_COUNT}",
                "geodataset": self.geodataset.pk,
                "feedstock": self.material.pk,
                "temporal_profile": profile.pk,
                "mass_basis": "fresh",
                "composition_group": self.comp_group.pk,
                "kwarg_origin": [FactorOrigin.LIBRARY],
                "kwarg_name": ["tree_biomass"],
                "kwarg_library_factor": [str(lib.pk)],
                "kwarg_lookup_table": [""],
                "kwarg_feature_column": [""],
                "kwarg_value": [""],
                "kwarg_standard_deviation": [""],
                "kwarg_unit": [""],
            },
        )
        self.assertEqual(response.status_code, 302)
        stream = self.scenario.streams.get()
        self.assertEqual(stream.mass_basis, "fresh")
        self.assertEqual(stream.temporal_profile, profile)
        self.assertEqual(stream.composition_group, self.comp_group)
        factor = stream.factors.get()
        self.assertEqual(factor.origin, FactorOrigin.LIBRARY)
        self.assertEqual(factor.library_factor, lib)

    def test_unknown_mass_basis_rejected_before_creating_a_stream(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("scenario-add-configuration", kwargs={"pk": self.scenario.pk}),
            {
                "algorithm_choice": f"stream:{BaseKind.FEATURE_COUNT}",
                "geodataset": self.geodataset.pk,
                "feedstock": self.material.pk,
                "mass_basis": "invalid",
            },
        )
        self.assertContains(response, "mass basis", status_code=400)
        self.assertFalse(self.scenario.streams.exists())

    def test_geodataset_functions_api_exposes_step2_resources(self):
        lib = InventoryFactor.objects.create(
            owner=self.user,
            name="Visible lib factor",
            symbol="vis_factor",
            value=5.0,
            unit="kg / year",
            material=self.material,
        )
        private_other = InventoryFactor.objects.create(
            owner=self.other_user,
            name="Hidden lib factor",
            symbol="hid_factor",
            value=9.0,
            unit="kg / year",
            material=self.material,
        )
        self.client.force_login(self.user)
        response = self.client.get(
            reverse(
                "api-geodataset-functions",
                kwargs={"geodataset_pk": self.geodataset.pk},
            ),
            {"scenario": self.scenario.pk, "feedstock": self.material.pk},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        lib_ids = [item["id"] for item in data["library_factors"]]
        self.assertIn(lib.pk, lib_ids)
        self.assertNotIn(private_other.pk, lib_ids)
        self.assertIn("lookup_tables", data)
        self.assertIn("temporal_profiles", data)
        self.assertIn("composition_groups", data)
        self.assertIn("stream_templates", data)

    def test_save_as_template_requires_create_permission(self):
        stream = InventoryStream.objects.create(
            scenario=self.scenario,
            material=self.material,
            base_kind=BaseKind.DIRECT,
            base_value=10.0,
            base_unit="Mg / year",
        )
        # other_user owns their own scenario but has no add_streamtemplate perm.
        other_scenario = Scenario.objects.create(
            name="Other User Scenario",
            region=self.region,
            catchment=self.catchment,
            owner=self.other_user,
        )
        other_stream = InventoryStream.objects.create(
            scenario=other_scenario,
            material=self.material,
            base_kind=BaseKind.DIRECT,
            base_value=10.0,
            base_unit="Mg / year",
        )
        self.client.force_login(self.other_user)
        response = self.client.post(
            reverse(
                "scenario-save-stream-template",
                kwargs={"scenario_pk": other_scenario.pk, "stream_pk": other_stream.pk},
            ),
            {"name": "Unauthorized template"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            StreamTemplate.objects.filter(name="Unauthorized template").exists()
        )
        stream.delete()

    def test_instantiate_template_blocks_inaccessible_private_references(self):
        private_factor = InventoryFactor.objects.create(
            owner=self.user,
            name="Secret Yield",
            symbol="secret_yield",
            value=42.5,
            unit="Mg / year",
            publication_status="private",
        )
        published_template = StreamTemplate.objects.create(
            owner=self.user,
            name="Public Template With Private Factor",
            material=self.material,
            base_kind=BaseKind.DIRECT,
            base_value=1.0,
            base_unit="",
            publication_status="published",
        )
        from inventories.models import StreamTemplateFactor

        StreamTemplateFactor.objects.create(
            template=published_template,
            symbol="secret_yield",
            origin=FactorOrigin.LIBRARY,
            library_factor=private_factor,
            order=1,
        )
        other_scenario = Scenario.objects.create(
            name="Target Scenario",
            region=self.region,
            catchment=self.catchment,
            owner=self.other_user,
        )
        self.client.force_login(self.other_user)
        response = self.client.post(
            reverse(
                "scenario-instantiate-template",
                kwargs={"scenario_pk": other_scenario.pk},
            ),
            {"template": published_template.pk},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(other_scenario.streams.count(), 0)

    def test_scenario_and_template_detail_redact_private_factor_values(self):
        private_factor = InventoryFactor.objects.create(
            owner=self.user,
            name="Secret Yield Value",
            symbol="secret_y",
            value=77.77,
            unit="Mg / year",
            publication_status="private",
        )
        public_scenario = Scenario.objects.create(
            name="Public Scenario With Private Factor",
            region=self.region,
            catchment=self.catchment,
            owner=self.user,
            publication_status="published",
        )
        private_dataset = GeoDataset.objects.create(
            name="Secret Tree Dataset",
            model_name="HamburgRoadsideTrees",
            region=self.region,
            owner=self.user,
            publication_status="private",
        )
        stream = InventoryStream.objects.create(
            scenario=public_scenario,
            material=self.material,
            base_kind=BaseKind.FEATURE_COUNT,
            geodataset=private_dataset,
        )
        from inventories.models import StreamFactor

        StreamFactor.objects.create(
            stream=stream,
            symbol="secret_y",
            origin=FactorOrigin.LIBRARY,
            library_factor=private_factor,
            order=1,
        )
        public_template = stream.save_as_template(
            owner=self.user, name="Public Template Redacted"
        )
        public_template.publication_status = "published"
        public_template.save(update_fields=["publication_status"])

        self.client.force_login(self.other_user)
        scenario_resp = self.client.get(
            reverse("scenario-detail", kwargs={"pk": public_scenario.pk})
        )
        self.assertEqual(scenario_resp.status_code, 200)
        self.assertNotContains(scenario_resp, "77.77")
        self.assertNotContains(scenario_resp, "Secret Tree Dataset")
        self.assertContains(scenario_resp, "Private reference")

        template_resp = self.client.get(
            reverse("streamtemplate-detail", kwargs={"pk": public_template.pk})
        )
        self.assertEqual(template_resp.status_code, 200)
        self.assertNotContains(template_resp, "77.77")
        self.assertNotContains(template_resp, "Secret Tree Dataset")
        self.assertContains(template_resp, "Private reference")

    def test_post_stream_rejects_incompatible_lookup_table_columns(self):
        table = FactorLookupTable.objects.create(
            owner=self.user,
            name="Bad Column Table",
            key_columns=["nonexistent_column_xyz"],
            unit="kg / year",
        )
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("scenario-add-configuration", kwargs={"pk": self.scenario.pk}),
            {
                "algorithm_choice": f"stream:{BaseKind.FEATURE_COUNT}",
                "feedstock": self.material.pk,
                "geodataset": self.geodataset.pk,
                "kwarg_origin": [FactorOrigin.LOOKUP_TABLE],
                "kwarg_name": ["bad_lookup"],
                "kwarg_lookup_table": [str(table.pk)],
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"incompatible", response.content)
