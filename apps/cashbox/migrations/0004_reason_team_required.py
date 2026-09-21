"""Hold the per-team catalogue in place, once ``0003`` has moved the rows.

Split from ``0003`` rather than written there, because Postgres refuses to
``ALTER`` a table that still has pending trigger events from writes earlier in
the same transaction — and ``0003`` rewrites every row in this table. A
migration is its own transaction, so by the time this one starts those writes
have committed and the constraints can go on.
"""

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("cashbox", "0003_reason_team_and_direction"),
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
