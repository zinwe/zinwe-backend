# v1.9 BE-09 / PLAN-02, DECISIONS L79 (be-core18-b Q1): the legacy `early-access` and `pro` plans get 30 AI voice
# minutes a month (the free plan's number) until the 5.1 plans rework, instead of 0 (= AI voice off) from 0048.
# Only rows still at 0 change, so a number staff already set in the plans editor is kept. Back: those rows that are
# exactly 30 go back to 0.

from django.db import migrations

LEGACY = ("early-access", "pro")
MINUTES = 30


def give_minutes(apps, schema_editor):
    Plan = apps.get_model("z_auth", "Plan")
    Plan.objects.filter(code__in=LEGACY, ai_voice_minutes=0).update(ai_voice_minutes=MINUTES)


def take_back(apps, schema_editor):
    Plan = apps.get_model("z_auth", "Plan")
    Plan.objects.filter(code__in=LEGACY, ai_voice_minutes=MINUTES).update(ai_voice_minutes=0)


class Migration(migrations.Migration):

    dependencies = [
        ("z_auth", "0048_plan_ai_voice_minutes"),
    ]

    operations = [
        migrations.RunPython(give_minutes, take_back),
    ]
