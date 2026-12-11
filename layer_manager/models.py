import django.contrib.gis.db.models as gis_models
from django.apps import apps
from django.db import connection, models
from django.urls import reverse

from distributions.models import TemporalDistribution, Timestep
from inventories.models import (
    InventoryAlgorithm,
    InventoryStream,
    Scenario,
    is_current_inventory_run,
)
from materials.models import Material, MaterialComponent, SampleSeries

from .exceptions import InvalidGeometryType, NoFeaturesProvided, TableAlreadyExists


class LayerField(models.Model):
    """
    Holds all field definitions of GIS layers. Used to recreate a dynamically created model in case it is lost from
    the apps registry.
    """

    field_name = models.CharField(max_length=63)
    data_type = models.CharField(max_length=10)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["field_name", "data_type"],
                name="unique_layer_field_name_data_type",
            )
        ]

    def data_type_object(self):
        if self.data_type == "float":
            return models.FloatField()
        elif self.data_type == "int":
            return models.IntegerField()

    @staticmethod
    def model_field_type(data_type: str):
        if data_type == "float":
            return models.FloatField(blank=True, null=True)
        elif data_type == "int":
            return models.IntegerField(blank=True, null=True)
        elif data_type == "str":
            return models.CharField(blank=True, null=True, max_length=200)


ALTERNATE_TABLE_SUFFIX = "_alt"


class LayerManager(models.Manager):
    """Default manager; staged layers of unfinished runs are hidden."""

    include_staged = False

    supported_geometry_types = [
        "Point",
        "MultiPoint",
        "LineString",
        "MultiLineString",
        "Polygon",
        "MultiPolygon",
    ]

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.include_staged:
            return queryset
        return queryset.filter(staged=False)

    def _staged_table_name(self, table_name):
        """Returns the name not used by the live layer, so both tables can coexist."""
        alternate_name = table_name + ALTERNATE_TABLE_SUFFIX
        if self.model.objects.filter(table_name=table_name).exists():
            return alternate_name
        return table_name

    def create_or_replace(self, staged=False, **kwargs):
        """Creates or refills the result layer of a scenario, algorithm and feedstock.

        With ``staged=True`` the result is written to a hidden staged layer that
        replaces the live layer only when :meth:`Layer.publish` is called.
        Empty feature lists require an explicit ``geom_type`` in the results.
        """
        results = kwargs.pop("results")

        if "features" not in results or (
            not results["features"] and "geom_type" not in results
        ):
            raise NoFeaturesProvided(results)
        else:
            features = results["features"]
            fields = {}
            # The data types of the fields are detected from their content. Any column that has only null values
            # will be omitted completely
            if features:
                fields_with_unknown_datatype = list(features[0].keys())
                for feature in features:
                    if not fields_with_unknown_datatype:
                        break
                    for key, value in feature.items():
                        if feature[key] and key in fields_with_unknown_datatype:
                            fields[key] = type(value).__name__
                            fields_with_unknown_datatype.remove(key)

            # At this point there might be fields left out because there were only null values from which the
            # data type could be detected. They should be omitted but this information should be logged
            # TODO: add omitted columns info to log

            kwargs["geom_type"] = fields.pop("geom", results.get("geom_type"))
            if kwargs["geom_type"] not in self.supported_geometry_types:
                raise InvalidGeometryType(kwargs["geom_type"])

            if kwargs.get("stream") is not None:
                kwargs["table_name"] = (
                    f"result_of_scenario_{kwargs['scenario'].id}"
                    f"_stream_{kwargs['stream'].id}"
                )
            else:
                kwargs["table_name"] = (
                    "result_of_scenario_"
                    + str(kwargs["scenario"].id)
                    + "_algorithm_"
                    + str(kwargs["algorithm"].id)
                    + "_feedstock_"
                    + str(kwargs["feedstock"].id)
                )
            if staged:
                kwargs["table_name"] = self._staged_table_name(kwargs["table_name"])
            kwargs["staged"] = staged

            layers = self.model.all_objects
            layer, created = layers.get_or_create(
                table_name=kwargs["table_name"], defaults=kwargs
            )

            if created:
                layer.add_layer_fields(fields)
                feature_collection = layer.update_or_create_feature_collection()
                layer.create_feature_table()
            else:
                if layer.is_defined_by(fields=fields, **kwargs):
                    feature_collection = layer.get_feature_collection()
                    feature_collection.objects.all().delete()
                else:
                    layer.delete()
                    layer = layers.create(**kwargs)
                    layer.add_layer_fields(fields)
                    feature_collection = layer.update_or_create_feature_collection()
                    layer.create_feature_table()

                layer.delete_aggregated_values()

            for feature in features:
                feature_collection.objects.create(**feature)

        if "aggregated_values" in results:
            layer.add_aggregated_values(results["aggregated_values"])
        if "aggregated_distributions" in results:
            layer.add_aggregated_distributions(results["aggregated_distributions"])

        return layer, feature_collection


class AllLayersManager(LayerManager):
    include_staged = True


