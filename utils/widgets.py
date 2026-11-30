from functools import wraps

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.forms.widgets import (
    ClearableFileInput,
    HiddenInput,
    Media,
    SelectMultiple,
)
from django_filters.widgets import SuffixedMultiWidget
from django_tomselect.widgets import TomSelectModelMultipleWidget, TomSelectModelWidget


def _filter_valid_selected_values(widget, values):
    queryset = widget.get_queryset()
    if queryset is None:
        return []
    value_field = widget.value_field or "id"
    model = queryset.model
    pk_fallback = getattr(widget, "_value_field_needs_pk_fallback", None)
    if value_field == "pk" or (
        pk_fallback is not None and pk_fallback(model, value_field, values)
    ):
        field = model._meta.pk
    else:
        try:
            field = model._meta.get_field(value_field)
        except FieldDoesNotExist:
            return []

    valid = []
    for item in values:
        if isinstance(item, model):
            valid.append(item)
            continue
        try:
            field.get_prep_value(field.to_python(item))
        except (ValueError, TypeError, ValidationError):
            continue
        valid.append(item)
    return valid


def patch_tomselect_selected_options():
    """Guard ``TomSelectModelWidget._get_selected_options`` against malformed values.

    ``django-tomselect`` queries ``queryset.filter(**{f"{value_field}__in": ...})``
    with raw bound form values while rendering, so a malformed query parameter
    (for example ``?raw_parameter=69OtX``) raises ``ValueError`` (or
    ``ValidationError`` on UUID fields) instead of letting the form render its
    validation error.
    """
    if getattr(
        TomSelectModelWidget._get_selected_options,
        "_brit_safe_selected_options",
        False,
    ):
        return

    original = TomSelectModelWidget._get_selected_options

    @wraps(original)
    def safe_get_selected_options(self, value, autocomplete_view):
        try:
            return original(self, value, autocomplete_view)
        except (ValueError, TypeError, ValidationError):
            if not isinstance(value, (list, tuple)):
                return []
            valid_values = _filter_valid_selected_values(self, value)
            if not valid_values:
                return []
            try:
                return original(self, valid_values, autocomplete_view)
            except (ValueError, TypeError, ValidationError):
                return []

    safe_get_selected_options._brit_safe_selected_options = True
    TomSelectModelWidget._get_selected_options = safe_get_selected_options


class CreateEnabledTomSelectModelWidget(TomSelectModelWidget):
    class Media:
        js = ("js/ui_utils.min.js", "js/tomselect_inline_create.min.js")


class CreateEnabledTomSelectModelMultipleWidget(TomSelectModelMultipleWidget):
    class Media:
        js = ("js/ui_utils.min.js", "js/tomselect_inline_create.min.js")


