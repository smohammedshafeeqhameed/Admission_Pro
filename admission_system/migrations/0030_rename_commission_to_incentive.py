import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """
    Renames every "commission" concept on Application to "incentive"
    (wording-only rebrand - no change in behaviour). Hand-written rather
    than autodetected: with six DateTimeFields and four ForeignKeys all
    being renamed at once, Django's interactive rename detector cannot
    reliably tell which old field maps to which new field (it pairs same-
    type candidates by iteration order, not by name), so an autodetected
    migration here risks silently cross-wiring fields (e.g. aliasing
    commission_applied_at's history onto eligible_for_incentive_at). Every
    RenameField below is a straight one-to-one column rename with no data
    loss; the AlterField operations that follow only update help_text,
    related_name and upload_to to match models.py - none of them touch
    the database schema or any stored value.
    """

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('admission_system', '0029_remove_course_seat_counters'),
    ]

    operations = [
        # --- Straight column renames (RenameField preserves all data) ---
        migrations.RenameField(
            model_name='application',
            old_name='eligible_for_commission',
            new_name='eligible_for_incentive',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='eligible_for_commission_by',
            new_name='eligible_for_incentive_by',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='eligible_for_commission_at',
            new_name='eligible_for_incentive_at',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_status',
            new_name='incentive_status',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_applied_at',
            new_name='incentive_applied_at',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_reviewed_by',
            new_name='incentive_reviewed_by',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_reviewed_at',
            new_name='incentive_reviewed_at',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_amount',
            new_name='incentive_amount',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_executive_reviewed_by',
            new_name='incentive_executive_reviewed_by',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_executive_reviewed_at',
            new_name='incentive_executive_reviewed_at',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_receipt',
            new_name='incentive_receipt',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_settled_by',
            new_name='incentive_settled_by',
        ),
        migrations.RenameField(
            model_name='application',
            old_name='commission_settled_at',
            new_name='incentive_settled_at',
        ),

        # --- Cosmetic-only field option updates (help_text / related_name /
        # upload_to), to match models.py exactly. None of these change the
        # database schema or any stored value. ---
        migrations.AlterField(
            model_name='application',
            name='eligible_for_incentive',
            field=models.BooleanField(
                default=False,
                help_text="Set by the Campus Manager once a student is admitted. Makes the 'Apply for Incentive' action visible to the referring CRE.",
            ),
        ),
        migrations.AlterField(
            model_name='application',
            name='eligible_for_incentive_by',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='incentive_eligibility_marks', to=settings.AUTH_USER_MODEL,
                help_text='Campus Manager who marked this application eligible for incentive.',
            ),
        ),
        migrations.AlterField(
            model_name='application',
            name='incentive_reviewed_by',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='incentive_reviews', to=settings.AUTH_USER_MODEL,
                help_text='Finance Manager who approved/rejected this incentive application at the Finance stage.',
            ),
        ),
        migrations.AlterField(
            model_name='application',
            name='incentive_amount',
            field=models.DecimalField(
                blank=True, null=True, max_digits=10, decimal_places=2,
                help_text="Amount set by the Finance Manager to be paid to the referring CRE, entered when approving the incentive application. Unchanged by the Executive's later sign-off.",
            ),
        ),
        migrations.AlterField(
            model_name='application',
            name='incentive_executive_reviewed_by',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='incentive_executive_reviews', to=settings.AUTH_USER_MODEL,
                help_text="Executive who gave the final approval/rejection, after Finance's own approval. Only set once the application has reached 'Finance Approved'.",
            ),
        ),
        migrations.AlterField(
            model_name='application',
            name='incentive_receipt',
            field=models.FileField(
                blank=True, null=True, upload_to='incentive/receipts/',
                help_text='Payment receipt / bill uploaded by the Finance Manager as proof the CRE has actually been paid. Set when the incentive is settled.',
            ),
        ),
        migrations.AlterField(
            model_name='application',
            name='incentive_settled_by',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='incentive_settlements', to=settings.AUTH_USER_MODEL,
                help_text='Finance Manager who uploaded the payment receipt and marked this incentive as settled.',
            ),
        ),
    ]
