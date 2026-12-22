"""
v1.8 Drive uploads (spec v18 §3.15, be-drive Z3b review finding 2): `drive_started_at`, when the newest upload
session of a file was opened. The hourly reconcile picks stuck uploads by it. Additive (nullable), so a rolling
deploy is safe; not roll-forward-only.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('z_chat', '0006_chatfile_drive'),
    ]

    operations = [
        migrations.AddField(
            model_name='chatfile',
            name='drive_started_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
