"""Index the catalogue per team, and make a code unique within one.

Separate from ``0004`` because the rows it moved leave pending trigger events
until that migration commits, and separate from ``0006`` because adding a
deferrable foreign key queues one too — an index cannot be created after
either in the same transaction.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cashbox", "0004_reason_fan_out_to_teams"),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="cashboxreason",
            name="cashbox_reason_active",
        ),
        migrations.AddIndex(
            model_name="cashboxreason",
            index=models.Index(
                fields=["team", "is_active", "sort_order"], name="cashbox_reason_active"
            ),
        ),
        migrations.AddConstraint(
            model_name="cashboxreason",
            constraint=models.UniqueConstraint(
                fields=["team", "code"], name="unique_cashbox_reason_per_team"
            ),
        ),
    ]
