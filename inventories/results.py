"""Fixed inventory results. A layer is the publication and provenance boundary."""

import re
from itertools import batched

from django.contrib.gis.db import models
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.urls import reverse

from materials.models import MaterialComponent

from .algorithms import PRODUCTION_DEVIATION_NAME
from .evaluator import MassBasis

FLOW_UNIT = "Mg/a"
GEOMETRY_TYPES = {
    "Point",
    "MultiPoint",
    "LineString",
    "MultiLineString",
    "Polygon",
    "MultiPolygon",
}


def _flow_unit(unit):
    """Only normalize explicit annual mass labels, not arbitrary free-text units."""
    rate = re.fullmatch(
        r"(mg|milligrams?|g|grams?|kg|kilograms?|Mg|megagrams?|t|tonnes?)"
        r"(?:\s*/\s*|\s+per\s+)(?:a|yr|year)",
        (unit or "").strip(),
    )
    if not rate:
        return unit or "", 1.0
    mass = rate[1]
    if mass == "mg" or mass.startswith("milli"):
        return FLOW_UNIT, 1e-9
    return FLOW_UNIT, {"g": 1e-6, "k": 0.001}.get(mass[0], 1.0)


def _map_key(scenario_id, stream_id, algorithm_id, feedstock_id):
    if stream_id is not None:
        source = f"stream_{stream_id}"
    else:
        # Historical `_feedstock_` keys may contain a sample series ID instead.
        source = f"algorithm_{algorithm_id}_material_{feedstock_id}"
    return f"result_of_scenario_{scenario_id}_{source}"


def _scaled(value, scale):
    return float(value) * scale if value is not None else None


class LayerManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(staged=False)

    @transaction.atomic
    def create_or_replace(
        self,
        *,
        scenario,
        feedstock,
        name,
        results,
        stream=None,
        algorithm=None,
        sample_series=None,
        staged=False,
        run_id=None,
    ):
        """Replace one output atomically. Tasks hold the scenario lock while writing."""
        if (stream is None) == (algorithm is None):
            raise ValueError("A result requires exactly one stream or algorithm.")
        features = results["features"]
        geom_type = (
            features[0]["geom"].geom_type if features else results.get("geom_type")
        )
        if geom_type not in GEOMETRY_TYPES:
            raise ValueError(f"Invalid result geometry type: {geom_type!r}")
        identity = {"scenario": scenario, "staged": staged}
        if stream is not None:
            if stream.scenario_id != scenario.pk or stream.material_id != feedstock.pk:
                raise ValueError("The stream does not match the scenario and material.")
            identity["stream"] = stream
            basis = stream.mass_basis
        else:
            identity.update(algorithm=algorithm, feedstock=feedstock)
            basis = results.get("mass_basis", MassBasis.UNSPECIFIED)
        map_key = _map_key(
            scenario.pk, stream and stream.pk, algorithm and algorithm.pk, feedstock.pk
        )
        if staged:
            identity["run_id"] = run_id
            map_key += f"_staged_{run_id or 'pending'}"
        fields = {
            "name": name,
            "geom_type": geom_type,
            "feedstock": feedstock,
            "sample_series": sample_series,
            "run_id": run_id,
            "mass_basis": MassBasis(basis),
        }
        layer, created = self.model.all_objects.update_or_create(
            **identity,
            defaults=fields,
            create_defaults={**fields, "table_name": map_key},
        )
        if not created:
            layer.features.all().delete()
            layer.result_values.all().delete()
        scale = layer.store_values(results)
        rows = (
            ResultFeature.from_feature(layer, feature, scale) for feature in features
        )
        for batch in batched(rows, 1000):
            ResultFeature.objects.bulk_create(batch)
        return layer


