from django import forms
from django.forms import HiddenInput
from django.utils.html import escape
from django.utils.text import capfirst
from django_tomselect.forms import TomSelectConfig, TomSelectModelChoiceField
from django_tomselect.widgets import TomSelectModelWidget

from bibliography.models import Source
from distributions.models import TemporalDistribution
from maps.models import GeoDataset, Region
from maps.views import CatchmentAutocompleteView
from materials.models import Material, SampleSeries
from utils.forms import (
    ModalModelFormMixin,
    SimpleModelForm,
    UserCreatedObjectFormMixin,
)

from .models import (
    FactorLookupTable,
    InventoryFactor,
    Scenario,
    ScenarioInventoryConfiguration,
    StreamTemplate,
    TemporalProfile,
)


class SeasonalDistributionModelForm(SimpleModelForm):
    class Meta:
        model = TemporalDistribution
        fields = ()


def _scenario_formfield(field, **kwargs):
    link = Scenario.project_links.get(field.name)
    if link is None:
        return field.formfield(**kwargs)
    return TomSelectModelChoiceField(
        config=TomSelectConfig(url=link.autocomplete_url, label_field="name"),
        label=capfirst(field.verbose_name),
        required=False,
    )


class ScenarioModelForm(SimpleModelForm):
    region = TomSelectModelChoiceField(
        config=TomSelectConfig(
            url="region-autocomplete",
            label_field="display_name",
        ),
        label="Region",
    )
    catchment = TomSelectModelChoiceField(
        config=TomSelectConfig(
            url="catchment-autocomplete",
            filter_by=("region", CatchmentAutocompleteView.IN_REGION_LOOKUP),
            label_field="name",
        ),
        label="Catchment",
        required=False,
    )

    class Meta:
        model = Scenario
        fields = ["name", "description", "region", "catchment", *Scenario.project_links]
        formfield_callback = _scenario_formfield


class ScenarioModalModelForm(ModalModelFormMixin, ScenarioModelForm):
    pass


class InitialInstanceTomSelectModelWidget(TomSelectModelWidget):
    """Keeps a known initial instance selected when the dependent autocomplete
    source cannot resolve it without the client-side filter values."""

    initial_instance = None

    def get_context(self, name, value, attrs=None):
        context = super().get_context(name, value, attrs)
        instance = self.initial_instance
        if (
            instance is not None
            and not context["widget"]["selected_options"]
            and str(value) == str(instance.pk)
        ):
            label = getattr(instance, self.label_field or "name", str(instance))
            context["widget"]["selected_options"] = [
                {"value": str(instance.pk), "label": escape(str(label))}
            ]
        return context


class InitialInstanceTomSelectModelChoiceField(TomSelectModelChoiceField):
    widget_class = InitialInstanceTomSelectModelWidget


class ScenarioInventoryConfigurationForm(UserCreatedObjectFormMixin, SimpleModelForm):
    feedstock = TomSelectModelChoiceField(
        config=TomSelectConfig(
            url="material-autocomplete",
            label_field="name",
        ),
        label="Feedstock",
    )
    sample_series = TomSelectModelChoiceField(
        config=TomSelectConfig(
            url="sampleseries-autocomplete",
            label_field="name",
            filter_by=(
                "feedstock",
                "material_id",
            ),
        ),
        label="Temporal profile (optional)",
        help_text=(
            "Sample series used as the seasonal profile of this feedstock. "
            "Only needed for algorithms that distribute production over time."
        ),
        required=False,
    )
    geodataset = InitialInstanceTomSelectModelChoiceField(
        config=TomSelectConfig(
            url="scenario-geodataset-autocomplete",
            label_field="name",
            # No dependency on the feedstock field: an empty dependent field
            # would keep the select from loading any dataset.
            exclude_by=(
                "scenario",
                "scenario_id",
            ),
            minimum_query_length=0,
            preload="focus",
        ),
        label="Geodataset",
    )
    inventory_algorithm = InitialInstanceTomSelectModelChoiceField(
        config=TomSelectConfig(
            url="scenario-inventoryalgorithm-autocomplete",
            label_field="name",
            filter_by=(
                "geodataset",
                "geodataset_id",
            ),
            exclude_by=(
                "feedstock",
                "feedstock_id",
            ),
            minimum_query_length=0,
            preload="focus",
        ),
        label="Inventory algorithm",
    )

    class Meta:
        model = ScenarioInventoryConfiguration
        fields = (
            "scenario",
            "feedstock",
            "sample_series",
            "geodataset",
            "inventory_algorithm",
            "inventory_parameter",
            "inventory_value",
        )