class Layer(models.Model):
    """
    Registry of all created layers. This main model holds all meta information about each layer. When a new layer record
    is created, another custom model named "features collection" is automatically generated, preserving the original
    shape of the gis source dataset as much as required. The feature collection can be used to manage the actual
    features of the layer. It will create a separate database table with the name given in "table_name" to store the
    features.
    """

    name = models.CharField(max_length=56)
    geom_type = models.CharField(max_length=20)
    table_name = models.CharField(max_length=200)
    scenario = models.ForeignKey(Scenario, on_delete=models.CASCADE)
    feedstock = models.ForeignKey(Material, on_delete=models.CASCADE)
    sample_series = models.ForeignKey(
        SampleSeries, on_delete=models.SET_NULL, blank=True, null=True
    )
    algorithm = models.ForeignKey(
        InventoryAlgorithm, on_delete=models.PROTECT, blank=True, null=True
    )
    stream = models.ForeignKey(
        InventoryStream, on_delete=models.SET_NULL, blank=True, null=True
    )
    layer_fields = models.ManyToManyField(LayerField)
    staged = models.BooleanField(default=False)
    run_id = models.UUIDField(null=True, blank=True, db_index=True)

    objects = LayerManager()
    all_objects = AllLayersManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["table_name"], name="unique table_name")
        ]

    def add_aggregated_values(self, aggregates: []):
        for aggregate in aggregates:
            LayerAggregatedValue.objects.create(
                name=aggregate["name"],
                value=aggregate["value"],
                unit=aggregate["unit"],
                layer=self,
            )

    def add_aggregated_distributions(self, distributions):
        for distribution in distributions:
            dist = TemporalDistribution.objects.get(id=distribution["distribution"])
            aggdist = LayerAggregatedDistribution.objects.create(
                name=distribution["name"], distribution=dist, layer=self
            )

            for dset in distribution["sets"]:
                distset = DistributionSet.objects.create(
                    aggregated_distribution=aggdist, timestep_id=dset["timestep"]
                )
                for share in dset["shares"]:
                    DistributionShare.objects.create(
                        component_id=share["component"],
                        average=share["average"],
                        standard_deviation=0.0,  # TODO
                        distribution_set=distset,
                    )

    def add_layer_fields(self, fields: dict):
        for field_name, data_type in fields.items():
            field, created = LayerField.objects.get_or_create(
                field_name=field_name, data_type=data_type
            )
            self.layer_fields.add(field)

    def as_dict(self):
        return {
            "name": self.name,
            "geom_type": self.geom_type,
            "table_name": self.table_name,
            "scenario": self.scenario,
            "feedstock": self.feedstock,
            "inventory_algorithm": self.algorithm,
            "layer_fields": list(self.layer_fields.all()),
            "aggregated_results": [
                {
                    "name": aggregate.name,
                    "value": int(aggregate.value),
                    "unit": aggregate.unit,
                }
                for aggregate in self.layeraggregatedvalue_set.all()
            ],
        }

    def update_or_create_feature_collection(self):
        """
        Dynamically creates model connected to this layer instance that is used to handle its features and store them
        in a separate custom database table.
        """

        # Empty app registry from any previous version of this model
        model_name = self.table_name
        if model_name in apps.all_models["layer_manager"]:
            del apps.all_models["layer_manager"][model_name]

        attrs = {
            "__module__": "layer_manager.models",
            "geom": getattr(gis_models, self.geom_type + "Field")(srid=4326),
        }

        # Add all custom columns to model
        for field in self.layer_fields.all():
            attrs[field.field_name] = LayerField.model_field_type(field.data_type)

        # Create model class and assign table_name
        model = type(model_name, (models.Model,), attrs)
        model._meta.layer = self
        model._meta.db_table = self.table_name

        return model

    def create_feature_table(self):
        """
        Creates a new table with all given fields from a model
        :return:
        """

        feature_collection = self.get_feature_collection()

        # Check if any table of the name already exists
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT to_regclass('{feature_collection._meta.db_table}')")
            if cursor.fetchone()[0]:
                raise TableAlreadyExists

        # After cleanup, now create the new version of the result table
        with connection.schema_editor() as schema_editor:
            schema_editor.create_model(feature_collection)

    def feature_table_url(self):
        return reverse(
            "scenario-result-layer-map",
            kwargs={"pk": self.scenario_id, "layer_pk": self.pk},
        )

    @property
    def method_label(self):
        """How the layer was produced: its algorithm or its stream."""
        if self.algorithm_id is not None:
            return self.algorithm.name
        return self.stream.label if self.stream_id is not None else self.name

    @property
    def geodataset(self):
        source = self.algorithm if self.algorithm_id is not None else self.stream
        return getattr(source, "geodataset", None)

    @property
    def source_label(self):
        geodataset = self.geodataset
        return geodataset.name if geodataset is not None else self.method_label

    def delete(self, **kwargs):
        self.delete_feature_table()
        del apps.all_models["layer_manager"][self.table_name]
        super().delete()

    def delete_feature_table(self):
        """
        Deletes a table from a given model
        :return:
        """
        feature_collection = self.get_feature_collection()

        with connection.cursor() as cursor:
            cursor.execute(f"SELECT to_regclass('{feature_collection._meta.db_table}')")
            if cursor.fetchone()[0] is None:
                return

        with connection.schema_editor() as schema_editor:
            schema_editor.delete_model(feature_collection)

    def publish(self):
        """Replaces the live layer of the same stream, or of the same
        scenario, algorithm and feedstock."""
        if self.algorithm_id is None:
            replaced = {"stream_id": self.stream_id}
        else:
            replaced = {
                "algorithm_id": self.algorithm_id,
                "feedstock_id": self.feedstock_id,
            }
        for layer in Layer.objects.filter(
            scenario_id=self.scenario_id, **replaced
        ).exclude(pk=self.pk):
            layer.delete()
        self.staged = False
        self.save(update_fields=["staged"])

    def delete_aggregated_values(self):
        LayerAggregatedValue.objects.filter(layer=self).delete()

    def get_feature_collection(self):
        """
        Returns the feature collection model that is used to manage the features connected to this layer.
        """

        # If the model is already registered, return original model
        if self.table_name in apps.all_models["layer_manager"]:
            return apps.all_models["layer_manager"][self.table_name]
        else:
            return self.update_or_create_feature_collection()

    def is_defined_by(self, **kwargs):
        fields = {
            field.field_name: field.data_type for field in self.layer_fields.all()
        }

        comparisons = [
            self.table_name == kwargs["table_name"],
            self.geom_type == kwargs["geom_type"],
            self.scenario == kwargs["scenario"],
            self.algorithm == kwargs.get("algorithm"),
            self.stream == kwargs.get("stream"),
            fields == kwargs["fields"],
            (self.run_id is None and kwargs.get("run_id") is None)
            or is_current_inventory_run(self, kwargs.get("run_id")),
        ]
        return all(comparisons)


