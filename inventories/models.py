import importlib
import pkgutil
import uuid
from contextlib import contextmanager

from celery.result import AsyncResult
from celery.states import READY_STATES
from django.contrib.auth.models import User
from django.contrib.gis.db.models.functions import Intersection
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.db.models.query import QuerySet
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.urls import reverse

import sources
from bibliography.models import Source
from distributions.models import TemporalDistribution, Timestep
from maps.models import Catchment, GeoDataset, Region
from maps.runtime_adapters import IDENTIFIER_PATTERN
from materials.models import (
    ComponentMeasurement,
    Material,
    MaterialComponent,
    MaterialComponentGroup,
    MaterialPropertyValue,
    SampleSeries,
)
from utils.object_management.models import NamedUserCreatedObject
from utils.properties.units import convert_weight_fraction_value

from .evaluator import (
    FILTER_OPERATORS,
    BaseKind,
    ColumnFactor,
    CompositionMeasurementSpec,
    CompositionSpec,
    Condition,
    FactorOrigin,
    LookupEntrySpec,
    LookupFactor,
    MassBasis,
    StreamSpec,
    TemporalProfileSpec,
    TemporalShareSpec,
    Term,
    validate_units,
)
from .evaluator import evaluate as evaluate_stream_spec
from .exceptions import BlockedRunningScenario
from .results import Layer as Layer
from .results import ResultFeature as ResultFeature
from .results import ResultValue as ResultValue

REGION_COVERAGE_THRESHOLD = 0.99


class InventoryAlgorithm(models.Model):
    """
    Links functions that are defined in the InventoryMixin to the corresponding geodatasets and feedstocks in the
    database. This model is for configuration by admins and must not be available to users. Customization by users can
    be done in InventoryAlgorithmParameter and InventoryAlgorithmParameterValue.
    """

    SOURCE_MODULE_PATH_ALIASES = {
        "flexibi_hamburg": "sources.roadside_trees.inventory.algorithms",
    }
    SOURCE_MODULE_PATH_ALIASES_REVERSED = {
        "sources.roadside_trees.inventory.algorithms": "flexibi_hamburg",
    }

    name = models.CharField(max_length=56)
    source_module = models.CharField(max_length=255, null=True)
    function_name = models.CharField(max_length=56, null=True)
    description = models.TextField(blank=True, null=True)
    geodataset = models.ForeignKey(
        GeoDataset, on_delete=models.CASCADE
    )  # TODO: Make many2many?
    feedstocks = models.ManyToManyField(Material)
    default = models.BooleanField(
        "Default for this combination of geodataset and feedstock", default=False
    )
    source = models.ForeignKey(Source, on_delete=models.PROTECT, null=True)

    # TODO: How are default values controlled?

    @staticmethod
    def normalize_source_module(source_module):
        if source_module in InventoryAlgorithm.SOURCE_MODULE_PATH_ALIASES_REVERSED:
            return InventoryAlgorithm.SOURCE_MODULE_PATH_ALIASES_REVERSED[source_module]
        if source_module.startswith("case_studies.") and source_module.endswith(
            ".algorithms"
        ):
            return source_module.removeprefix("case_studies.").removesuffix(
                ".algorithms"
            )
        return source_module

    @staticmethod
    def get_module_path(source_module):
        source_module = InventoryAlgorithm.normalize_source_module(source_module)
        if "." in source_module:
            return source_module
        return InventoryAlgorithm.SOURCE_MODULE_PATH_ALIASES.get(
            source_module, source_module
        )

    @staticmethod
    def task_reference_lookup_candidates(source_module):
        normalized_source_module = InventoryAlgorithm.normalize_source_module(
            source_module
        )
        candidates = [source_module]
        if normalized_source_module not in candidates:
            candidates.append(normalized_source_module)
        module_path = InventoryAlgorithm.get_module_path(normalized_source_module)
        if module_path not in candidates:
            candidates.append(module_path)
        return candidates

    @staticmethod
    def available_modules():
        core_modules = ["inventories.algorithms"]
        legacy_modules = sorted(InventoryAlgorithm.SOURCE_MODULE_PATH_ALIASES)
        source_modules = []
        for module in pkgutil.iter_modules(sources.__path__):
            if not module.ispkg:
                continue
            module_path = f"sources.{module.name}.inventory.algorithms"
            try:
                inventory_module = importlib.import_module(module_path)
            except ModuleNotFoundError as exc:
                if exc.name != module_path and not module_path.startswith(
                    f"{exc.name}."
                ):
                    raise
                continue
            if hasattr(inventory_module, "InventoryAlgorithms"):
                source_modules.append(module_path)

        return core_modules + legacy_modules + sorted(source_modules)

    @staticmethod
    def available_functions(module_name):
        module = importlib.import_module(
            InventoryAlgorithm.get_module_path(module_name)
        )
        return [
            alg
            for alg in module.InventoryAlgorithms.__dict__
            if not alg.startswith("__")
        ]

    @staticmethod
    def build_task_reference(source_module, function_name):
        return f"{InventoryAlgorithm.get_module_path(source_module)}:{function_name}"

    @staticmethod
    def parse_task_reference(task_reference):
        module_path, function_name = task_reference.split(":", 1)
        if module_path.startswith("case_studies.") and module_path.endswith(
            ".algorithms"
        ):
            source_module = module_path.removeprefix("case_studies.").removesuffix(
                ".algorithms"
            )
        else:
            source_module = module_path
        return source_module, function_name

    @classmethod
    def from_task_reference(cls, task_reference):
        source_module, function_name = cls.parse_task_reference(task_reference)
        for candidate in cls.task_reference_lookup_candidates(source_module):
            try:
                return cls.objects.get(
                    source_module=candidate, function_name=function_name
                )
            except cls.DoesNotExist:
                continue
        raise cls.DoesNotExist(
            f"InventoryAlgorithm matching query does not exist for {task_reference}."
        )

    @property
    def module_path(self):
        return self.get_module_path(self.source_module)

    @property
    def task_reference(self):
        return self.build_task_reference(self.source_module, self.function_name)

    def import_module(self):
        return importlib.import_module(self.module_path)

    def execute(self, **kwargs):
        module = self.import_module()
        kwargs.setdefault("geodataset_id", self.geodataset_id)
        return getattr(module.InventoryAlgorithms, self.function_name)(**kwargs)

    def default_values(self):
        """
        Returns a queryset of all default values of parameters of this algorithm.
        """
        values = {}
        for parameter in self.inventoryalgorithmparameter_set.all():
            if parameter not in values.keys():
                values[parameter] = []
            for value in InventoryAlgorithmParameterValue.objects.filter(
                parameter=parameter, default=True, is_custom=False
            ):
                values[parameter].append(value)
        return values

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # Wrap the UPDATE in an atomic so the post-save guard's row locks stay
        # held through the write and any invalidation rolls back atomically.
        with transaction.atomic():
            return super().save(*args, **kwargs)


class InventoryAlgorithmParameter(models.Model):
    descriptive_name = models.CharField(max_length=56)
    short_name = models.CharField(
        max_length=28,
        validators=[
            RegexValidator(
                regex=r"^\w{1,28}$",
                message="Invalid parameter short_name. Do not use space"
                "or special characters.",
                code="invalid_parameter_name",
            )
        ],
    )
    description = models.TextField(blank=True, null=True)
    inventory_algorithm = models.ManyToManyField(
        InventoryAlgorithm
    )  # TODO: convert to foreign key
    unit = models.CharField(max_length=20, blank=True, null=True)
    is_required = models.BooleanField(default=False)

    def default_value(self):
        return InventoryAlgorithmParameterValue.objects.get(
            parameter=self, default=True
        )

    def __str__(self):
        return self.short_name


