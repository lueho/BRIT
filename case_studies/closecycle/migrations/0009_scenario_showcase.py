"""CLOSECYCLE owns the optional foreign key on the existing Scenario table."""

import django.db.models.deletion
from django.db import migrations, models


class AddScenarioField(migrations.AddField):
    def state_forwards(self, app_label, state):
        super().state_forwards("inventories", state)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        super().database_forwards("inventories", schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        super().database_backwards("inventories", schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    # Existing installations already have this exact column, FK and assignments.
    replaces = [("inventories", "0010_scenario_showcase")]

    dependencies = [
        (
            "closecycle",
            "0008_showcase_content_revision_alter_showcase_approved_at_and_more",
        ),
        ("inventories", "0009_feedstock_material"),
    ]

    operations = [
        AddScenarioField(
            model_name="scenario",
            name="showcase",
            field=models.ForeignKey(
                blank=True,
                help_text="CLOSECYCLE showcase whose inventory this scenario evaluates within its TBN region.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="scenarios",
                to="closecycle.showcase",
            ),
        ),
    ]