class Layer(models.Model):
    """A run's result for one stream or configured method and material.

    The historical table name is only a map URL key, never a SQL identifier.
    All features and values inherit their run, source, material and basis here.
    """

    name = models.CharField(max_length=56)
    geom_type = models.CharField(max_length=20)
    table_name = models.CharField("map key", max_length=200, unique=True)
    scenario = models.ForeignKey("inventories.Scenario", on_delete=models.CASCADE)
    feedstock = models.ForeignKey("materials.Material", on_delete=models.CASCADE)
    sample_series = models.ForeignKey(
        "materials.SampleSeries", on_delete=models.SET_NULL, blank=True, null=True
    )
    algorithm = models.ForeignKey(
        "inventories.InventoryAlgorithm",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
    )
    stream = models.ForeignKey(
        "inventories.InventoryStream", on_delete=models.SET_NULL, blank=True, null=True
    )
    mass_basis = models.CharField(
        max_length=12, choices=MassBasis.choices, default=MassBasis.UNSPECIFIED
    )
    staged = models.BooleanField(default=False)
    run_id = models.UUIDField(null=True, blank=True, db_index=True)

    objects = LayerManager()
    all_objects = models.Manager()

    def store_values(self, results):
        """Adapt evaluator and historical algorithm output at the write boundary."""
        totals = {}
        scales = {}
        deviations = {}
        values = []
        for entry in results.get("aggregated_values", ()):
            process_step = entry.get("process_step", "")
            kind = entry.get("kind")
            if entry.get("component") is not None:
                kind = ResultValue.Kind.COMPONENT
            elif kind is None:
                if entry["name"] == PRODUCTION_DEVIATION_NAME:
                    deviations[process_step] = entry
                    continue
                kind = (
                    ResultValue.Kind.TOTAL
                    if entry["name"] == "Total production"
                    else ResultValue.Kind.METRIC
                )
            kind = ResultValue.Kind(kind)
            value_unit, factor = entry["unit"] or "", 1.0
            if kind != ResultValue.Kind.METRIC:
                value_unit, factor = _flow_unit(value_unit)
            value = ResultValue(
                layer=self,
                kind=kind,
                name=entry["name"],
                amount=_scaled(entry["value"], factor),
                unit=value_unit,
                standard_deviation=_scaled(entry.get("standard_deviation"), factor),
                component_id=entry.get("component"),
                process_step=process_step,
            )
            if kind == ResultValue.Kind.TOTAL:
                totals[process_step] = value
                scales[process_step] = factor
            values.append(value)
        for process_step, deviation in deviations.items():
            total = totals.get(process_step)
            deviation_unit, factor = _flow_unit(deviation["unit"])
            if total is None or deviation_unit != total.unit:
                raise ValueError(
                    "Production and its deviation have incompatible units."
                )
            total.standard_deviation = _scaled(deviation["value"], factor)
        for distribution in results.get("aggregated_distributions", ()):
            process_step = distribution.get("process_step", "")
            total = totals.get(process_step)
            unit = total.unit if total else ""
            scale = scales.get(process_step, 1.0)
            for step in distribution["sets"]:
                for share in step["shares"]:
                    values.append(
                        ResultValue(
                            layer=self,
                            kind=ResultValue.Kind.SEASONAL,
                            name=distribution["name"],
                            process_step=process_step,
                            timestep_id=step["timestep"],
                            component_id=share["component"],
                            amount=_scaled(share["average"], scale),
                            standard_deviation=_scaled(
                                share.get("standard_deviation"), scale
                            ),
                            unit=unit,
                        )
                    )
        component_ids = {v.component_id for v in values if v.component_id is not None}
        components = MaterialComponent.objects.only("name").in_bulk(component_ids)
        for value in values:
            if value.component_id is not None:
                value.snapshot_component(components[value.component_id])
        ResultValue.objects.bulk_create(values)
        return scales.get("", 1.0)

    @transaction.atomic
    def publish(self):
        if not self.staged:
            return
        key = (
            {"algorithm_id": self.algorithm_id, "feedstock_id": self.feedstock_id}
            if self.algorithm_id is not None
            else {"stream_id": self.stream_id, "algorithm_id": None}
        )
        previous = Layer.objects.filter(scenario_id=self.scenario_id, **key)
        self.table_name = previous.values_list(
            "table_name", flat=True
        ).first() or _map_key(
            self.scenario_id, self.stream_id, self.algorithm_id, self.feedstock_id
        )
        previous.delete()
        self.staged = False
        self.save(update_fields=["staged", "table_name"])

    @property
    def aggregates(self):
        return [
            value
            for value in self.result_values.all()
            if value.kind != ResultValue.Kind.SEASONAL and not value.process_step
        ]

    def as_dict(self):
        return {
            "name": self.name,
            "geom_type": self.geom_type,
            "table_name": self.table_name,
            "scenario": self.scenario,
            "feedstock": self.feedstock,
            "inventory_algorithm": self.algorithm,
            "mass_basis": self.mass_basis,
            "aggregated_results": [
                {
                    "name": value.name,
                    "value": value.amount,
                    "unit": value.unit,
                    "standard_deviation": value.standard_deviation,
                }
                for value in self.aggregates
            ],
        }

    def feature_table_url(self):
        return reverse(
            "scenario-result-layer-map",
            kwargs={"pk": self.scenario_id, "layer_pk": self.pk},
        )

    @property
    def method_label(self):
        if self.algorithm_id is not None:
            return self.algorithm.name
        return self.stream.label if self.stream_id is not None else self.name

    @property
    def geodataset(self):
        source = self.algorithm if self.algorithm_id is not None else self.stream
        return getattr(source, "geodataset", None)


