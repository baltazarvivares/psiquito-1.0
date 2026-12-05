from django.shortcuts import render, redirect
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django import forms
from .models import Paciente, Psicologo


class RegisterForm(UserCreationForm):
    email = forms.EmailField(required=True)
    tipo_usuario = forms.ChoiceField(
        choices=(("paciente", "Paciente"), ("psicologo", "Psicólogo"))
    )
    genero = forms.ChoiceField(
        choices=(
            ("masculino", "Masculino"),
            ("femenino", "Femenino"),
            ("otro", "Otro"),
        )
    )
    fechaNacimiento = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    matricula = forms.CharField(required=False, max_length=50)

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "email", "dni", "genero", "telefono")

    def clean_email(self):
        email = self.cleaned_data["email"]
        if self._meta.model.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("Ese correo ya está registrado.")
        return email

    def clean(self):
        cleaned_data = super().clean()
        tipo_usuario = cleaned_data.get("tipo_usuario")

        if tipo_usuario == "paciente" and not cleaned_data.get("fechaNacimiento"):
            self.add_error("fechaNacimiento", "Ingresá tu fecha de nacimiento.")
        elif tipo_usuario == "psicologo":
            matricula = cleaned_data.get("matricula")
            if not matricula:
                self.add_error("matricula", "Ingresá tu matrícula.")
            elif Psicologo.objects.filter(matricula=matricula).exists():
                self.add_error("matricula", "Esa matrícula ya está registrada.")

        return cleaned_data

@login_required
def agenda(request):
    if hasattr(request.user, "paciente"):
        return render(request, "turnos/mis_turnos_paciente.html")
    return render(request, "turnos/agenda.html")


def Register(request):
    form = RegisterForm(
        request.POST if request.method == "POST" else None
    )
    if request.method == "POST" and form.is_valid():
        user = form.save()
        persona_fields = {
            field.attname: getattr(user, field.attname)
            for field in user._meta.concrete_fields
            if not field.primary_key
        }
        if form.cleaned_data["tipo_usuario"] == "paciente":
            Paciente.objects.create(
                **persona_fields,
                persona_ptr=user,
                fechaNacimiento=form.cleaned_data["fechaNacimiento"],
            )
        else:
            Psicologo.objects.create(
                **persona_fields,
                persona_ptr=user,
                matricula=form.cleaned_data["matricula"],
            )
        login(request, user)
        return redirect("turnos:agenda")

    return render(request, "turnos/register.html", {"form": form})