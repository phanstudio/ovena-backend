from django.db import migrations


def normalize_legacy_penalty_roles(apps, schema_editor):
    Penalty = apps.get_model("accounts", "Penalty")
    Suspension = apps.get_model("accounts", "Suspension")
    Penalty.objects.filter(role="business_admin").update(role="businessadmin")
    Suspension.objects.filter(role="business_admin").update(role="businessadmin")


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0079_unified_penalties_system"),
    ]

    operations = [
        migrations.RunPython(normalize_legacy_penalty_roles, noop_reverse),
    ]