class InventoryAlgorithmParameterValue(models.Model):
    class ValueType(models.IntegerChoices):
        NUMERIC = 1
        SELECTION = 2

    name = models.CharField(max_length=56)
    type = models.IntegerField(choices=ValueType.choices, default=ValueType.NUMERIC)
    description = models.TextField(blank=True, null=True)
    parameter = models.ForeignKey(
        InventoryAlgorithmParameter, on_delete=models.CASCADE, null=True
    )
    value = models.FloatField()
    standard_deviation = models.FloatField(blank=True, null=True)
    source = models.CharField(
        max_length=200, blank=True, null=True
    )  # TODO: connect to bibliography
    default = models.BooleanField(default=False)
    is_custom = models.BooleanField(
        "User-provided assumption, not a curated preset", default=False
    )

    def __str__(self):
        if self.type == 1:
            return f"{self.value} ({self.source})"
        elif self.type == 2:
            return f"{self.name}"
        return self.name

    def save(self, *args, **kwargs):
        # Wrap the UPDATE in an atomic so the post-save guard and the
        # parameter-default fanout stay inside one transaction.
        with transaction.atomic():
            return super().save(*args, **kwargs)


@receiver(pre_save, sender=InventoryAlgorithmParameterValue)
def auto_default(sender, instance, **kwargs):
    """
    Makes sure that defaults are always set correctly, even if the user provides incoherent input.
    """
    # User-provided assumptions are never defaults.
    if instance.is_custom:
        instance.default = False
        return
    # If there is no default, yet, make the new instance default
    if not instance.default:
        if not instance.parameter.inventoryalgorithmparametervalue_set.exclude(
            id=instance.id
        ).filter(default=True):
            instance.default = True


@receiver(post_save, sender=InventoryAlgorithmParameterValue)
def manage_parameter_value_defaults(sender, instance, created, **kwargs):
    """
    Makes sure that defaults are always set correctly, even if the user provides incoherent input.
    """
    # If the new instance is set to default and there are other old defaults, override them.
    if instance.default:
        for val in instance.parameter.inventoryalgorithmparametervalue_set.exclude(
            id=instance.id
        ).filter(default=True):
            val.default = False
            val.save()


class ScenarioConfigurationError(Exception):
    pass


class WrongParameterForInventoryAlgorithm(Exception):
    def __init__(self, value):
        super().__init__(
            f"The provided value: {value} does not belong to a parameter of the chosen algorithm."
        )


class FeedstockNotImplemented(Exception):
    def __init__(self, feedstock):
        super().__init__(
            f"The feedstock: {feedstock} cannot be included because there is not dataset and or "
            "algorithm for it in this region"
        )


SCENARIO_STATUS = (
    ("administrative", "administrative"),
    ("custom", "custom"),
)


class ScenarioStatus(models.Model):
    class Status(models.IntegerChoices):
        CHANGED = 1
        RUNNING = 2
        FINISHED = 3
        FAILED = 4

    class Meta:
        verbose_name_plural = "scenario statuses"

    scenario = models.OneToOneField("Scenario", on_delete=models.CASCADE, null=True)
    status = models.IntegerField(choices=Status.choices, default=Status.CHANGED)
    failed_algorithm = models.ForeignKey(
        InventoryAlgorithm,
        blank=True,
        null=True,
        on_delete=models.PROTECT,
    )
    failed_stream = models.ForeignKey(
        "InventoryStream",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
    )
    failure_message = models.TextField(blank=True)
    run_id = models.UUIDField(null=True, blank=True, db_index=True)

    def __str__(self):
        return f"Status of Scenario {self.scenario}: {self.status}"


