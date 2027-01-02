from django.apps import AppConfig, apps


class ObjectManagementConfig(AppConfig):
    name = "utils.object_management"
    verbose_name = "Object Management"

    def ready(self):
        from .registry import load_model_policies

        # Isolated app registries must never replace the running site's policies.
        if self.apps is apps:
            load_model_policies(apps.get_app_configs())

        # Register signals (safe import; don't crash app startup on errors)
        try:
            from . import signals  # noqa: F401
        except Exception:
            # Avoid failing hard during app loading; issues will surface in logs when signals run
            pass
        from . import checks  # noqa: F401
