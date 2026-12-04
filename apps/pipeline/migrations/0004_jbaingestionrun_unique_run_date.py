from django.db import migrations, models
from django.db.models import F


def backfill_updated_at(apps, schema_editor):
    # Existing rows have no status-change time; started_at is the closest we know.
    JbaIngestionRun = apps.get_model("pipeline", "JbaIngestionRun")
    JbaIngestionRun.objects.update(updated_at=F("started_at"))


class Migration(migrations.Migration):
    dependencies = [
        ("pipeline", "0003_arcingestionrun_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="jbaingestionrun",
            name="run_date",
            field=models.DateField(unique=True),
        ),
        migrations.AddField(
            model_name="jbaingestionrun",
            name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),
        migrations.RunPython(backfill_updated_at, migrations.RunPython.noop),
        migrations.AddField(
            model_name="jbaingestionrun",
            name="attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
    ]