class Scenario(NamedUserCreatedObject):
    name = models.CharField(max_length=56, default="Custom Scenario")
    owner = models.ForeignKey(User, on_delete=models.CASCADE, null=True)
    description = models.TextField(blank=True, null=True)
    region = models.ForeignKey(Region, on_delete=models.CASCADE, null=True)
    catchment = models.ForeignKey(
        Catchment, on_delete=models.CASCADE, null=True, related_name="scenarios"
    )  # TODO: make many-to-many?
    showcase = models.ForeignKey(
        "closecycle.Showcase",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scenarios",
        help_text="CLOSECYCLE showcase whose inventory this scenario "
        "evaluates within its TBN region.",
    )

    # TODO: Add duplicate functionality

    @property
    def status(self):
        return ScenarioStatus.Status(self.scenariostatus.status)

    @status.setter
    def status(self, status: ScenarioStatus.Status):
        self.set_status(status)

    def save(self, *args, **kwargs):
        # Wrap the UPDATE in an atomic so the pre_save evaluation guard's row
        # locks stay held through the write.
        with transaction.atomic():
            super().save(*args, **kwargs)

    def set_status(self, status):
        if isinstance(status, ScenarioStatus.Status):
            self.scenariostatus.status = status
            update_fields = ["status"]
            if status != ScenarioStatus.Status.FAILED:
                self.scenariostatus.failed_algorithm = None
                self.scenariostatus.failed_stream = None
                self.scenariostatus.failure_message = ""
                update_fields.extend(
                    ["failed_algorithm", "failed_stream", "failure_message"]
                )
            if status == ScenarioStatus.Status.CHANGED:
                self.scenariostatus.run_id = None
                update_fields.append("run_id")
            self.scenariostatus.save(update_fields=update_fields)

    def available_feedstocks(self):
        """
        Returns all materials that can be included in this scenario.
        """
        return Material.objects.filter(
            id__in=self.available_inventory_algorithms().values("feedstocks")
        )

    def feedstocks(self):
        """
        Returns all materials that have been included in this scenario.
        """
        return Material.objects.filter(
            id__in=self.scenarioinventoryconfiguration_set.all().values("feedstock")
        )

    def available_geodatasets(
        self, feedstock: Material = None, feedstocks: QuerySet = None
    ):
        """
        Returns a queryset of geodatasets that can be used in this scenario. By providing either a Material object or
        a queryset of Materials as keyword argument feedstock/feedstocks respectively, the query is reduced to
        geodatasets which have algorithms for these given feedstocks.
        """
        if feedstocks is None and feedstock is None:
            feedstocks = Material.objects.filter(type="material")
        elif feedstocks is None and feedstock is not None:
            feedstocks = Material.objects.filter(id=feedstock.id)

        return self.compatible_geodatasets().filter(
            id__in=InventoryAlgorithm.objects.filter(feedstocks__in=feedstocks).values(
                "geodataset"
            )
        )

    def compatible_geodatasets(self, queryset=None):
        """
        Returns the geodatasets that can feed this scenario: those of the scenario region itself and those whose
        region covers it (e.g. a country-wide dataset for a municipality scenario). A region covers the scenario
        region when it overlaps at least REGION_COVERAGE_THRESHOLD of its area, which tolerates small border
        mismatches between geometries from different sources.
        """
        if queryset is None:
            queryset = GeoDataset.objects.all()
        if self.region_id is None:
            return queryset.none()
        match = models.Q(region_id=self.region_id)
        region_geom = self.region.geom
        if region_geom is not None and not region_geom.empty and region_geom.area > 0:
            covering_regions = (
                Region.objects.filter(borders__geom__intersects=region_geom)
                .annotate(
                    overlap=models.Func(
                        Intersection("borders__geom", region_geom),
                        function="ST_Area",
                        output_field=models.FloatField(),
                    )
                )
                .filter(overlap__gte=region_geom.area * REGION_COVERAGE_THRESHOLD)
                .values("pk")
            )
            match |= models.Q(region__in=covering_regions)
        return queryset.filter(match)

    def evaluated_geodatasets(
        self, feedstock: Material = None, feedstocks: QuerySet = None
    ):
        if feedstocks is None and feedstock is None:
            feedstocks = Material.objects.filter(type="material")
        elif feedstocks is None and feedstock is not None:
            feedstocks = Material.objects.filter(id=feedstock.id)
        return GeoDataset.objects.filter(
            id__in=ScenarioInventoryConfiguration.objects.filter(
                scenario=self, feedstock__in=feedstocks
            ).values("geodataset")
        )

    def remaining_geodataset_options(
        self, feedstock: Material = None, feedstocks: QuerySet = None
    ):
        if feedstocks is None and feedstock is None:
            feedstocks = Material.objects.filter(type="material")
        elif feedstocks is None and feedstock is not None:
            feedstocks = Material.objects.filter(id=feedstock.id)
        return self.available_geodatasets(feedstocks=feedstocks).difference(
            self.evaluated_geodatasets(feedstocks=feedstocks)
        )

    def available_inventory_algorithms(
        self,
        feedstock: Material = None,
        feedstocks: QuerySet = None,
        geodataset: GeoDataset = None,
        geodatasets: QuerySet = None,
    ):
        if feedstocks is None and feedstock is None:
            feedstocks = Material.objects.filter(type="material")
        elif feedstocks is None and feedstock is not None:
            feedstocks = Material.objects.filter(id=feedstock.id)

        if geodatasets is None and geodataset is None:
            geodatasets = GeoDataset.objects.all()
        elif geodatasets is None and geodataset is not None:
            geodatasets = GeoDataset.objects.filter(id=geodataset.id)

        geodatasets = self.compatible_geodatasets(geodatasets)

        return InventoryAlgorithm.objects.filter(
            feedstocks__in=feedstocks, geodataset__in=geodatasets
        )

    def evaluated_inventory_algorithms(self):
        return InventoryAlgorithm.objects.filter(
            id__in=ScenarioInventoryConfiguration.objects.filter(scenario=self).values(
                "inventory_algorithm"
            )
        )

    def remaining_inventory_algorithm_options(self, feedstock, geodataset):
        if ScenarioInventoryConfiguration.objects.filter(
            scenario=self, feedstock=feedstock, geodataset=geodataset
        ):
            return InventoryAlgorithm.objects.none()
        else:
            return InventoryAlgorithm.objects.filter(
                feedstocks=feedstock, geodataset=geodataset
            )

    def default_inventory_algorithms(self):
        return InventoryAlgorithm.objects.filter(
            geodataset__in=self.compatible_geodatasets(), default=True
        )

    def inventory_algorithm_config(self, algorithm, feedstock):
        configuration = self.configuration().filter(
            inventory_algorithm=algorithm, feedstock=feedstock
        )
        return {
            "scenario": self,
            "feedstock": feedstock,
            "sample_series": configuration.values_list(
                "sample_series", flat=True
            ).first(),
            "geodataset": algorithm.geodataset,
            "inventory_algorithm": algorithm,
            "parameters": [
                {conf.inventory_parameter.short_name: conf.inventory_value.id}
                for conf in configuration.select_related(
                    "inventory_parameter", "inventory_value"
                )
                if conf.inventory_parameter and conf.inventory_value
            ],
        }

    def add_inventory_algorithm(
        self,
        feedstock: Material,
        algorithm: InventoryAlgorithm,
        custom_parameter_values=None,
        sample_series: SampleSeries = None,
    ):
        """
        Adds an inventory algorithm to and the given parameter values to the scenario configuration. If no
        parameter values are given, the algorithm will be added with default values.
        """

        if feedstock not in self.available_feedstocks():
            raise FeedstockNotImplemented(feedstock)

        if custom_parameter_values:
            values = custom_parameter_values
        else:
            values = algorithm.default_values()

        with transaction.atomic():
            if not values:
                config = {
                    "scenario": self,
                    "feedstock": feedstock,
                    "sample_series": sample_series,
                    "geodataset": algorithm.geodataset,
                    "inventory_algorithm": algorithm,
                }
                ScenarioInventoryConfiguration.objects.create(**config)
                return

            for parameter, value_list in values.items():
                for value in value_list:
                    config = {
                        "scenario": self,
                        "feedstock": feedstock,
                        "sample_series": sample_series,
                        "geodataset": algorithm.geodataset,
                        "inventory_algorithm": algorithm,
                        "inventory_parameter": parameter,
                        "inventory_value": value,
                    }
                    ScenarioInventoryConfiguration.objects.create(**config)

    def remove_inventory_algorithm(
        self, algorithm: InventoryAlgorithm, feedstock: Material
    ):
        """
        Remove all entries from the configuration that are associated with the given algorithm.
        """
        for config_entry in self.configuration().filter(
            inventory_algorithm=algorithm, feedstock=feedstock
        ):
            config_entry.delete()

    def delete_result_layers(self):
        self.layer_set(manager="all_objects").all().delete()

    def delete_configuration(self):
        """
        Removes all entries from the configuration that are associated with this scenario. Handle with care!
        An improperly configured scenario will lead to unexpected behaviour.
        """
        for config_entry in self.configuration():
            config_entry.delete()

    def reset_configuration(self):
        self.delete_configuration()
        self.create_default_configuration()

    def is_valid_configuration(self):
        configuration = self.configuration()
        # At least one algorithm entry or stream for a scenario
        if not configuration:
            if self.streams.exists():
                return
            raise ScenarioConfigurationError("The scenario is not configured.")

        # Get all inventory algorithms that are used in this scenario
        algorithms = [
            c.inventory_algorithm for c in configuration.distinct("inventory_algorithm")
        ]

        # Are all required parameters included in the configuration?
        required = InventoryAlgorithmParameter.objects.filter(
            inventory_algorithm__in=algorithms, is_required=True
        ).values_list("id")
        configured = configuration.values_list("inventory_parameter")
        if not set(required).issubset(configured):
            raise ScenarioConfigurationError("Not all required parameters are defined.")

        # Is each parameter only defined once per feedstock and algorithm?
        parameter_entries = list(
            configuration.filter(inventory_parameter__isnull=False).values_list(
                "feedstock", "inventory_algorithm", "inventory_parameter"
            )
        )
        if not len(set(parameter_entries)) == len(parameter_entries):
            raise ScenarioConfigurationError(
                "There are double defined parameters in the configuration"
            )

    def create_default_configuration(self):
        """
        Gathers all defaults that are necessary to evaluate a defined base scenario and saves them as entries in
        ScenarioInventoryConfiguration. The scenario can now be evaluated with defaults or be customized in a second
        step.
        :return:
        """
        for algorithm in self.default_inventory_algorithms():
            for feedstock in algorithm.feedstocks.all():
                self.add_inventory_algorithm(feedstock, algorithm)

    def configuration(self):
        return ScenarioInventoryConfiguration.objects.filter(scenario=self)

    def inventory_execution_plan(self):
        inventory_config = {}
        for entry in self.configuration().select_related(
            "inventory_algorithm", "inventory_parameter", "inventory_value"
        ):
            feedstock = entry.feedstock.id
            algorithm = entry.inventory_algorithm
            parameter = (
                entry.inventory_parameter.short_name
                if entry.inventory_parameter
                else None
            )
            if entry.inventory_value:
                value = entry.inventory_value.value
                standard_deviation = entry.inventory_value.standard_deviation

            if feedstock not in inventory_config.keys():
                inventory_config[feedstock] = {}
            if algorithm.id not in inventory_config[feedstock].keys():
                kwargs = {
                    "catchment_id": self.catchment.id,
                    "scenario_id": self.id,
                    "feedstock_id": feedstock,
                }
                if entry.sample_series_id:
                    kwargs["sample_series_id"] = entry.sample_series_id
                inventory_config[feedstock][algorithm.id] = {
                    "algorithm": algorithm,
                    "kwargs": kwargs,
                }
            elif (
                entry.sample_series_id
                and "sample_series_id"
                not in inventory_config[feedstock][algorithm.id]["kwargs"]
            ):
                inventory_config[feedstock][algorithm.id]["kwargs"][
                    "sample_series_id"
                ] = entry.sample_series_id
            if (
                parameter
                and parameter not in inventory_config[feedstock][algorithm.id]["kwargs"]
            ):
                inventory_config[feedstock][algorithm.id]["kwargs"][parameter] = {
                    "value": value,
                    "standard_deviation": standard_deviation,
                    "unit": entry.inventory_parameter.unit or "",
                    "selection": entry.inventory_value.name or "",
                }

        return [
            execution
            for feedstock_config in inventory_config.values()
            for execution in feedstock_config.values()
        ]

    def stream_execution_plan(self):
        """The streams evaluated next to the algorithm executions."""
        return list(self.streams.order_by("pk"))

    def serialize_inventory_execution_plan(self, execution_plan):
        inventory_config = {}
        for execution in execution_plan:
            feedstock = execution["kwargs"]["feedstock_id"]
            function = execution["algorithm"].task_reference
            if feedstock not in inventory_config.keys():
                inventory_config[feedstock] = {}
            inventory_config[feedstock][function] = execution["kwargs"].copy()

        return inventory_config

    def configuration_for_template(self):
        config = {}
        for entry in self.configuration().select_related(
            "feedstock", "inventory_algorithm", "inventory_parameter", "inventory_value"
        ):
            feedstock = entry.feedstock
            algorithm = entry.inventory_algorithm
            parameter = entry.inventory_parameter
            value = entry.inventory_value

            if feedstock not in config.keys():
                config[feedstock] = {}
            if algorithm not in config[feedstock]:
                config[feedstock][algorithm] = {}
            if parameter not in config[feedstock][algorithm]:
                config[feedstock][algorithm][parameter] = value

        return config

    def result_features_collections(self):
        return [layer.features.all() for layer in self.layer_set.all()]

    def summary_dict(self):
        summary = {
            "Name": self.name,
            "Case study region": {
                "Name": self.region.name,
            },
            "Catchment": {
                "Name": self.catchment.name,
                "Description": self.catchment.description,
            },
            "Description": self.description,
        }
        return summary

    @property
    def detail_url(self):
        return self.get_absolute_url()

    @property
    def update_url(self):
        return reverse("scenario-update", kwargs={"pk": self.id})

    @property
    def delete_url(self):
        return reverse("scenario-delete-modal", kwargs={"pk": self.id})

    def get_absolute_url(self):
        return reverse("scenario-detail", kwargs={"pk": self.id})

    def __str__(self):
        return self.name


