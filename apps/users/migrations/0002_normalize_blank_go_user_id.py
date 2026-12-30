from django.db import migrations


def blank_go_user_id_to_null(apps, schema_editor):
    User = apps.get_model("users", "User")
    User.objects.filter(go_user_id="").update(go_user_id=None)


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(blank_go_user_id_to_null, migrations.RunPython.noop),
    ]
