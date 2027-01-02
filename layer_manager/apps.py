from django.apps import AppConfig


class LayerManagerConfig(AppConfig):
    """Retain the migration graph for databases predating fixed inventory results."""

    name = "layer_manager"
