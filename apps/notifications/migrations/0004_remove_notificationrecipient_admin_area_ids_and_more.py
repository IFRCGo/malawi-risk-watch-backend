import logging

from django.db import migrations, models

logger = logging.getLogger(__name__)


def copy_admin_area_ids(apps, schema_editor):
    AdminArea = apps.get_model('admin_areas', 'AdminArea')
    NotificationRecipient = apps.get_model('notifications', 'NotificationRecipient')
    valid_ids = set(AdminArea.objects.values_list('pk', flat=True))

    for recipient in NotificationRecipient.objects.all():
        ids = set(recipient.admin_area_ids)
        # The array had no referential integrity, so it may point at deleted areas.
        if missing := ids - valid_ids:
            logger.warning('Recipient %s: dropping unknown admin area ids %s', recipient.pk, sorted(missing))
        recipient.admin_areas.set(ids & valid_ids)


class Migration(migrations.Migration):

    dependencies = [
        ('admin_areas', '0003_adminarea_geometry'),
        ('notifications', '0003_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='notificationrecipient',
            name='admin_areas',
            field=models.ManyToManyField(related_name='notification_recipients', to='admin_areas.adminarea'),
        ),
        migrations.RunPython(copy_admin_area_ids, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name='notificationrecipient',
            name='admin_area_ids',
        ),
    ]
