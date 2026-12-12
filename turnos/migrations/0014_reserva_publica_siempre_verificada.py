# Reserva pública: todo email pasa por la retención + verificación por mail.

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


def completar_email_de_retenciones(apps, schema_editor):
    """Holds created before this migration: their email is the patient's."""
    Turno = apps.get_model('turnos', 'Turno')
    Persona = apps.get_model('turnos', 'Persona')
    Turno.objects.filter(estado='por_verificar', paciente__isnull=False).update(
        reserva_email=models.Subquery(
            Persona.objects.filter(pk=models.OuterRef('paciente_id')).values('email')[:1]
        )
    )


def borrar_retenciones_sin_paciente(apps, schema_editor):
    """Reverse: holds without patient cannot exist before this migration.

    Runs first when unapplying (this RunPython is the last operation), so
    ``paciente`` can go back to NOT NULL. They are only unverified 30-minute
    holds of an email without account: deleting them frees those slots.
    """
    Turno = apps.get_model('turnos', 'Turno')
    Turno.objects.filter(estado='por_verificar', paciente__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('turnos', '0013_turno_retencion_por_verificar'),
    ]

    operations = [
        migrations.CreateModel(
            name='EnvioVerificacionReserva',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('email', models.EmailField(max_length=254)),
                ('creado_en', models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                'indexes': [models.Index(fields=['email', 'creado_en'], name='envio_verif_email_idx')],
            },
        ),
        migrations.AddField(
            model_name='turno',
            name='reserva_email',
            field=models.EmailField(blank=True, max_length=254),
        ),
        migrations.AddField(
            model_name='turno',
            name='reserva_nombre',
            field=models.CharField(blank=True, max_length=150),
        ),
        migrations.AddField(
            model_name='turno',
            name='reserva_apellido',
            field=models.CharField(blank=True, max_length=150),
        ),
        migrations.AddField(
            model_name='turno',
            name='reserva_telefono',
            field=models.CharField(blank=True, max_length=20),
        ),
        migrations.AddField(
            model_name='turno',
            name='reserva_ip',
            field=models.GenericIPAddressField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='turno',
            name='paciente',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='turnos', to='turnos.paciente'),
        ),
        migrations.AddIndex(
            model_name='turno',
            index=models.Index(fields=['psicologo', 'estado', 'reserva_email'], name='turno_retencion_email_idx'),
        ),
        migrations.AddConstraint(
            model_name='turno',
            constraint=models.CheckConstraint(condition=models.Q(('paciente__isnull', False), ('estado', 'por_verificar'), _connector='OR'), name='turno_sin_paciente_solo_por_verificar'),
        ),
        migrations.RunPython(completar_email_de_retenciones, borrar_retenciones_sin_paciente),
    ]
