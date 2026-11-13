from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("sport", "0136_course_curator_telegram"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="faqelement",
            name="category",
        ),
        migrations.DeleteModel(
            name="FAQCategory",
        ),
        migrations.DeleteModel(
            name="FAQElement",
        ),
    ]
