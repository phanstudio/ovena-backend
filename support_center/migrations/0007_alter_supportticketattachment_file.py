import django.core.validators
import support_center.models
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("support_center", "0006_remove_supportticketmessage_attachments_json_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="supportticketattachment",
            name="file",
            field=models.ImageField(
                storage=support_center.models.get_private_storage,
                upload_to=support_center.models.ticket_attachment_upload_path,
                validators=[
                    django.core.validators.FileExtensionValidator(
                        allowed_extensions=["jpg", "jpeg", "png", "webp"]
                    )
                ],
            ),
        ),
    ]
