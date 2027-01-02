from collections import defaultdict

from django.db.models import Prefetch

from distributions.models import TemporalDistribution
from distributions.plots import BarChart, DataSet
from utils.exceptions import UnitMismatchError

from .results import FLOW_UNIT, ResultValue


def _chart_labels(names):
    """Chart datasets use display labels as keys, but names are not unique."""
    if len(set(names.values())) == len(names):
        return names
    return {pk: f"{name} (#{pk})" for pk, name in names.items()}


class ScenarioResult:
    """Summaries and charts of the published source flows, not their process outputs."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.layers = (
            scenario.layer_set.select_related(
                "feedstock", "algorithm__geodataset", "stream__geodataset"
            )
            .prefetch_related(
                Prefetch(
                    "result_values",
                    queryset=ResultValue.objects.select_related(
                        "component", "timestep"
                    ),
                )
            )
            .order_by("pk")
        )
        self.totals = []
        self.components = defaultdict(list)
        self.seasonal = []
        for layer in self.layers:
            for value in layer.result_values.all():
                if value.process_step:
                    continue
                if value.kind == ResultValue.Kind.TOTAL:
                    self.totals.append(value)
                elif value.kind == ResultValue.Kind.COMPONENT:
                    self.components[layer, value.unit].append(value)
                elif value.kind == ResultValue.Kind.SEASONAL and value.timestep_id:
                    self.seasonal.append(value)
        self.timesteps = sorted(
            {value.timestep for value in self.seasonal},
            key=lambda step: (step.order, step.pk),
        )

    def distributions(self):
        return TemporalDistribution.objects.filter(
            pk__in={step.distribution_id for step in self.timesteps}
        )

    def production_units(self):
        return sorted({value.unit for value in self.totals})

    def mass_bases(self):
        return sorted({value.layer.mass_basis for value in self.totals})

    def total_production(self):
        production = self.total_production_per_feedstock()
        return DataSet(
            label="Total production",
            data={"Total": sum(production.values())},
            unit=production.unit,
        )

    def _amounts_by_material(self):
        if len(self.production_units()) > 1 or len(self.mass_bases()) > 1:
            raise UnitMismatchError
        amounts = defaultdict(float)
        for value in self.totals:
            amounts[value.layer.feedstock] += value.amount
        return amounts

    def total_production_per_feedstock(self):
        amounts = self._amounts_by_material()
        labels = _chart_labels({m.pk: m.name for m in amounts})
        return DataSet(
            label="Total production per feedstock",
            data={labels[m.pk]: amount for m, amount in amounts.items()},
            unit=self.totals[0].unit if self.totals else None,
        )

    def get_charts(self):
        charts = {}
        if self.totals and len(self.production_units()) == len(self.mass_bases()) == 1:
            production = self.total_production_per_feedstock()
            chart = BarChart(
                id="productionPerFeedstockBarChart",
                title="Total annual production per feedstock"
                if production.unit == FLOW_UNIT
                else "Total production per feedstock",
                unit=production.unit,
            )
            chart.add_dataset(production)
            charts[chart.id] = chart.as_old_dict()

        for index, ((layer, unit), values) in enumerate(self.components.items()):
            label = f"{layer.feedstock.name}: {layer.method_label}"
            labels = _chart_labels({v.pk: v.name for v in values})
            amounts = {labels[v.pk]: v.amount for v in values}
            chart = BarChart(
                id=f"componentBarChart{index}",
                title=f"Production per component: {label} ({layer.get_mass_basis_display()})",
                unit=unit,
            )
            chart.add_dataset(DataSet(label=label, data=amounts, unit=unit))
            charts[chart.id] = chart.as_old_dict()

        dimensions = {(v.unit, v.layer.mass_basis) for v in self.seasonal}
        if len(dimensions) == 1:
            chart = BarChart(
                id="seasonalFeedstockBarChart",
                title="Seasonal distribution of feedstocks",
                unit=self.seasonal[0].unit,
                show_legend=True,
            )
            for dataset in self.seasonal_production_per_component():
                chart.add_dataset(dataset)
            charts[chart.id] = chart.as_old_dict()
        return charts

    def seasonal_production_per_component(self):
        series = {}
        labels = _chart_labels({step.pk: step.name for step in self.timesteps})
        for value in self.seasonal:
            layer = value.layer
            key = (layer.pk, value.component_id, value.name)
            if key not in series:
                label = layer.feedstock.name
                if value.component_id and value.component.name != label:
                    label += f": {value.component.name}"
                series[key] = DataSet(
                    label=label,
                    data=dict.fromkeys(labels.values(), 0.0),
                    unit=value.unit,
                )
            series[key][labels[value.timestep_id]] += value.amount
        legend = _chart_labels({i: ds.label for i, ds in enumerate(series.values(), 1)})
        for i, dataset in enumerate(series.values(), 1):
            dataset.label = legend[i]
        return list(series.values())

    def layer_summaries(self):
        return {
            layer: {
                "feedstock": layer.feedstock,
                "algorithm": layer.algorithm,
                "stream": layer.stream,
                "aggregated_values": layer.aggregates,
                "map_link": layer.feature_table_url,
            }
            for layer in self.layers
        }

    def summary_dict(self):
        totals = self._amounts_by_material()
        by_step = defaultdict(list)
        for value in self.seasonal:
            by_step[value.timestep_id].append(
                {
                    "name": value.layer.feedstock.name,
                    "material_id": value.layer.feedstock_id,
                    "layer": value.layer_id,
                    "component": value.component.name if value.component_id else None,
                    "component_id": value.component_id,
                    "amount": value.amount,
                    "standard_deviation": value.standard_deviation,
                    "unit": value.unit,
                    "mass_basis": value.layer.mass_basis,
                }
            )
        return {
            "scenario": {
                "name": self.scenario.name,
                "description": self.scenario.description,
            },
            "totals": [
                {
                    "name": material.name,
                    "material_id": material.pk,
                    "amount": amount,
                    "unit": self.totals[0].unit,
                    "mass_basis": self.totals[0].layer.mass_basis,
                }
                for material, amount in totals.items()
            ],
            "timesteps": [
                {
                    "name": step.name,
                    "id": step.pk,
                    "composition": {"materials": by_step[step.pk]},
                }
                for step in self.timesteps
            ],
        }