class ScenarioInventoryConfigurationAddForm(ScenarioInventoryConfigurationForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["inventory_parameter"]
        del self.fields["inventory_value"]
        # The add form offers generic functions (geometry-driven) plus
        # registered algorithms via a JS-rendered `algorithm_choice` select,
        # not a model-bound TomSelect.
        del self.fields["inventory_algorithm"]
        initial = kwargs.get("initial")
        self.fields["scenario"].queryset = Scenario.objects.all()
        self.fields["scenario"].initial = initial.get("scenario")
        self.fields["scenario"].widget = HiddenInput()
        self.fields["feedstock"].queryset = initial.get("feedstocks")
        self.fields["geodataset"].queryset = GeoDataset.objects.none()
        # Dataset-first flow: geodataset drives the function options.
        self.fields["feedstock"] = self.fields.pop("feedstock")


class ScenarioInventoryConfigurationUpdateForm(ScenarioInventoryConfigurationForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["inventory_parameter"]
        del self.fields["inventory_value"]
        initial = kwargs.get("initial")
        scenario = initial.get("scenario")
        feedstock = initial.get("feedstock")
        geodataset = initial.get("geodataset")
        algorithm = initial.get("inventory_algorithm")
        self.fields["scenario"].queryset = Scenario.objects.all()
        self.fields["scenario"].initial = scenario
        self.fields["scenario"].widget = HiddenInput()
        self.fields["feedstock"].queryset = scenario.available_feedstocks()
        self.fields["feedstock"].initial = feedstock
        self.fields["sample_series"].queryset = SampleSeries.objects.filter(
            material=feedstock
        )
        self.fields["sample_series"].initial = initial.get("sample_series")
        self.fields["geodataset"].queryset = scenario.available_geodatasets(
            feedstock=feedstock
        )
        method_field = self.fields["inventory_algorithm"]
        methods = scenario.available_inventory_algorithms(
            feedstock=feedstock, geodataset=geodataset
        )
        method_field.queryset = methods
        if methods.contains(algorithm):
            method_field.widget.initial_instance = algorithm
        else:
            self.initial["inventory_algorithm"] = None
            self.initial["parameters"] = []
            method_field.help_text = (
                "The saved inventory method is unavailable. "
                "Choose a replacement to save changes."
            )
            if not methods.exists():
                self.initial["geodataset"] = None
        self.fields["geodataset"].widget.initial_instance = self.initial["geodataset"]


class InventoryFactorForm(UserCreatedObjectFormMixin, SimpleModelForm):
    class Meta:
        model = InventoryFactor
        fields = [
            "name",
            "symbol",
            "value",
            "standard_deviation",
            "unit",
            "material",
            "region",
            "source",
            "source_note",
            "description",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.order_by("name")
        self.fields["region"].queryset = Region.objects.order_by("name")
        self.fields["source"].queryset = Source.objects.order_by("title")


class FactorLookupTableForm(UserCreatedObjectFormMixin, SimpleModelForm):
    key_columns = forms.CharField(
        label="Key columns",
        help_text="Comma-separated feature column names (e.g. genus or culture_1, growth_period).",
    )

    class Meta:
        model = FactorLookupTable
        fields = [
            "name",
            "key_columns",
            "unit",
            "temporal_distribution",
            "default_value",
            "default_standard_deviation",
            "material",
            "source",
            "description",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.order_by("name")
        self.fields["source"].queryset = Source.objects.order_by("title")
        if (
            self.instance
            and self.instance.pk
            and isinstance(self.instance.key_columns, list)
        ):
            self.initial["key_columns"] = ", ".join(self.instance.key_columns)

    def clean_key_columns(self):
        raw = self.cleaned_data.get("key_columns", "")
        cols = [col.strip() for col in raw.split(",") if col.strip()]
        if not cols:
            raise forms.ValidationError("Provide at least one key column name.")
        return cols

    def clean_temporal_distribution(self):
        new_dist = self.cleaned_data.get("temporal_distribution")
        if (
            self.instance
            and self.instance.pk
            and new_dist != self.instance.temporal_distribution
            and self.instance.entries.filter(timestep__isnull=False).exists()
        ):
            raise forms.ValidationError(
                "Remove existing timestep entries before changing the temporal distribution."
            )
        return new_dist


class TemporalProfileForm(UserCreatedObjectFormMixin, SimpleModelForm):
    class Meta:
        model = TemporalProfile
        fields = [
            "name",
            "temporal_distribution",
            "material",
            "source",
            "description",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.order_by("name")
        self.fields["source"].queryset = Source.objects.order_by("title")

    def clean_temporal_distribution(self):
        new_dist = self.cleaned_data.get("temporal_distribution")
        if (
            self.instance
            and self.instance.pk
            and new_dist != self.instance.temporal_distribution
            and self.instance.shares.exists()
        ):
            raise forms.ValidationError(
                "Remove existing shares before changing the temporal distribution."
            )
        return new_dist


class StreamTemplateForm(UserCreatedObjectFormMixin, SimpleModelForm):
    class Meta:
        model = StreamTemplate
        fields = [
            "name",
            "description",
            "material",
            "mass_basis",
            "source",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.order_by("name")
        self.fields["source"].queryset = Source.objects.order_by("title")
