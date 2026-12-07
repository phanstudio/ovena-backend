from django.db import migrations, models
import django.db.models.functions.text


class Migration(migrations.Migration):

    dependencies = [
        ("menu", "0031_alter_taggroup_images"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="globaltag",
            options={"ordering": ["name"]},
        ),
        migrations.AlterModelOptions(
            name="taggroup",
            options={"ordering": ["name"]},
        ),
        migrations.AddConstraint(
            model_name="globaltag",
            constraint=models.UniqueConstraint(
                django.db.models.functions.text.Lower("name"),
                name="unique_globaltag_name_ci",
            ),
        ),
        migrations.AddConstraint(
            model_name="taggroup",
            constraint=models.UniqueConstraint(
                django.db.models.functions.text.Lower("name"),
                name="unique_taggroup_name_ci",
            ),
        ),
    ]