class ResultFeature(models.Model):
    layer = models.ForeignKey(Layer, related_name="features", on_delete=models.CASCADE)
    geom = models.GeometryField(srid=4326)
    amount = models.FloatField(null=True)
    standard_deviation = models.FloatField(null=True)
    properties = models.JSONField(default=dict, encoder=DjangoJSONEncoder)

    @classmethod
    def from_feature(cls, layer, feature, scale):
        properties = dict(feature)

        # Keep explicit JSON nulls distinct from keys absent on this feature.
        def amount(key):
            if properties.get(key) is not None:
                return _scaled(properties.pop(key), scale)
            return None

        return cls(
            layer=layer,
            geom=properties.pop("geom"),
            amount=amount("production"),
            standard_deviation=amount("production_standard_deviation"),
            properties=properties,
        )


class ResultValue(models.Model):
    class Kind(models.TextChoices):
        TOTAL = "total", "Production"
        METRIC = "metric", "Supporting measure"
        COMPONENT = "component", "Component production"
        SEASONAL = "seasonal", "Production by timestep"

    layer = models.ForeignKey(
        Layer, related_name="result_values", on_delete=models.CASCADE
    )
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.METRIC)
    name = models.CharField(max_length=255)
    component = models.ForeignKey(
        MaterialComponent, on_delete=models.SET_NULL, blank=True, null=True
    )
    source_component_id = models.PositiveIntegerField(editable=False, null=True)
    component_name = models.CharField(max_length=255, editable=False, blank=True)
    timestep = models.ForeignKey(
        "distributions.Timestep", on_delete=models.CASCADE, blank=True, null=True
    )
    process_step = models.CharField(max_length=128, blank=True)
    amount = models.FloatField()
    unit = models.CharField(max_length=40, blank=True)
    standard_deviation = models.FloatField(blank=True, null=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["layer", "process_step"],
                condition=models.Q(kind="total"),
                name="inventory_one_total_per_step",
            ),
        ]

    def clean(self):
        super().clean()
        if self.kind == self.Kind.SEASONAL and self.timestep_id is None:
            raise ValidationError({"timestep": "Seasonal results require a timestep."})

    def snapshot_component(self, component):
        self.source_component_id = component.pk
        self.component_name = component.name

    def save(self, *, update_fields=None, **kwargs):
        if update_fields is not None:
            update_fields = set(update_fields)
        if (
            (update_fields is None or {"component", "component_id"} & update_fields)
            and self.component_id is not None
            and self.component_id != self.source_component_id
        ):
            self.snapshot_component(self.component)
            if update_fields is not None:
                update_fields.update({"source_component_id", "component_name"})
        super().save(update_fields=update_fields, **kwargs)