class InventoryAmountShare(models.Model):
    """Seasonal production shares entered per scenario and feedstock.

    Manually maintained input data: hamburg_roadside_tree_production reads
    these shares via feedstock.inventoryamountshare_set to render the
    "Seasonal production per component" distribution chart.
    """

    owner = models.ForeignKey(User, default=1, on_delete=models.CASCADE)
    scenario = models.ForeignKey(Scenario, null=True, on_delete=models.CASCADE)
    feedstock = models.ForeignKey(SampleSeries, null=True, on_delete=models.CASCADE)
    timestep = models.ForeignKey(Timestep, null=True, on_delete=models.CASCADE)
    average = models.FloatField(default=0.0)
    standard_deviation = models.FloatField(default=0.0)


@receiver(pre_save, sender=Scenario)
def block_running_scenario(sender, instance, **kwargs):
    """Checks if a scenario is being evaluated before it can be saved."""
    if instance.pk is None:
        return

    with locked_scenario_evaluation(instance.pk) as locked:
        if locked is None:
            return
        _, scenario_status, running_tasks = locked

        if not running_tasks:
            if scenario_status.status == ScenarioStatus.Status.RUNNING:
                raise BlockedRunningScenario
            return

        for task in running_tasks:
            if is_backend_task_active(task.uuid):
                raise BlockedRunningScenario

        # Recover an orphaned RUNNING attempt without changing settled failure
        # diagnostics for metadata-only edits.
        if scenario_status.status == ScenarioStatus.Status.RUNNING:
            instance.scenariostatus = _invalidate_evaluation(instance.pk)


SCENARIO_EVALUATION_INPUT_FIELDS = ("region", "catchment")


@receiver(pre_save, sender=Scenario)
def detect_scenario_evaluation_input_change(
    sender, instance, update_fields=None, **kwargs
):
    """Records whether a save changes a field that the evaluation depends on."""
    if instance.pk is None:
        return
    names = SCENARIO_EVALUATION_INPUT_FIELDS
    if update_fields is not None:
        updated = set(update_fields)
        names = [n for n in names if n in updated or f"{n}_id" in updated]
    if not names:
        instance._evaluation_inputs_changed = False
        return
    fields = [f"{name}_id" for name in names]
    previous = Scenario.objects.filter(pk=instance.pk).values_list(*fields).first()
    current = tuple(getattr(instance, field) for field in fields)
    instance._evaluation_inputs_changed = previous != current


@receiver(post_save, sender=Scenario)
def manage_scenario_status(sender, instance, created, **kwargs):
    """
    Whenever a new Scenario instance is created, this creates a ScenarioStatus instance for it.
    Edits of the region or catchment invalidate the results and set the status to CHANGED.
    Metadata edits such as name, description, showcase or publication status keep the results.
    """
    if created:
        ScenarioStatus.objects.create(scenario=instance)
    elif getattr(instance, "_evaluation_inputs_changed", True):
        evaluation = _invalidate_evaluation(instance.pk)
        if evaluation is None:
            raise BlockedRunningScenario
        instance.scenariostatus = evaluation


class ScenarioInventoryConfiguration(models.Model):
    scenario = models.ForeignKey(Scenario, on_delete=models.CASCADE)
    feedstock = models.ForeignKey(Material, on_delete=models.CASCADE, null=True)
    sample_series = models.ForeignKey(
        SampleSeries,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        help_text=(
            "Optional temporal profile for algorithms that need seasonal "
            "data. Most inventories only need the material itself."
        ),
    )
    geodataset = models.ForeignKey(GeoDataset, on_delete=models.CASCADE)
    inventory_algorithm = models.ForeignKey(
        InventoryAlgorithm, on_delete=models.PROTECT
    )
    inventory_parameter = models.ForeignKey(
        InventoryAlgorithmParameter, on_delete=models.CASCADE, null=True
    )
    inventory_value = models.ForeignKey(
        InventoryAlgorithmParameterValue, on_delete=models.CASCADE, null=True
    )

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if _evaluation_input_locked(self.scenario_id):
                raise BlockedRunningScenario
            super().save(*args, **kwargs)
            _invalidate_evaluation(self.scenario_id)

    def get_absolute_url(self):
        return reverse("scenario-detail", kwargs={"pk": self.scenario.pk})


def _mark_referencing_scenarios_changed(model_class, instance):
    """Invalidate all scenarios referencing the given instance through
    ScenarioInventoryConfiguration, guarding against active evaluation work."""
    field_map = {
        InventoryAlgorithm: "inventory_algorithm",
        InventoryAlgorithmParameterValue: "inventory_value",
    }
    fk_field = field_map.get(model_class)
    if fk_field is None:
        return
    scenario_ids = list(
        ScenarioInventoryConfiguration.objects.filter(**{fk_field: instance})
        .values_list("scenario_id", flat=True)
        .distinct()
        .order_by("scenario_id")
    )
    for scenario_id in scenario_ids:
        if _evaluation_input_locked(scenario_id):
            raise BlockedRunningScenario
    for scenario_id in scenario_ids:
        _invalidate_evaluation(scenario_id)


@receiver(post_save, sender=InventoryAlgorithm)
def propagate_algorithm_change_to_scenarios(sender, instance, created, **kwargs):
    if not created:
        _mark_referencing_scenarios_changed(InventoryAlgorithm, instance)


@receiver(post_save, sender=InventoryAlgorithmParameterValue)
def propagate_parameter_value_change_to_scenarios(sender, instance, created, **kwargs):
    if not created:
        _mark_referencing_scenarios_changed(InventoryAlgorithmParameterValue, instance)


STREAM_SYMBOL_VALIDATOR = RegexValidator(
    r"^[A-Za-z_]\w{0,27}$",
    "Use letters, digits and underscores only, starting with a letter "
    "(max 28 characters).",
)


class ScenarioEvaluationInput(models.Model):
    """A record whose change invalidates the evaluation of its scenario.

    Writes are refused while the scenario is being evaluated; cascaded
    deletes are covered by the signal receivers below.
    """

    class Meta:
        abstract = True

    def evaluated_scenario_id(self):
        raise NotImplementedError

    def save(self, *args, **kwargs):
        with transaction.atomic():
            scenario_id = self.evaluated_scenario_id()
            if _evaluation_input_locked(scenario_id):
                raise BlockedRunningScenario
            super().save(*args, **kwargs)
            _invalidate_evaluation(scenario_id)


