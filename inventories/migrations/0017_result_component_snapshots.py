import django.db.models.deletion
from django.db import migrations, models


def snapshot_components(apps, schema_editor):
    values = apps.get_model("inventories", "ResultValue")
    components = apps.get_model("materials", "MaterialComponent")
    name = components.objects.filter(pk=models.OuterRef("component_id")).values("name")
    values.objects.using(schema_editor.connection.alias).filter(
        component_id__isnull=False
    ).update(
        source_component_id=models.F("component_id"),
        component_name=models.Subquery(name),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("distributions", "0005_period_content_revision_and_more"),
        ("inventories", "0016_fixed_results"),
        ("layer_manager", "0009_fixed_results"),
        ("materials", "0037_componentmeasurement_excluded_from_normalization"),
    ]

    operations = [
        migrations.AddField(
            model_name="resultvalue",
            name="component_name",
            field=models.CharField(blank=True, editable=False, max_length=255),
        ),
        migrations.AddField(
            model_name="resultvalue",
            name="source_component_id",
            field=models.PositiveIntegerField(editable=False, null=True),
        ),
        migrations.AlterField(
            model_name="resultvalue",
            name="component",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                to="materials.materialcomponent",
            ),
        ),
        migrations.AlterField(
            model_name="resultvalue",
            name="standard_deviation",
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="resultvalue",
            name="timestep",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                to="distributions.timestep",
            ),
        ),
        migrations.RunPython(snapshot_components, migrations.RunPython.noop),
    ]
