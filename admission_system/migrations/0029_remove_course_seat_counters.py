"""
Step 3 of 3: drop the year-less seat columns (their data was moved by 0028)
and require an academic year on every admitted application.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('admission_system', '0028_move_seats_to_academic_year'),
    ]

    operations = [
        migrations.RemoveField(model_name='course', name='occupied_seats'),
        migrations.RemoveField(model_name='course', name='total_seats'),
        migrations.AddConstraint(
            model_name='application',
            constraint=models.CheckConstraint(
                condition=models.Q(models.Q(('status', 'Admitted'), _negated=True), ('admission_year__isnull', False), _connector='OR'),
                name='admitted_app_has_admission_year',
                violation_error_message='An admitted application needs an academic year.',
            ),
        ),
    ]