def _measurement_to_term(symbol, measurement):
    """Convert a MaterialPropertyValue or ComponentMeasurement into a Term."""
    unit = getattr(measurement, "unit", None)
    average = float(measurement.average)
    std = (
        abs(float(measurement.standard_deviation))
        if measurement.standard_deviation is not None
        else None
    )
    if unit is not None and unit.is_weight_fraction:
        token = (unit.symbol or unit.name or "").strip()
        average = float(
            convert_weight_fraction_value(measurement.average, token, "kg/kg")
        )
        if std is not None:
            std = float(
                convert_weight_fraction_value(
                    abs(measurement.standard_deviation), token, "kg/kg"
                )
            )
        return Term(symbol, average, std, "")
    unit_str = ""
    if unit is not None:
        sym = (unit.symbol or "").strip()
        if sym and not getattr(unit, "dimensionless", False):
            unit_str = sym
    return Term(symbol, average, std, unit_str)


def measurement_fraction(measurement):
    """Return a ComponentMeasurement average as a 0..1 mass fraction."""
    unit = getattr(measurement, "unit", None)
    if unit is not None and unit.is_weight_fraction:
        token = (unit.symbol or unit.name or "").strip()
        return float(convert_weight_fraction_value(measurement.average, token, "kg/kg"))
    return float(measurement.average)


def _invalidate_stream_scenarios(scenario_ids):
    """Block if any referenced scenario is running, otherwise mark all CHANGED."""
    unique_ids = sorted(set(scenario_ids))
    for scenario_id in unique_ids:
        if _evaluation_input_locked(scenario_id):
            raise BlockedRunningScenario
    for scenario_id in unique_ids:
        _invalidate_evaluation(scenario_id)


class InventoryFactor(NamedUserCreatedObject):
    """Curated, reusable factor in the inventory factor library."""

    symbol = models.CharField(
        max_length=28,
        blank=True,
        validators=[STREAM_SYMBOL_VALIDATOR],
        help_text="Default symbol when used in a stream factor chain.",
    )
    description = models.TextField(blank=True)
    value = models.FloatField()
    standard_deviation = models.FloatField(blank=True, null=True)
    unit = models.CharField(max_length=40, blank=True)
    material = models.ForeignKey(
        Material,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="inventory_factors",
    )
    region = models.ForeignKey(
        Region,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="inventory_factors",
    )
    source = models.ForeignKey(
        Source,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="inventory_factors",
    )
    source_note = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["name", "pk"]

    def save(self, *args, **kwargs):
        with transaction.atomic():
            return super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("inventoryfactor-detail", kwargs={"pk": self.pk})

    def __str__(self):
        return f"{self.name} ({self.value} {self.unit})".strip()


class FactorLookupTable(NamedUserCreatedObject):
    """Lookup table mapping feature attribute values (and optional time steps
    and components) to factor values.
    """

    description = models.TextField(blank=True)
    key_columns = models.JSONField(
        default=list,
        help_text="Ordered list of dataset column names forming the lookup key.",
    )
    unit = models.CharField(max_length=40, blank=True)
    temporal_distribution = models.ForeignKey(
        TemporalDistribution,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="factor_lookup_tables",
    )
    material = models.ForeignKey(
        Material,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="factor_lookup_tables",
    )
    source = models.ForeignKey(
        Source,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="factor_lookup_tables",
    )
    default_value = models.FloatField(blank=True, null=True)
    default_standard_deviation = models.FloatField(blank=True, null=True)

    class Meta:
        ordering = ["name", "pk"]

    def clean(self):
        super().clean()
        if not isinstance(self.key_columns, list) or not self.key_columns:
            raise ValidationError(
                {"key_columns": "Provide at least one key column name."}
            )
        for col in self.key_columns:
            if not isinstance(col, str) or not IDENTIFIER_PATTERN.match(col):
                raise ValidationError(
                    {"key_columns": f"Invalid key column name '{col}'."}
                )

    def save(self, *args, **kwargs):
        with transaction.atomic():
            return super().save(*args, **kwargs)

    def to_lookup_factor(self, symbol):
        key_cols = tuple(self.key_columns)
        entries = tuple(
            LookupEntrySpec(
                key=tuple((entry.key or {}).get(col) for col in key_cols),
                value=entry.value,
                standard_deviation=entry.standard_deviation,
                timestep=entry.timestep,
                component=entry.component,
            )
            for entry in self.entries.select_related("timestep", "component").all()
        )
        return LookupFactor(
            symbol=symbol,
            key_columns=key_cols,
            entries=entries,
            unit=self.unit or "",
            temporal_distribution=self.temporal_distribution,
            default_value=self.default_value,
            default_standard_deviation=self.default_standard_deviation,
        )

    def get_absolute_url(self):
        return reverse("factorlookuptable-detail", kwargs={"pk": self.pk})

    def __str__(self):
        return self.name


class FactorLookupEntry(models.Model):
    """One row of a FactorLookupTable."""

    table = models.ForeignKey(
        FactorLookupTable, on_delete=models.CASCADE, related_name="entries"
    )
    key = models.JSONField(
        default=dict,
        help_text="Mapping of key_column name to feature attribute value.",
    )
    timestep = models.ForeignKey(
        Timestep, on_delete=models.PROTECT, blank=True, null=True
    )
    component = models.ForeignKey(
        MaterialComponent, on_delete=models.PROTECT, blank=True, null=True
    )
    value = models.FloatField()
    standard_deviation = models.FloatField(blank=True, null=True)

    class Meta:
        ordering = ["pk"]

    def clean(self):
        super().clean()
        errors = {}
        if not isinstance(self.key, dict):
            errors["key"] = "Lookup key must be a JSON object."
        elif self.table_id:
            missing = [
                col for col in (self.table.key_columns or []) if col not in self.key
            ]
            if missing:
                errors["key"] = f"Missing key column(s): {', '.join(missing)}."
        if (
            self.timestep_id
            and self.table_id
            and self.table.temporal_distribution_id
            and self.timestep.distribution_id != self.table.temporal_distribution_id
        ):
            errors["timestep"] = (
                "Timestep must belong to the lookup table's temporal distribution."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.key} -> {self.value}"


class TemporalProfile(NamedUserCreatedObject):
    """Reusable distribution of annual production shares across timesteps."""

    description = models.TextField(blank=True)
    temporal_distribution = models.ForeignKey(
        TemporalDistribution,
        on_delete=models.PROTECT,
        related_name="temporal_profiles",
    )
    material = models.ForeignKey(
        Material,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="temporal_profiles",
    )
    source = models.ForeignKey(
        Source,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="temporal_profiles",
    )

    class Meta:
        ordering = ["name", "pk"]

    def save(self, *args, **kwargs):
        with transaction.atomic():
            return super().save(*args, **kwargs)

    def to_spec(self):
        return TemporalProfileSpec(
            distribution=self.temporal_distribution,
            shares=tuple(
                TemporalShareSpec(
                    timestep=share.timestep,
                    share=share.share,
                    standard_deviation=share.standard_deviation,
                )
                for share in self.shares.select_related("timestep").all()
            ),
        )

    def get_absolute_url(self):
        return reverse("temporalprofile-detail", kwargs={"pk": self.pk})

    def __str__(self):
        return self.name


class TemporalProfileShare(models.Model):
    """Share of annual production occurring in one timestep of a TemporalProfile."""

    profile = models.ForeignKey(
        TemporalProfile, on_delete=models.CASCADE, related_name="shares"
    )
    timestep = models.ForeignKey(Timestep, on_delete=models.PROTECT)
    share = models.FloatField()
    standard_deviation = models.FloatField(blank=True, null=True)

    class Meta:
        ordering = ["timestep_id", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["profile", "timestep"],
                name="unique_temporal_profile_timestep",
            )
        ]

    def clean(self):
        super().clean()
        errors = {}
        if (
            self.profile_id
            and self.timestep_id
            and self.timestep.distribution_id != self.profile.temporal_distribution_id
        ):
            errors["timestep"] = (
                "Timestep must belong to the profile's temporal distribution."
            )
        if isinstance(self.share, int | float) and not 0 <= self.share <= 1:
            errors["share"] = "Share must be between 0 and 1."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.timestep}: {self.share}"


