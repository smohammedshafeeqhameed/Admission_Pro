"""
Step 1 of 3 (additive only): seats per course per academic year, and the
academic year a student was admitted into. 0028 copies existing data across;
0029 then drops the old year-less counters.
"""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('admission_system', '0026_course_category'),
    ]

    operations = [
        migrations.CreateModel(
            name='CourseSeatAllocation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('total_seats', models.PositiveIntegerField(default=0, help_text='Intake capacity for this course in this academic year. 0 = not tracked (no limit).')),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('academic_year', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='seat_allocations', to='admission_system.academicyear')),
                ('course', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='seat_allocations', to='admission_system.course')),
            ],
        ),
        migrations.AddConstraint(
            model_name='courseseatallocation',
            constraint=models.UniqueConstraint(fields=('course', 'academic_year'), name='uniq_seats_per_course_year'),
        ),
        migrations.AddField(
            model_name='application',
            name='admission_year',
            field=models.ForeignKey(blank=True, help_text='The intake this student was admitted into. Chosen by the Campus Manager when admitting.', null=True, on_delete=django.db.models.deletion.PROTECT, related_name='admissions', to='admission_system.academicyear', verbose_name='Admitted into academic year'),
        ),
        migrations.AddIndex(
            model_name='application',
            index=models.Index(fields=['course', 'admission_year', 'status'], name='app_course_year_status_idx'),
        ),
        # Catches up with an existing model change that never had a migration
        # (choices/help text only - no database change).
        migrations.AlterField(
            model_name='course',
            name='category',
            field=models.CharField(blank=True, choices=[('', '— No category —'), ('btech', 'B.Tech Engineering'), ('diploma', 'Diploma'), ('mgmt', 'Management')], default='', help_text="Used by Jai Bharath's 'Programs We Offer' filter tabs (B.Tech/Diploma/Management). Leave blank for colleges that don't have this filter.", max_length=20),
        ),
    ]
