# v2.0 PLAN-03 (specs/v20.md V12, LN8): coupon codes may be 6 to 11 characters, so the launch code ZINWE2 fits.
# Only the help text changes (max_length stays 11): Django keeps help text in the migration state, so this is a
# state-only AlterField and runs no SQL on SQLite or PostgreSQL.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("z_auth", "0049_legacy_plans_ai_voice"),
    ]

    operations = [
        migrations.AlterField(
            model_name="coupon",
            name="code",
            field=models.CharField(help_text="6 to 11 letters or digits, upper case.", max_length=11, unique=True),
        ),
    ]