class RangeSliderWidget(SuffixedMultiWidget):
    """
    A range slider widget that is compatible with django-crispy-forms.

    This widget allows users to select a range of values using a slider interface.
    It renders as two hidden inputs for the minimum and maximum values, with a
    visual slider representation.

    Attributes:
        template_name (str): The template used to render the widget.
        widgets (list): List of widget instances for each subfield.
        suffixes (list): List of suffixes for the subfield names.
        unit (str): The unit to display after the values (e.g., '%', 'kg').
        range_min (float): The minimum value for the slider.
        range_max (float): The maximum value for the slider.
        range_step (float): The step size for the slider.
        default_range_min (float): Default minimum value if not specified.
        default_range_max (float): Default maximum value if not specified.
        default_range_step (float): Default step size if not specified.
        default_include_null (bool): Whether to include null values by default.
        number_format (str): Format to use when displaying numbers. Options:
            - 'integer': No decimal places (e.g., years)
            - 'float-1': One decimal place
            - 'float-2': Two decimal places
            - 'auto': Smart formatting based on step size (default)
    """

    template_name = "widgets/range_slider_widget.html"
    widgets = [HiddenInput(), HiddenInput()]
    suffixes = ["min", "max"]
    unit = ""
    range_min = None
    range_max = None
    range_step = None
    default_range_min = 0
    default_range_max = 100
    default_range_step = 1
    number_format = "auto"
    default_include_null = True

    class Media:
        css = {
            "all": (
                "https://cdnjs.cloudflare.com/ajax/libs/noUiSlider/15.8.1/nouislider.min.css",
            )
        }
        js = (
            "https://cdnjs.cloudflare.com/ajax/libs/noUiSlider/15.8.1/nouislider.min.js",
            "js/range_slider.min.js",
        )

    def __init__(self, attrs=None, **kwargs):
        """
        Initialize the RangeSliderWidget.

        Args:
            attrs (dict, optional): HTML attributes for the widget.
                Special data attributes:
                - data-unit: The unit to display after values
                - data-range_min: Minimum value for the slider
                - data-range_max: Maximum value for the slider
                - data-range_step: Step size for the slider
                - data-default_range_min: Default minimum if not specified
                - data-default_range_max: Default maximum if not specified
                - data-default_include_null: Whether to include null values
                - data-number_format: Format for displaying numbers (integer, float-1, float-2, auto)
            **kwargs: Additional keyword arguments passed to the parent class.
        """
        super().__init__(self.widgets, attrs)
        if attrs is not None:
            self.unit = attrs.get("data-unit", self.unit)
            self.range_min = attrs.get("data-range_min", self.range_min)
            self.range_max = attrs.get("data-range_max", self.range_max)
            self.range_step = attrs.get("data-range_step", self.range_step)
            self.default_range_min = attrs.get(
                "data-default_range_min", self.default_range_min
            )
            self.default_range_max = attrs.get(
                "data-default_range_max", self.default_range_max
            )
            self.default_include_null = attrs.get(
                "data-default_include_null", self.default_include_null
            )
            self.number_format = attrs.get("data-number_format", self.number_format)

    def decompress(self, value):
        """
        Decompress the value into a list of values for the individual subwidgets.

        Args:
            value: A slice object representing the range, or None.

        Returns:
            list: A list containing the start and stop values of the range.
        """
        if not value:
            return [None, None]
        return [value.start, value.stop]

    def get_context(self, name, value, attrs):
        """
        Get the context for rendering the widget.

        This method prepares the context dictionary used by the template to render
        the range slider widget. It processes the current values, sets appropriate
        data attributes, and formats the display text.

        Args:
            name (str): The name of the field.
            value: The current value of the field.
            attrs (dict): Additional attributes for the widget.

        Returns:
            dict: The context dictionary for the template.
        """
        if not isinstance(value, list):
            value = self.decompress(value)
        context = super().get_context(name, value, attrs)
        widget_attrs = context["widget"]["attrs"]
        range_min = widget_attrs.get("data-range_min", self.range_min)
        range_max = widget_attrs.get("data-range_max", self.range_max)
        step = widget_attrs.get("data-step", self.range_step)
        if range_min is None:
            range_min = self.default_range_min
        if range_max is None:
            range_max = self.default_range_max
        if step is None:
            step = self.default_range_step
        cur_min, cur_max = value[0], value[1]
        if cur_min is None:
            cur_min = range_min
        if cur_max is None:
            cur_max = range_max
        widget_attrs.update(
            {
                "data-range_min": range_min,
                "data-range_max": range_max,
                "data-cur_min": cur_min,
                "data-cur_max": cur_max,
                "data-step": step,
                "data-unit": self.unit,
                "data-number_format": self.number_format,
            }
        )
        base_id = widget_attrs.get("id", context["widget"]["name"])
        for idx, subwidget in enumerate(context["widget"]["subwidgets"]):
            subwidget["attrs"]["id"] = f"{base_id}_{self.suffixes[idx]}"
        context["widget"]["value_text"] = f"{cur_min}{self.unit} - {cur_max}{self.unit}"
        return context


