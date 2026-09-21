"""Make room for a per-team catalogue, and for a reason to have a direction.

Columns only. The rows move in ``0004`` and the constraints go on in ``0005``
and ``0006``, because Postgres will not mix them: a transaction that has
written rows, or added a deferrable foreign key, cannot then ``ALTER`` or
``CREATE INDEX`` on the same table. Each of those steps therefore gets a
migration, which is to say a transaction, of its own.

The global ``unique`` on ``code`` comes off here, before anything is cloned:
every team is about to hold a row called ``fuel``, and the first clone would
collide with it otherwise.

SQLite objects to none of this and ran the whole thing as a single file quite
happily, which is the point of the warning in NEXT.md about what the default
engine does and does not prove.
"""

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("cashbox", "0002_cashbox_reasons"),
        ("teams", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="cashboxreason",
            name="direction",
            field=models.CharField(
                choices=[("in", "Money in"), ("out", "Money out"), ("both", "Both ways")],
                default="both",
                help_text="Which way money may move under this reason.",
                max_length=8,
                verbose_name="direction",
            ),
        ),
        migrations.AddField(
            model_name="cashboxreason",
            name="team",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="cashbox_reasons",
                to="teams.team",
            ),
        ),
        # Before the clones exist: every team is about to hold a row called
        # "fuel", and a global unique would refuse the second one.
        migrations.AlterField(
            model_name="cashboxreason",
            name="code",
            field=models.SlugField(max_length=48, verbose_name="code"),
        ),
    ]
