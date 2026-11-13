from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("sport", "0135_trainingreminder"),
    ]

    operations = [
        migrations.AddField(
            model_name="course",
            name="curator_telegram",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
    ]
