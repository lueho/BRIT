import logging

from distributions.models import TemporalDistribution, Timestep
from distributions.plots import BarChart, DataSet
from layer_manager.models import LayerAggregatedDistribution
from materials.models import MaterialComponentGroup
from utils.exceptions import UnitMismatchError

logger = logging.getLogger(__name__)


class ScenarioResult:
    scenario = None
    layers = None
    feedstocks = None
    timesteps = None

    def __init__(self, scenario):
        self.scenario = scenario
        self.layers = scenario.layer_set.all()
        self.feedstocks = scenario.feedstocks()
        self.timesteps = self.homogenize_timesteps()

    def homogenize_timesteps(self):
        if not self.layers.exists():
            return []
        timestep_ids = set()
        for layer in self.layers:
            agg_dist = layer.layeraggregateddistribution_set.first()
            if agg_dist is None:
                logger.warning(
                    "Layer %s (pk=%s) has no aggregated distribution.",
                    layer.name,
                    layer.pk,
                )
                continue
            if agg_dist.distribution is None:
                logger.warning(
                    "Layer %s (pk=%s) has an aggregated distribution with no distribution.",
                    layer.name,
                    layer.pk,
                )
                continue
            timestep_ids.update(
                agg_dist.distribution.timestep_set.values_list("id", flat=True)
            )
        return list(Timestep.objects.filter(id__in=timestep_ids))

    def material_component_groups(self):
        group_settings = []
        material_settings = self.scenario.feedstocks()
        for material_setting in material_settings:
            for (
                group_setting
            ) in material_setting.materialcomponentgroupsettings_set.all():
                if not group_setting.group == MaterialComponentGroup.objects.default():
                    group_settings.append(group_setting)
        return list(set(group_settings))

    def distributions(self):
        return TemporalDistribution.objects.filter(
            id__in=[
                ad["distribution"]
                for ad in LayerAggregatedDistribution.objects.filter(
                    layer__in=self.layers
                )
                .values("distribution")
                .distinct()
            ]
        )

    def production_units(self):
        """Units of the layer totals; more than one cannot be added up."""
        return sorted(
            {
                value.unit or ""
                for layer in self.layers
                for value in layer.layeraggregatedvalue_set.filter(
                    name="Total production"
                )
            }
        )

    def total_production(self):
        production_value = 0
        unit = None
        for layer in self.layers:
            agg_value = layer.layeraggregatedvalue_set.get(name="Total production")
            if unit is None:
                unit = agg_value.unit
            if agg_value.unit != unit:
                raise UnitMismatchError
            production_value += agg_value.value
        total_production = DataSet(
            label="Total production", data={"Total": production_value}, unit=unit
        )
        return total_production

    def total_production_per_feedstock(self):
        data = {}
        units = {}
        unit = None
        for layer in self.layers:
            agg_value = layer.layeraggregatedvalue_set.get(name="Total production")
            unit = agg_value.unit
            feedstock = layer.feedstock.name
            # Several inventories can yield the same material.
            if units.setdefault(feedstock, unit) != unit:
                raise UnitMismatchError
            data[feedstock] = data.get(feedstock, 0) + agg_value.value
        production = DataSet(
            label="Total production per feedstock", data=data, unit=unit
        )
        return production

    def get_charts(self):
        charts = {}

        # Total annual production per feedstock
        if len(self.production_units()) <= 1:
            production = self.total_production_per_feedstock()
            chart = BarChart(
                id="productionPerFeedstockBarChart",
                title="Total annual production per feedstock",
                unit=production.unit,
            )
            chart.add_dataset(production)
            charts.update({"productionPerFeedstockBarChart": chart.as_old_dict()})

        # Composition of total production by component group
        try:
            group_settings = self.material_component_groups()
            for group_setting in group_settings:
                xlabels, data = self.material_values_for_plot(group_setting)
                chart_id = group_setting.group.name.replace(" ", "") + "BarChart"
                charts.update(
                    {
                        chart_id: BarChart(
                            id=chart_id,
                            title="Production per component: "
                            + group_setting.group.name,
                            data=data,
                        ).as_old_dict()
                    }
                )
        except Exception:  # noqa: S110
            pass

        # Seasonal production by component
        chart = BarChart(
            id="seasonalFeedstockBarChart",
            title="Seasonal distribution of feedstocks",
            unit="Mg/a",
            show_legend=True,
        )
        for ds in self.seasonal_production_per_component():
            chart.add_dataset(ds)
        if chart.data:
            charts.update({"seasonalFeedstockBarChart": chart.as_old_dict()})

        return charts

    def seasonal_production_per_component(self):
        raw_datasets = []
        ordered_labels = []
        seen_labels = set()
        for layer in self.layers:
            agg_dist = layer.layeraggregateddistribution_set.filter(
                name__in=("Seasonal production per component", "Seasonal production")
            ).first()
            if agg_dist is None:
                continue
            for d in agg_dist.serialized:
                if d["label"] != layer.feedstock.name:
                    d["label"] = f"{layer.feedstock.name}: {d['label']}"
                for ts_label in d["data"]:
                    if ts_label not in seen_labels:
                        seen_labels.add(ts_label)
                        ordered_labels.append(ts_label)
                raw_datasets.append(d)
        datasets = []
        for d in raw_datasets:
            aligned_data = {
                label: d["data"].get(label, 0.0) for label in ordered_labels
            }
            datasets.append(
                DataSet(label=d["label"], data=aligned_data, unit=d["unit"])
            )
        return datasets

    def layer_summaries(self):
        layer_summaries = {}
        for layer in self.layers:
            layer_summaries[layer] = {
                "feedstock": layer.feedstock,
                "algorithm": layer.algorithm,
                "stream": layer.stream,
                "aggregated_values": list(layer.layeraggregatedvalue_set.all()),
                "map_link": layer.feature_table_url,
            }
        return layer_summaries

    def summary_dict(self):
        summary = {
            "scenario": {
                "name": self.scenario.name,
                "description": self.scenario.description,
            },
            "timesteps": [
                {
                    "name": timestep.name,
                    "composition": {
                        "materials": [
                            {"name": feedstock, "amount": amount, "unit": "Mg/a"}
                            for feedstock, amount in self.total_production_per_feedstock().items()
                        ]
                    },
                }
                for timestep in self.timesteps
            ],
        }
        return summary