class LayerAggregatedValue(models.Model):
    """
    Class to hold all aggregated results from a result layer
    """

    name = models.CharField(max_length=63)
    value = models.FloatField()
    unit = models.CharField(max_length=40, blank=True, null=True, default="")
    layer = models.ForeignKey(Layer, on_delete=models.CASCADE)


DISTRIBUTION_TYPES = (
    ("seasonal", "seasonal"),  # Assumes array with length 12 for each month of the year
)


class LayerAggregatedDistribution(models.Model):
    """
    Holds desired aggregated distributions for a layer. Intended for seasonal distributions broken down to feedstock
    components but any other distribution works as well.
    """

    name = models.CharField(max_length=255, null=True)
    type = models.CharField(max_length=255, choices=DISTRIBUTION_TYPES, null=True)
    distribution = models.ForeignKey(
        TemporalDistribution, on_delete=models.CASCADE, null=True
    )
    layer = models.ForeignKey(Layer, on_delete=models.CASCADE, null=True)

    @property
    def shares(self):
        return DistributionShare.objects.filter(
            distribution_set__aggregated_distribution=self
        )

    @property
    def components(self):
        return MaterialComponent.objects.filter(
            id__in=[
                share["component"]
                for share in self.shares.values("component").distinct()
                if share["component"] is not None
            ]
        )

    @property
    def serialized(self):
        dist = []
        for component in self.components:
            component_dist = {"label": component.name, "data": {}, "unit": "Mg/a"}
            for timestep in self.distribution.timestep_set.all():
                try:
                    share = self.shares.get(
                        component=component, distribution_set__timestep=timestep
                    )
                    component_dist["data"][timestep.name] = share.average
                except DistributionShare.DoesNotExist:
                    pass
            dist.append(component_dist)
        if self.shares.filter(component__isnull=True).exists():
            label = (
                self.layer.feedstock.name
                if self.layer and self.layer.feedstock
                else "Total"
            )
            unsplit_dist = {"label": label, "data": {}, "unit": "Mg/a"}
            for timestep in self.distribution.timestep_set.all():
                try:
                    share = self.shares.get(
                        component__isnull=True, distribution_set__timestep=timestep
                    )
                    unsplit_dist["data"][timestep.name] = share.average
                except DistributionShare.DoesNotExist:
                    unsplit_dist["data"][timestep.name] = 0.0
            dist.append(unsplit_dist)
        return dist


class DistributionSet(models.Model):
    timestep = models.ForeignKey(Timestep, on_delete=models.CASCADE, null=True)
    aggregated_distribution = models.ForeignKey(
        LayerAggregatedDistribution, on_delete=models.CASCADE, null=True
    )


class DistributionShare(models.Model):
    distribution_set = models.ForeignKey(DistributionSet, on_delete=models.CASCADE)
    component = models.ForeignKey(
        MaterialComponent, on_delete=models.CASCADE, null=True
    )
    average = models.FloatField()
    standard_deviation = models.DecimalField(decimal_places=2, max_digits=5)
