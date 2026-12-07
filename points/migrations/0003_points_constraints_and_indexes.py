# Generated for points system audit remediation (Django 5.1)

from django.db import migrations, models
from django.db.models import F, Q


class Migration(migrations.Migration):

    dependencies = [
        ("points", "0002_alter_pointseventrule_event_type_and_more"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="pointsledgerentry",
            index=models.Index(fields=["created_at"], name="payments_po_created_idx"),
        ),
        migrations.AddIndex(
            model_name="pointswithdrawalrequest",
            index=models.Index(fields=["user", "status"], name="points_poin_user_id_status_idx"),
        ),
        migrations.AddIndex(
            model_name="pointswithdrawalrequest",
            index=models.Index(fields=["status"], name="points_poin_status_idx"),
        ),
        migrations.AddConstraint(
            model_name="pointseventrule",
            constraint=models.CheckConstraint(
                condition=(
                    Q(points_value__isnull=False, min_points__isnull=True, max_points__isnull=True)
                    | Q(
                        points_value__isnull=True,
                        min_points__isnull=False,
                        max_points__isnull=False,
                        min_points__lte=F("max_points"),
                    )
                ),
                name="chk_points_event_rule_flat_or_valid_range",
            ),
        ),
        migrations.AddConstraint(
            model_name="pointswithdrawalrequest",
            constraint=models.CheckConstraint(
                condition=Q(points_requested__gt=0),
                name="chk_points_withdrawal_positive_amount",
            ),
        ),
    ]
