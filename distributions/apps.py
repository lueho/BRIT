from django.apps import AppConfig

from utils.object_management.registry import owned, reviewable


class DistributionsConfig(AppConfig):
    name = "distributions"
    brit_url_mounts = (("distributions/", "distributions.urls"),)
    object_policies = {
        "period": reviewable(),
        "temporaldistribution": reviewable(),
        "timestep": owned("distribution"),
    }
