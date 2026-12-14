import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("analysis", "0070_workflowresult_stored_result_metadata"),
        ("manager", "0096_data_versions_of_surfaces"),
    ]

    operations = [
        # The automatic through model of `WorkflowResult.surfaces` becomes an
        # explicit one on the same table, which records a data version per
        # surface
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name="WorkflowResultSurface",
                    fields=[
                        (
                            "id",
                            models.AutoField(
                                auto_created=True,
                                primary_key=True,
                                serialize=False,
                                verbose_name="ID",
                            ),
                        ),
                        (
                            "surface",
                            models.ForeignKey(
                                on_delete=django.db.models.deletion.CASCADE,
                                to="manager.surface",
                            ),
                        ),
                        (
                            "workflowresult",
                            models.ForeignKey(
                                on_delete=django.db.models.deletion.CASCADE,
                                to="analysis.workflowresult",
                            ),
                        ),
                    ],
                    options={
                        "db_table": "analysis_workflowresult_surfaces",
                        "unique_together": {("workflowresult", "surface")},
                    },
                ),
                migrations.AlterField(
                    model_name="workflowresult",
                    name="surfaces",
                    field=models.ManyToManyField(
                        blank=True,
                        related_name="workflow_result_sets",
                        through="analysis.WorkflowResultSurface",
                        to="manager.surface",
                    ),
                ),
            ],
            database_operations=[],
        ),
        migrations.AddField(
            model_name="workflowresultsurface",
            name="data_version",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="workflowresult",
            name="subject_data_version",
            field=models.PositiveIntegerField(blank=True, editable=False, null=True),
        ),
    ]