class NullableRangeSliderWidget(RangeSliderWidget):
    """
    A range slider widget that extends RangeSliderWidget to include null values.

    This widget adds a checkbox to the range slider that allows users to include
    null values in the range. When the checkbox is checked, the range slider is
    disabled and null values are included in the filter.

    Attributes:
        template_name (str): The template used to render the widget.
        widgets (list): List of widget classes for each subfield.
        suffixes (list): List of suffixes for the subfield names.
    """

    template_name = "widgets/nullable_range_slider.html"
    widgets = [HiddenInput, HiddenInput, HiddenInput]
    suffixes = ["min", "max", "is_null"]

    class Media:
        css = {
            "all": (
                "https://cdnjs.cloudflare.com/ajax/libs/noUiSlider/15.8.1/nouislider.min.css",
            )
        }
        js = (
            "https://cdnjs.cloudflare.com/ajax/libs/noUiSlider/15.8.1/nouislider.min.js",
            "js/range_slider.min.js",
            "js/nullable_range_slider.min.js",
        )

    def decompress(self, range_with_null_flag):
        """
        Decompress the value into a list of values for the individual subwidgets.

        Args:
            range_with_null_flag: A tuple containing a slice object representing
                the range and a boolean indicating whether to include null values,
                or None.

        Returns:
            list: A list containing the start value, stop value, and null flag.
        """
        if not range_with_null_flag:
            return [None, None, "true"]
        value, is_null = range_with_null_flag
        return [value.start, value.stop, is_null]

    def get_context(self, name, value, attrs):
        """
        Get the context for rendering the widget.

        This method extends the parent's get_context method to add the null flag
        to the context.

        Args:
            name (str): The name of the field.
            value: The current value of the field.
            attrs (dict): Additional attributes for the widget.

        Returns:
            dict: The context dictionary for the template.
        """
        context = super().get_context(name, value, attrs)

        if not isinstance(value, list):
            value = self.decompress(value)
        cur_is_null = value[2]
        if cur_is_null is None:
            cur_is_null = "true"

        context["widget"]["attrs"].update(
            {
                "data-cur_is_null": str(cur_is_null == "true").lower(),
            }
        )

        return context


class NullablePercentageRangeSliderWidget(NullableRangeSliderWidget):
    """
    A specialized version of NullableRangeSliderWidget for percentage values.

    This widget displays values as percentages with a '%' symbol.
    It inherits all functionality from NullableRangeSliderWidget but
    sets the unit to '%' by default.

    Attributes:
        unit (str): The unit to display after the values, set to '%'.
    """

    unit = "%"


class SourceListWidget(SelectMultiple):
    """
    Widget that displays selected sources as a list (one per line) and uses
    TomSelect autocomplete for adding new sources.

    This avoids loading thousands of sources into the page while still showing
    selected sources with full titles for easy distinction.

    Usage:
        sources = ModelMultipleChoiceField(
            queryset=Source.objects.none(),  # Don't pre-load all sources
            widget=SourceListWidget(
                autocomplete_url='source-autocomplete',
                label_field='label'
            ),
            required=False
        )
    """

    template_name = "widgets/source_list_widget.html"

    def __init__(
        self,
        attrs=None,
        autocomplete_url=None,
        label_field="label",
        can_create_source=False,
        can_create_author=False,
    ):
        self.autocomplete_url = autocomplete_url or "source-autocomplete"
        self.label_field = label_field
        self.can_create_source = can_create_source
        self.can_create_author = can_create_author
        super().__init__(attrs)

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["autocomplete_url"] = self.autocomplete_url
        context["widget"]["label_field"] = self.label_field
        context["widget"]["can_create_source"] = self.can_create_source
        context["widget"]["can_create_author"] = (
            self.can_create_source and self.can_create_author
        )
        return context

    def value_from_datadict(self, data, files, name):
        """
        Extract the list of selected source IDs from the submitted form data.
        """
        # Get all values for this field name (multiple selection)
        return data.getlist(name)

    @property
    def media(self):
        """
        Include the TomSelect library alongside this widget's own assets.

        ``source_list_widget.js`` calls ``new TomSelect(...)``, which is only
        defined by ``django-tomselect.js``. Without it the whole widget
        initialisation fails on forms that have no other django_tomselect
        field (e.g. AnalyticalMethodModelForm). Reusing the package widget's
        media keeps paths consistent with its minification/framework config,
        and forms.Media merging dedupes it on forms that already load it.
        """
        own = Media(
            css={"all": ("utils/css/source_list_widget.min.css",)},
            js=("utils/js/source_list_widget.js",),
        )
        return TomSelectModelMultipleWidget().media + own


class WorkspaceDocumentInput(ClearableFileInput):
    """File input that links the existing file to a protected download URL."""

    template_name = "utils/widgets/document_input.html"
    download_url = None

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["download_url"] = self.download_url
        return context
