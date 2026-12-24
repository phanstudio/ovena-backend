# Generated manually for Korapay multi-gateway support

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0020_payout_and_ledger_security_hardening"),
    ]

    operations = [
        migrations.AddField(
            model_name="bank",
            name="korapay_code",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AddField(
            model_name="paystackwebhooklog",
            name="provider",
            field=models.CharField(db_index=True, default="paystack", max_length=30),
        ),
        migrations.AddField(
            model_name="sale",
            name="provider_reference",
            field=models.CharField(blank=True, max_length=100, null=True, unique=True),
        ),
        migrations.AlterField(
            model_name="sale",
            name="payment_source",
            field=models.CharField(
                choices=[
                    ("points", "Points"),
                    ("paystack", "Paystack"),
                    ("korapay", "Korapay"),
                ],
                default="paystack",
                max_length=100,
            ),
        ),
        migrations.AddField(
            model_name="withdrawal",
            name="provider",
            field=models.CharField(
                choices=[("paystack", "Paystack"), ("korapay", "Korapay")],
                db_index=True,
                default="paystack",
                max_length=30,
            ),
        ),
        migrations.AddField(
            model_name="withdrawal",
            name="provider_transfer_code",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(
            model_name="withdrawal",
            name="provider_transfer_ref",
            field=models.CharField(blank=True, max_length=100, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="withdrawal",
            name="destination_bank_code",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AddField(
            model_name="withdrawal",
            name="destination_account_number",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AddField(
            model_name="withdrawal",
            name="destination_account_name",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AlterField(
            model_name="withdrawal",
            name="paystack_recipient_code",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
    ]
