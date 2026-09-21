"""Give every team its own reasons catalogue, and bind a reason to a direction.

Two changes that have to land together, because both rewrite the same rows.

**The catalogue becomes a team's own.** It was global and staff-managed: one
``fuel`` row shared by everybody, editable only in the Django admin. A team now
owns its copy and can rename, retire and add to it without a deploy. Every
existing global row is cloned onto every team and each entry is repointed at
its own team's clone, so no row changes bucket and no report moves. The globals
are deleted once nothing references them — ``PROTECT`` is what proves that,
since it would refuse the delete otherwise.

**A reason now says which way money may move under it.** Nothing stopped
"Salary" being recorded as money in, and the movement form offered the whole
list either way. The seeded codes take the directions their names always
implied; anything a deployment added by hand keeps ``both``, which is what the
column already defaults to and is the only answer that cannot be wrong.

The backward path is best effort, like ``0002``'s: several teams' catalogues
collapse into one global set keyed by code, so a name one team changed may win
over another's.
"""

from django.db import migrations, models
import django.db.models.deletion

#: code -> direction, for the rows this project seeded. Anything else a
#: deployment added keeps the column default.
SEED_DIRECTIONS = {
    "opening": "in",
    "client_payment": "in",
    "sales": "in",
    "investment": "in",
    "materials": "out",
    "subcontractor": "out",
    "salary": "out",
    "fuel": "out",
    "equipment": "out",
    "rent": "out",
    "utilities": "out",
    "tax": "out",
    "subscription": "out",
    "other": "both",
}


def fan_out_to_teams(apps, schema_editor):
    """Clone the shared catalogue onto every team, then repoint every entry."""
    CashboxReason = apps.get_model("cashbox", "CashboxReason")
    CashboxEntry = apps.get_model("cashbox", "CashboxEntry")
    Team = apps.get_model("teams", "Team")

    shared = list(CashboxReason.objects.filter(team__isnull=True))
    if not shared:
        return

    for team in Team.objects.all():
        CashboxReason.objects.bulk_create(
            [
                CashboxReason(
                    team=team,
                    code=reason.code,
                    name=reason.name,
                    direction=SEED_DIRECTIONS.get(reason.code, reason.direction),
                    is_active=reason.is_active,
                    is_system=reason.is_system,
                    sort_order=reason.sort_order,
                )
                for reason in shared
            ]
        )

        # One query per team rather than one per entry: the entries of a team
        # are found through their box, and the clone is found by code.
        clones = {clone.code: clone.pk for clone in CashboxReason.objects.filter(team=team)}
        for reason in shared:
            CashboxEntry.objects.filter(cashbox__team=team, reason_id=reason.pk).update(
                reason_id=clones[reason.code]
            )

    # Nothing points at them now, so PROTECT has nothing to refuse.
    CashboxReason.objects.filter(team__isnull=True).delete()


def fold_back_to_shared(apps, schema_editor):
    """Best effort: one global row per code, and every entry back onto it."""
    CashboxReason = apps.get_model("cashbox", "CashboxReason")
    CashboxEntry = apps.get_model("cashbox", "CashboxEntry")

    shared: dict[str, object] = {}
    for reason in CashboxReason.objects.order_by("sort_order", "name"):
        if reason.code in shared:
            continue
        shared[reason.code] = CashboxReason.objects.create(
            team=None,
            code=reason.code,
            name=reason.name,
            direction=reason.direction,
            is_active=reason.is_active,
            is_system=reason.is_system,
            sort_order=reason.sort_order,
        )

    for code, target in shared.items():
        CashboxEntry.objects.filter(reason__code=code, reason__team__isnull=False).update(
            reason_id=target.pk
        )

    CashboxReason.objects.filter(team__isnull=False).delete()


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
        migrations.RunPython(fan_out_to_teams, fold_back_to_shared),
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