class StreamTemplate(NamedUserCreatedObject):
    """Publishable, reusable stream definition without a catchment."""

    description = models.TextField(blank=True)
    mass_basis = models.CharField(
        max_length=12, choices=MassBasis.choices, default=MassBasis.UNSPECIFIED
    )
    material = models.ForeignKey(
        Material,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="stream_templates",
    )
    sample_series = models.ForeignKey(
        SampleSeries,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="stream_templates",
    )
    composition_group = models.ForeignKey(
        MaterialComponentGroup,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="stream_templates",
    )
    temporal_profile = models.ForeignKey(
        TemporalProfile,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="stream_templates",
    )
    base_kind = models.CharField(max_length=20, choices=BaseKind.choices)
    geodataset = models.ForeignKey(
        GeoDataset,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="stream_templates",
    )
    base_column = models.CharField(max_length=63, blank=True)
    base_value = models.FloatField(blank=True, null=True)
    base_standard_deviation = models.FloatField(blank=True, null=True)
    base_unit = models.CharField(max_length=40, blank=True)
    source = models.ForeignKey(
        Source,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="stream_templates",
    )

    class Meta:
        ordering = ["name", "pk"]

    def instantiate(
        self,
        scenario,
        *,
        material=None,
        geodataset=None,
        name=None,
        sample_series=None,
    ):
        """Create an InventoryStream on ``scenario`` copied from this template."""
        target_material = material or self.material
        if target_material is None:
            raise ValidationError("A material is required to instantiate a template.")
        with transaction.atomic():
            stream = InventoryStream.objects.create(
                scenario=scenario,
                material=target_material,
                mass_basis=self.mass_basis,
                sample_series=sample_series or self.sample_series,
                composition_group=self.composition_group,
                temporal_profile=self.temporal_profile,
                template=self,
                name=name if name is not None else self.name[:56],
                base_kind=self.base_kind,
                geodataset=geodataset if geodataset is not None else self.geodataset,
                base_column=self.base_column,
                base_value=self.base_value,
                base_standard_deviation=self.base_standard_deviation,
                base_unit=self.base_unit,
            )
            for factor in self.factors.all():
                StreamFactor.objects.create(
                    stream=stream,
                    symbol=factor.symbol,
                    origin=factor.origin,
                    value=factor.value,
                    standard_deviation=factor.standard_deviation,
                    unit=factor.unit,
                    source=factor.source,
                    bibliography_source=factor.bibliography_source,
                    library_factor=factor.library_factor,
                    material_property_value=factor.material_property_value,
                    component_measurement=factor.component_measurement,
                    feature_column=factor.feature_column,
                    lookup_table=factor.lookup_table,
                    order=factor.order,
                )
            for flt in self.filters.all():
                StreamFilter.objects.create(
                    stream=stream,
                    column=flt.column,
                    operator=flt.operator,
                    value=flt.value,
                )
        return stream

    def get_absolute_url(self):
        return reverse("streamtemplate-detail", kwargs={"pk": self.pk})

    def __str__(self):
        return self.name


class _FactorFieldsMixin(models.Model):
    """Shared factor fields for StreamFactor and StreamTemplateFactor."""

    symbol = models.CharField(max_length=28, validators=[STREAM_SYMBOL_VALIDATOR])
    origin = models.CharField(
        max_length=24,
        choices=FactorOrigin.choices,
        default=FactorOrigin.MANUAL,
    )
    value = models.FloatField(blank=True, null=True)
    standard_deviation = models.FloatField(blank=True, null=True)
    unit = models.CharField(max_length=40, blank=True)
    source = models.CharField(max_length=200, blank=True)
    bibliography_source = models.ForeignKey(
        Source, on_delete=models.SET_NULL, blank=True, null=True
    )
    library_factor = models.ForeignKey(
        InventoryFactor, on_delete=models.PROTECT, blank=True, null=True
    )
    material_property_value = models.ForeignKey(
        MaterialPropertyValue, on_delete=models.PROTECT, blank=True, null=True
    )
    component_measurement = models.ForeignKey(
        ComponentMeasurement, on_delete=models.PROTECT, blank=True, null=True
    )
    feature_column = models.CharField(max_length=63, blank=True)
    lookup_table = models.ForeignKey(
        FactorLookupTable, on_delete=models.PROTECT, blank=True, null=True
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        errors = {}
        if self.origin == FactorOrigin.MANUAL and self.value is None:
            errors["value"] = "Enter a numeric value for a manual factor."
        elif self.origin == FactorOrigin.LIBRARY and self.library_factor_id is None:
            errors["library_factor"] = "Select a factor from the library."
        elif (
            self.origin == FactorOrigin.MATERIAL_PROPERTY
            and self.material_property_value_id is None
        ):
            errors["material_property_value"] = "Select a material property value."
        elif (
            self.origin == FactorOrigin.COMPONENT_MEASUREMENT
            and self.component_measurement_id is None
        ):
            errors["component_measurement"] = "Select a component measurement."
        elif self.origin == FactorOrigin.FEATURE_COLUMN and not self.feature_column:
            errors["feature_column"] = "Specify the feature column name."
        elif self.origin == FactorOrigin.LOOKUP_TABLE and self.lookup_table_id is None:
            errors["lookup_table"] = "Select a lookup table."
        if errors:
            raise ValidationError(errors)

    def resolve_for_spec(self):
        """Return ``(kind, spec_object)`` where kind is 'scalar', 'column', or 'lookup'."""
        if self.origin == FactorOrigin.MANUAL:
            if self.value is None:
                raise ValidationError(
                    f"Manual factor '{self.symbol}' is missing a value."
                )
            return (
                "scalar",
                Term(self.symbol, self.value, self.standard_deviation, self.unit),
            )
        if self.origin == FactorOrigin.LIBRARY:
            if self.library_factor is None:
                raise ValidationError(
                    f"Library factor '{self.symbol}' has no linked InventoryFactor."
                )
            lib = self.library_factor
            return (
                "scalar",
                Term(self.symbol, lib.value, lib.standard_deviation, lib.unit),
            )
        if self.origin == FactorOrigin.MATERIAL_PROPERTY:
            if self.material_property_value is None:
                raise ValidationError(
                    f"Material property factor '{self.symbol}' has no linked value."
                )
            return (
                "scalar",
                _measurement_to_term(self.symbol, self.material_property_value),
            )
        if self.origin == FactorOrigin.COMPONENT_MEASUREMENT:
            if self.component_measurement is None:
                raise ValidationError(
                    f"Component measurement factor '{self.symbol}' has no linked measurement."
                )
            return (
                "scalar",
                _measurement_to_term(self.symbol, self.component_measurement),
            )
        if self.origin == FactorOrigin.FEATURE_COLUMN:
            if not self.feature_column:
                raise ValidationError(
                    f"Feature column factor '{self.symbol}' has no column name."
                )
            return (
                "column",
                ColumnFactor(self.symbol, self.feature_column, self.unit or ""),
            )
        if self.origin == FactorOrigin.LOOKUP_TABLE:
            if self.lookup_table is None:
                raise ValidationError(
                    f"Lookup factor '{self.symbol}' has no linked FactorLookupTable."
                )
            return ("lookup", self.lookup_table.to_lookup_factor(self.symbol))
        raise ValidationError(f"Unknown factor origin '{self.origin}'.")

    def display_summary(self):
        if self.origin == FactorOrigin.LIBRARY and self.library_factor_id:
            return f"{self.symbol} = {self.library_factor}"
        if (
            self.origin == FactorOrigin.MATERIAL_PROPERTY
            and self.material_property_value_id
        ):
            mpv = self.material_property_value
            return f"{self.symbol} = {mpv.average} ({mpv.property})"
        if (
            self.origin == FactorOrigin.COMPONENT_MEASUREMENT
            and self.component_measurement_id
        ):
            cm = self.component_measurement
            return f"{self.symbol} = {cm.average} ({cm.component})"
        if self.origin == FactorOrigin.FEATURE_COLUMN:
            return f"{self.symbol} = column:{self.feature_column} {self.unit}".strip()
        if self.origin == FactorOrigin.LOOKUP_TABLE and self.lookup_table_id:
            return f"{self.symbol} = lookup:{self.lookup_table.name}"
        return f"{self.symbol} = {self.value} {self.unit}".strip()


class StreamTemplateFactor(_FactorFieldsMixin):
    """A named factor term belonging to a StreamTemplate."""

    template = models.ForeignKey(
        StreamTemplate, on_delete=models.CASCADE, related_name="factors"
    )

    class Meta:
        ordering = ["order", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["template", "symbol"],
                name="unique_stream_template_factor_symbol",
            )
        ]

    def __str__(self):
        return self.display_summary()


