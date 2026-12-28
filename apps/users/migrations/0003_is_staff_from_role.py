from django.db import migrations, models
from django.db.models import Q


def sync_is_staff(apps, schema_editor):
    User = apps.get_model("users", "User")
    has_admin_access = Q(is_superuser=True) | Q(role__in=["reviewer", "admin"])
    User.objects.filter(has_admin_access).update(is_staff=True)
    User.objects.exclude(has_admin_access).update(is_staff=False)


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0002_normalize_blank_go_user_id"),
    ]

    operations = [
        migrations.AlterField(
            model_name="user",
            name="is_staff",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunPython(sync_is_staff, migrations.RunPython.noop),
    ]
