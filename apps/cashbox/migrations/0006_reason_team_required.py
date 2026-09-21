"""Every reason belongs to a team.

Last and alone. Django writes foreign keys as ``DEFERRABLE INITIALLY
DEFERRED``, so re-adding this one queues a validation trigger that would stop
any ``CREATE INDEX`` later in the same transaction — which is what ``0005``
does, and why it goes first.
"""

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("cashbox", "0005_reason_team_indexes"),
    ]

    operations = [
        migrations.AlterField(
            model_name="cashboxreason",
            name="team",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="cashbox_reasons",
                to="teams.team",
            ),
        ),
    ]