class StreamTemplateFilter(models.Model):
    """A feature filter belonging to a StreamTemplate."""

    template = models.ForeignKey(
        StreamTemplate, on_delete=models.CASCADE, related_name="filters"
    )
    column = models.CharField(max_length=63)
    operator = models.CharField(
        max_length=3, choices=list(FILTER_OPERATORS.items()), default="eq"
    )
    value = models.CharField(max_length=255)

    class Meta:
        ordering = ["pk"]

    def __str__(self):
        return f"{self.column} {self.get_operator_display()} {self.value}"


class InventoryStream(ScenarioEvaluationInput):
    """The arising of one material in the catchment of a scenario.

    amount = base quantity x factor_1 x factor_2 x ...

    The definition is plain data: which quantity is measured in the catchment
    (or entered directly), which features count, and the named factors that
    convert it into a mass flow. See :mod:`inventories.evaluator`.
    """

    scenario = models.ForeignKey(
        Scenario, on_delete=models.CASCADE, related_name="streams"
    )
    material = models.ForeignKey(Material, on_delete=models.CASCADE)
    sample_series = models.ForeignKey(
        SampleSeries,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        help_text="Optional temporal profile and composition of the material.",
    )
    composition_group = models.ForeignKey(
        MaterialComponentGroup,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="inventory_streams",
        help_text="Optional component group from the sample series used to split production.",
    )
    temporal_profile = models.ForeignKey(
        TemporalProfile,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="streams",
        help_text="Optional temporal profile distributing annual production across timesteps.",
    )
    template = models.ForeignKey(
        StreamTemplate,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="streams",
        help_text="Optional stream template this stream was created from.",
    )
    name = models.CharField(max_length=56, blank=True)
    mass_basis = models.CharField(
        max_length=12, choices=MassBasis.choices, default=MassBasis.UNSPECIFIED
    )
    base_kind = models.CharField(max_length=20, choices=BaseKind.choices)
    geodataset = models.ForeignKey(
        GeoDataset, on_delete=models.CASCADE, blank=True, null=True
    )
    base_column = models.CharField(max_length=63, blank=True)
    base_value = models.FloatField(blank=True, null=True)
    base_standard_deviation = models.FloatField(blank=True, null=True)
    base_unit = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ["pk"]

    def evaluated_scenario_id(self):
        return self.scenario_id

    @property
    def label(self):
        return self.name or self.get_base_kind_display()

    def clean(self):
        super().clean()
        errors = {}
        if self.base_kind == BaseKind.DIRECT:
            if self.base_value is None:
                errors["base_value"] = "Enter the amount."
        elif self.geodataset_id is None:
            errors["geodataset"] = "This base quantity requires a geodataset."
        if self.base_kind == BaseKind.COLUMN_SUM and not self.base_column:
            errors["base_column"] = "Choose the column to sum."
        if errors:
            raise ValidationError(errors)

    def _composition_spec(self):
        if self.sample_series_id is None or self.composition_group_id is None:
            return None
        qs = ComponentMeasurement.objects.filter(
            sample__series_id=self.sample_series_id,
            group_id=self.composition_group_id,
        ).select_related("sample__timestep__distribution", "component", "unit")
        measurements = []
        for m in qs:
            ts = m.sample.timestep if m.sample_id else None
            dist = ts.distribution if ts else None
            measurements.append(
                CompositionMeasurementSpec(
                    component=m.component,
                    fraction=measurement_fraction(m),
                    timestep=ts,
                    distribution_id=dist.id if dist else None,
                    distribution_name=dist.name if dist else "",
                )
            )
        if not measurements:
            return None
        return CompositionSpec(measurements=tuple(measurements))

    def spec(self):
        """The stored definition as input of the evaluator."""
        base = None
        if self.base_kind == BaseKind.DIRECT and self.base_value is not None:
            base = Term(
                "amount",
                self.base_value,
                self.base_standard_deviation,
                self.base_unit,
            )
        scalar_factors = []
        column_factors = []
        lookup_factors = []
        for factor in self.factors.select_related(
            "library_factor",
            "material_property_value__unit",
            "component_measurement__unit",
            "lookup_table__temporal_distribution",
        ).all():
            kind, obj = factor.resolve_for_spec()
            if kind == "scalar":
                scalar_factors.append(obj)
            elif kind == "column":
                column_factors.append(obj)
            elif kind == "lookup":
                lookup_factors.append(obj)

        temporal_profile_spec = (
            self.temporal_profile.to_spec() if self.temporal_profile_id else None
        )
        return StreamSpec(
            base_kind=self.base_kind,
            geodataset=self.geodataset,
            base_column=self.base_column,
            base_unit=self.base_unit,
            base=base,
            filters=tuple(
                Condition(f.column, f.operator, f.value) for f in self.filters.all()
            ),
            factors=tuple(scalar_factors),
            column_factors=tuple(column_factors),
            lookup_factors=tuple(lookup_factors),
            temporal_profile=temporal_profile_spec,
            composition=self._composition_spec(),
            material=self.material,
        )

    def save_as_template(self, owner, name=None, description=""):
        """Create a StreamTemplate capturing this stream's reusable definition."""
        with transaction.atomic():
            template = StreamTemplate.objects.create(
                owner=owner,
                name=name or self.label,
                description=description,
                material=self.material,
                mass_basis=self.mass_basis,
                sample_series=self.sample_series,
                composition_group=self.composition_group,
                temporal_profile=self.temporal_profile,
                base_kind=self.base_kind,
                geodataset=self.geodataset,
                base_column=self.base_column,
                base_value=self.base_value,
                base_standard_deviation=self.base_standard_deviation,
                base_unit=self.base_unit,
            )
            for factor in self.factors.all():
                StreamTemplateFactor.objects.create(
                    template=template,
                    symbol=factor.symbol,
                    origin=factor.origin,
                    value=factor.value,
                    standard_deviation=factor.standard_deviation,
                    unit=factor.unit,
                    source=factor.source,
                    bibliography_source=factor.bibliography_source,
                    library_factor=factor.library_factor,
                    material_property_value=factor.material_property_value,
                    component_measurement=factor.component_measurement,
                    feature_column=factor.feature_column,
                    lookup_table=factor.lookup_table,
                    order=factor.order,
                )
            for flt in self.filters.all():
                StreamTemplateFilter.objects.create(
                    template=template,
                    column=flt.column,
                    operator=flt.operator,
                    value=flt.value,
                )
        return template

    def evaluate(self):
        geom = self.scenario.catchment.geom
        if geom is None or geom.empty:
            raise ValueError("A catchment boundary is required for evaluation.")
        spec = self.spec()
        validate_units(spec)
        return evaluate_stream_spec(spec, geom.transform(4326, clone=True))

    def __str__(self):
        return f"{self.label} ({self.material})"


class StreamFactor(_FactorFieldsMixin, ScenarioEvaluationInput):
    """A named term of the factor chain of a stream."""

    stream = models.ForeignKey(
        InventoryStream, on_delete=models.CASCADE, related_name="factors"
    )

    class Meta:
        ordering = ["order", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["stream", "symbol"], name="unique_stream_factor_symbol"
            )
        ]

    def evaluated_scenario_id(self):
        return self.stream.scenario_id

    def __str__(self):
        return self.display_summary()


class StreamFilter(ScenarioEvaluationInput):
    """Restricts the features of the stream's geodataset by one column."""

    stream = models.ForeignKey(
        InventoryStream, on_delete=models.CASCADE, related_name="filters"
    )
    column = models.CharField(max_length=63)
    operator = models.CharField(
        max_length=3, choices=list(FILTER_OPERATORS.items()), default="eq"
    )
    value = models.CharField(max_length=255)

    class Meta:
        ordering = ["pk"]

    def evaluated_scenario_id(self):
        return self.stream.scenario_id

    def __str__(self):
        return f"{self.column} {self.get_operator_display()} {self.value}"


