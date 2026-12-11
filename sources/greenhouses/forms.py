from crispy_forms.helper import FormHelper, Layout
from crispy_forms.layout import Field, Row
from django.forms import ModelMultipleChoiceField, NumberInput, Widget
from django.forms.models import BaseInlineFormSet
from django.utils.html import format_html
from extra_views import InlineFormSetFactory

from distributions.models import Timestep
from materials.models import MaterialComponent
from sources.greenhouses.models import (
    Culture,
    Greenhouse,
    GreenhouseGrowthCycle,
    GrowthShare,
    GrowthTimeStepSet,
)
from utils.forms import (
    ModalModelForm,
    ModalModelFormMixin,
    SimpleModelForm,
    UserCreatedObjectFormMixin,
)
from utils.object_management.permissions import filter_queryset_for_user


class CultureModelForm(UserCreatedObjectFormMixin, SimpleModelForm):
    class Meta:
        model = Culture
        fields = ("name", "residue", "description")


class CultureModalModelForm(UserCreatedObjectFormMixin, ModalModelForm):
    class Meta:
        model = Culture
        fields = ("name", "residue")


class GreenhouseModelForm(SimpleModelForm):
    class Meta:
        model = Greenhouse
        fields = ("name", "heated", "lighted", "above_ground", "high_wire")


class GreenhouseModalModelForm(ModalModelFormMixin, GreenhouseModelForm):
    pass


class GreenhouseGrowthCycleModelForm(UserCreatedObjectFormMixin, SimpleModelForm):
    class Meta:
        model = GreenhouseGrowthCycle
        fields = ("cycle_number", "culture", "greenhouse")


class GrowthCycleModelForm(SimpleModelForm):
    class Meta:
        model = GreenhouseGrowthCycle
        fields = ()


class GrowthTimestepInline(InlineFormSetFactory):
    model = GrowthTimeStepSet
    fields = ["owner", "timestep", "growth_cycle"]


class GrowthCycleCreateForm(UserCreatedObjectFormMixin, ModalModelForm):
    timesteps = ModelMultipleChoiceField(
        queryset=Timestep.objects.filter(distribution__name="Months of the year")
    )

    class Meta:
        model = GreenhouseGrowthCycle
        fields = ("culture",)

    def __init__(self, *args, greenhouse=None, **kwargs):
        self.greenhouse = greenhouse
        super().__init__(*args, **kwargs)
        cultures = self.fields["culture"].queryset
        if self.request is not None:
            cultures = filter_queryset_for_user(cultures, self.request.user)
        if self.greenhouse is not None and self.greenhouse.is_published:
            cultures = cultures.filter(publication_status=Culture.STATUS_PUBLISHED)
        self.fields["culture"].queryset = cultures


class PlainTextComponentWidget(Widget):
    def render(self, name, value, attrs=None, renderer=None):
        if hasattr(self, "initial"):
            value = self.initial
        try:
            obj = MaterialComponent.objects.filter(pk=value).first() if value else None
        except (TypeError, ValueError):
            obj = None

        return format_html(
            '<div style="min-width: 7em; padding-right: 12px;">{}</div>'
            '<input type="hidden" name="{}" value="{}">',
            obj.name if obj is not None else "-",
            name,
            "" if value is None else value,
        )


class InlineGrowthShare(InlineFormSetFactory):
    model = GrowthShare
    fields = ("component", "average", "standard_deviation")
    factory_kwargs = {
        "formset": BaseInlineFormSet,
        "extra": 0,
        "can_delete": False,
        "widgets": {
            "component": PlainTextComponentWidget(),
            "average": NumberInput(attrs={"min": 0, "step": 0.1}),
            "standard_deviation": NumberInput(attrs={"min": 0, "step": 0.1}),
        },
    }


class GrowthShareFormSetHelper(FormHelper):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.template = "bootstrap5/formset_base.html"
        self.form_method = "post"
        self.form_tag = False
        # Use table layout instead of div layout
        self.attrs = {"data-formset-type": "standard", "layout": "table"}
        self.layout = Layout(
            Row(
                Field("component"),
                Field("average", style="max-width:7em"),
                Field("standard_deviation", style="max-width:7em"),
            ),
        )
        self.render_required_fields = True


class AddGreenhouseGrowthCycleModelForm(SimpleModelForm):
    class Meta:
        model = GreenhouseGrowthCycle
        fields = ()


class UpdateGreenhouseGrowthCycleValuesForm(GrowthCycleModelForm):
    pass


__all__ = [
    "CultureModalModelForm",
    "CultureModelForm",
    "GreenhouseGrowthCycleModelForm",
    "GreenhouseModalModelForm",
    "GreenhouseModelForm",
    "GrowthCycleCreateForm",
    "GrowthShareFormSetHelper",
    "GrowthTimestepInline",
    "InlineGrowthShare",
    "UpdateGreenhouseGrowthCycleValuesForm",
]
