from decimal import Decimal

from django.urls import reverse

from materials.models import (
    ComponentMeasurement,
    Composition,
    Material,
    MaterialComponent,
    MaterialComponentGroup,
    Sample,
    SampleSeries,
)
from utils.properties.models import Unit
from utils.tests.testcases import ViewWithPermissionsTestCase

from ..models import InputMaterial


class SimuCFModelFormViewTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        material = Material.objects.create(name="Test Material")
        series = SampleSeries.objects.create(name="Test Series", material=material)
        sample = Sample.objects.create(
            name="Test Sample",
            material=material,
            series=series,
            publication_status="published",
        )
        cls.sample_pk = sample.pk
        group = MaterialComponentGroup.objects.create(name="Biochemical Composition")
        composition = Composition.objects.create(group=group, sample=sample)
        component_names = [
            "Carbohydrates",
            "Amino Acids",
            "Starches",
            "Hemicellulose",
            "Fats",
            "Waxes",
            "Proteins",
            "Cellulose",
            "Lignin",
        ]
        percent_unit = Unit.objects.filter(name="%").first() or Unit.objects.create(
            name="%", symbol="percent"
        )
        for name in component_names:
            component = MaterialComponent.objects.create(name=name)
            ComponentMeasurement.objects.create(
                sample=composition.sample,
                group=composition.group,
                component=component,
                unit=percent_unit,
                average=Decimal("70"),
            )

        private_sample = Sample.objects.create(
            name="Private Test Sample",
            material=material,
            series=series,
            owner=cls.owner,
            publication_status="private",
        )
        private_composition = Composition.objects.create(
            group=group, sample=private_sample
        )
        ComponentMeasurement.objects.create(
            sample=private_sample,
            group=private_composition.group,
            component=MaterialComponent.objects.get(name="Carbohydrates"),
            unit=percent_unit,
            average=Decimal("70"),
        )
        cls.private_input_material_pk = private_sample.pk

        cls.input_material = InputMaterial.objects.get(pk=cls.sample_pk)

    def test_get_http_200_ok_for_anonymous(self):
        response = self.client.get(reverse("simucf-form"))
        self.assertEqual(200, response.status_code)

    def test_get_returns_file(self):
        data = {
            "input_material": self.input_material.id,
            "amount": 100,
            "length_of_treatment": 30,
        }
        response = self.client.post(reverse("simucf-form"), data=data)
        self.assertEqual(
            response.get("Content-Disposition"),
            'attachment; filename="simucf-input.txt"',
        )

    def test_input_material_without_biochemical_settings_is_hidden_and_rejected(self):
        self.input_material.compositions.get(
            group__name="Biochemical Composition"
        ).delete()
        Composition.objects.create(
            sample=self.input_material,
            group=MaterialComponentGroup.objects.create(name="Other Composition"),
        )
        url = reverse("simucf-form")

        post_response = self.client.post(
            url,
            data={
                "input_material": self.sample_pk,
                "amount": 100,
                "length_of_treatment": 30,
            },
        )

        self.assertEqual(post_response.status_code, 200)
        error = post_response.context["form"].errors.as_data()["input_material"][0]
        self.assertEqual(error.code, "invalid_choice")
        self.assertNotIn("Content-Disposition", post_response)
        self.assertNotContains(self.client.get(url), self.input_material.name)

    def test_sample_with_only_excluded_measurement_is_hidden_and_rejected(self):
        sample = Sample.objects.create(
            name="Excluded Measurement Sample",
            material=self.input_material.material,
            series=self.input_material.series,
            publication_status="published",
        )
        group = self.input_material.composition.group
        Composition.objects.create(group=group, sample=sample)
        measurement = ComponentMeasurement.objects.get(
            sample=self.input_material, component__name="Carbohydrates"
        )
        ComponentMeasurement.objects.create(
            sample=sample,
            group=group,
            component=measurement.component,
            unit=measurement.unit,
            average=measurement.average,
            excluded_from_normalization=True,
        )
        url = reverse("simucf-form")

        with self.subTest("form choices"):
            self.assertNotContains(self.client.get(url), sample.name)

        with self.subTest("direct export"):
            response = self.client.post(
                url,
                data={
                    "input_material": sample.pk,
                    "amount": 100,
                    "length_of_treatment": 30,
                },
            )
            attachment_weights = next(
                (
                    line
                    for line in response.content.decode().splitlines()
                    if line.split("\t") == ["0,000"] * 9
                ),
                "",
            )
            self.assertNotIn("Content-Disposition", response, attachment_weights)
            self.assertEqual(response.status_code, 200)
            error = response.context["form"].errors.as_data()["input_material"][0]
            self.assertEqual(error.code, "invalid_choice")

    def test_private_input_material_is_hidden_and_rejected_for_anonymous_user(self):
        url = reverse("simucf-form")
        get_response = self.client.get(url)
        self.assertNotContains(get_response, "Private Test Sample")

        post_response = self.client.post(
            url,
            data={
                "input_material": self.private_input_material_pk,
                "amount": 100,
                "length_of_treatment": 30,
            },
        )

        self.assertEqual(post_response.status_code, 200)
        self.assertTrue(post_response.context["form"].errors)
        self.assertNotIn("Content-Disposition", post_response)