def _deleted_input_scenario_id(instance):
    """Scenario of a deleted input, or None when it is deleted along with it."""
    try:
        scenario_id = instance.evaluated_scenario_id()
    except InventoryStream.DoesNotExist:
        return None
    if Scenario.objects.filter(pk=scenario_id).exists():
        return scenario_id
    return None


def block_input_delete_while_active(sender, instance, **kwargs):
    scenario_id = _deleted_input_scenario_id(instance)
    if scenario_id is not None and _evaluation_input_locked(scenario_id):
        raise BlockedRunningScenario


def invalidate_after_input_delete(sender, instance, **kwargs):
    scenario_id = _deleted_input_scenario_id(instance)
    if scenario_id is not None:
        _invalidate_evaluation(scenario_id)


for _input_model in (InventoryStream, StreamFactor, StreamFilter):
    pre_delete.connect(block_input_delete_while_active, sender=_input_model)
    post_delete.connect(invalidate_after_input_delete, sender=_input_model)


@receiver(post_save, sender=InventoryFactor)
def propagate_library_factor_change(sender, instance, created, **kwargs):
    if not created:
        scenario_ids = InventoryStream.objects.filter(
            factors__library_factor=instance
        ).values_list("scenario_id", flat=True)
        _invalidate_stream_scenarios(scenario_ids)


@receiver(post_save, sender=FactorLookupTable)
def propagate_lookup_table_change(sender, instance, created, **kwargs):
    if not created:
        scenario_ids = InventoryStream.objects.filter(
            factors__lookup_table=instance
        ).values_list("scenario_id", flat=True)
        _invalidate_stream_scenarios(scenario_ids)


@receiver(post_save, sender=FactorLookupEntry)
def propagate_lookup_entry_change(sender, instance, **kwargs):
    scenario_ids = InventoryStream.objects.filter(
        factors__lookup_table_id=instance.table_id
    ).values_list("scenario_id", flat=True)
    _invalidate_stream_scenarios(scenario_ids)


@receiver(post_delete, sender=FactorLookupEntry)
def propagate_lookup_entry_delete(sender, instance, **kwargs):
    scenario_ids = InventoryStream.objects.filter(
        factors__lookup_table_id=instance.table_id
    ).values_list("scenario_id", flat=True)
    _invalidate_stream_scenarios(scenario_ids)


@receiver(post_save, sender=TemporalProfile)
def propagate_temporal_profile_change(sender, instance, created, **kwargs):
    if not created:
        scenario_ids = InventoryStream.objects.filter(
            temporal_profile=instance
        ).values_list("scenario_id", flat=True)
        _invalidate_stream_scenarios(scenario_ids)


@receiver(post_save, sender=TemporalProfileShare)
def propagate_temporal_profile_share_change(sender, instance, **kwargs):
    scenario_ids = InventoryStream.objects.filter(
        temporal_profile_id=instance.profile_id
    ).values_list("scenario_id", flat=True)
    _invalidate_stream_scenarios(scenario_ids)


@receiver(post_delete, sender=TemporalProfileShare)
def propagate_temporal_profile_share_delete(sender, instance, **kwargs):
    scenario_ids = InventoryStream.objects.filter(
        temporal_profile_id=instance.profile_id
    ).values_list("scenario_id", flat=True)
    _invalidate_stream_scenarios(scenario_ids)


def _component_measurement_scenario_ids(instance):
    q = models.Q(factors__component_measurement_id=instance.pk)
    if instance.sample_id and instance.group_id:
        series_id = getattr(instance.sample, "series_id", None)
        if series_id is not None:
            q |= models.Q(
                sample_series_id=series_id, composition_group_id=instance.group_id
            )
    return InventoryStream.objects.filter(q).values_list("scenario_id", flat=True)


@receiver(post_save, sender=ComponentMeasurement)
def propagate_component_measurement_change(sender, instance, **kwargs):
    _invalidate_stream_scenarios(_component_measurement_scenario_ids(instance))


@receiver(post_delete, sender=ComponentMeasurement)
def propagate_component_measurement_delete(sender, instance, **kwargs):
    _invalidate_stream_scenarios(_component_measurement_scenario_ids(instance))


@receiver(post_save, sender=MaterialPropertyValue)
def propagate_material_property_value_change(sender, instance, created, **kwargs):
    if not created:
        scenario_ids = InventoryStream.objects.filter(
            factors__material_property_value=instance
        ).values_list("scenario_id", flat=True)
        _invalidate_stream_scenarios(scenario_ids)


class RunningTask(models.Model):
    scenario = models.ForeignKey(Scenario, on_delete=models.CASCADE)
    algorithm = models.ForeignKey(
        InventoryAlgorithm, on_delete=models.PROTECT, null=True
    )
    stream = models.ForeignKey(
        InventoryStream, on_delete=models.CASCADE, null=True, blank=True
    )
    uuid = models.UUIDField(primary_key=False)
    run_id = models.UUIDField(null=True, blank=True, db_index=True)


def is_current_inventory_run(scenario_status, run_id):
    """True only when `run_id` parses to the status's non-null current UUID."""
    if scenario_status.run_id is None or run_id is None:
        return False
    try:
        return scenario_status.run_id == uuid.UUID(str(run_id))
    except (AttributeError, TypeError, ValueError):
        return False


def is_backend_task_active(task_uuid):
    """True while the result backend reports a non-terminal state.

    PENDING/STARTED/RETRY and unknown results all count as active; only
    READY_STATES are settled.
    """
    return AsyncResult(str(task_uuid)).state not in READY_STATES


@contextmanager
def locked_scenario_evaluation(scenario_id):
    """Lock scenario -> status -> ordered running tasks; yield None if gone."""
    with transaction.atomic():
        scenario = Scenario.objects.select_for_update().filter(pk=scenario_id).first()
        if scenario is None:
            yield None
            return
        scenario_status = (
            ScenarioStatus.objects.select_for_update()
            .filter(scenario_id=scenario_id)
            .first()
        )
        if scenario_status is None:
            yield None
            return
        running_tasks = list(
            RunningTask.objects.select_for_update()
            .filter(scenario_id=scenario_id)
            .order_by("pk")
        )
        yield scenario, scenario_status, running_tasks


def _evaluation_input_locked(scenario_id):
    """True when active or pending evaluation work blocks input changes.

    A pending RUNNING claim without task rows, any non-READY row, or a
    missing status row for an existing scenario all fail closed. A quiescent
    stale RUNNING (every row READY) is still allowed so the invalidation can
    recover it.
    """
    with locked_scenario_evaluation(scenario_id) as locked:
        if locked is None:
            return True
        _, scenario_status, running_tasks = locked
        if (
            scenario_status.status == ScenarioStatus.Status.RUNNING
            and not running_tasks
        ):
            return True
        return any(is_backend_task_active(task.uuid) for task in running_tasks)


def _invalidate_evaluation(scenario_id):
    """Quiescent input change: clear settled markers/staging, mark CHANGED.

    Returns the locked status for the caller to cache, or None when the
    scenario/status row is gone.
    """
    with locked_scenario_evaluation(scenario_id) as locked:
        if locked is None:
            return
        scenario, scenario_status, running_tasks = locked
        RunningTask.objects.filter(id__in=[task.id for task in running_tasks]).delete()
        scenario.layer_set(manager="all_objects").filter(staged=True).delete()
        scenario.scenariostatus = scenario_status
        scenario.set_status(ScenarioStatus.Status.CHANGED)
        return scenario_status


@receiver(pre_delete, sender=ScenarioInventoryConfiguration)
def block_config_delete_while_active(sender, instance, **kwargs):
    """Config deletes block while that scenario has active evaluation work."""
    if Scenario.objects.filter(pk=instance.scenario_id).exists() and (
        _evaluation_input_locked(instance.scenario_id)
    ):
        raise BlockedRunningScenario


@receiver(post_delete, sender=ScenarioInventoryConfiguration)
def invalidate_after_config_delete(sender, instance, **kwargs):
    """Inside the caller's transaction, clear settled markers/staging + CHANGED."""
    if Scenario.objects.filter(pk=instance.scenario_id).exists():
        _invalidate_evaluation(instance.scenario_id)
