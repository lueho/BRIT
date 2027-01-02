from django.apps import AppConfig

from brit.navigation import ModuleLink
from utils.object_management.registry import owned, reviewable


class ProcessesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "processes"
    review_related_fields = ("material",)
    module_link = ModuleLink(
        label="Processes",
        url_name="processes:process-list",
        icon="fa-flask",
        order=40,
        app_labels=("processes",),
        image_path="img/processes_cover_card.png",
        image_alt="Organic residues fed into a reactor that turns them into biogas, compost and other products",
        description=(
            "Explore and compare material-conversion processes with operating "
            "parameters, input/output materials, and literature references."
        ),
        permission="processes.access_app_feature",
        card_order=70,
        image_container="card-img",
    )
    brit_url_mounts = (("processes/", "processes.urls"),)
    object_policies = {
        "process": reviewable(),
        "processauthor": owned("process"),
        "processcategory": reviewable(),
        "processinforesource": owned("process"),
        "processlink": owned("process"),
        "processmaterial": owned("process"),
        "processoperatingparameter": owned("process"),
        "processsource": owned("process"),
    }

    def ready(self):
        from utils.object_management.review_hooks import register_breadcrumb_module

        register_breadcrumb_module(
            self.label,
            label="Processes",
            url_name="processes:explorer",
        )
