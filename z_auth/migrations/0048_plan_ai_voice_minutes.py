# v1.9 BE-09 / PLAN-02 (specs/v19.md §8.4, §12 row 3): cloud AI voice minutes per month and plan. 0 = AI voice off on
# the plan; the PLAN-02 first guess per plan code below. Any other plan stays at 0 (off).

from django.db import migrations, models

MINUTES = {"free": 30, "startups": 300, "teams": 1000, "businesses": 3000}


def set_minutes(apps, schema_editor):
    Plan = apps.get_model("z_auth", "Plan")
    for code, minutes in MINUTES.items():
        Plan.objects.filter(code=code).update(ai_voice_minutes=minutes)


class Migration(migrations.Migration):

    dependencies = [
        ("z_auth", "0047_otp_member_login"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="ai_voice_minutes",
            field=models.PositiveIntegerField(
                db_default=0, default=0, verbose_name="AI voice minutes / month",
                help_text="Cloud voice-to-text and AI voice command minutes per month (0 = AI voice off on this plan).",
            ),
        ),
        migrations.RunPython(set_minutes, migrations.RunPython.noop),
    ]
