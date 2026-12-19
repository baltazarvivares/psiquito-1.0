from django import template

register = template.Library()

SIN_NOMBRE = "Sin nombre cargado"


@register.filter
def nombre_profesional(persona):
    """Full name of ``persona`` for the panel, or ``SIN_NOMBRE`` if it is empty.

    ``get_full_name`` strips the spaces, so a name made only of spaces
    also counts as empty.
    """
    if getattr(persona, "dado_de_baja_en", None) is not None:
        return str(persona)  # "Profesional dado de baja": sin datos personales
    return persona.get_full_name() or SIN_NOMBRE
