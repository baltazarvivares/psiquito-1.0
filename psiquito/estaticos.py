"""Almacenamiento de estáticos de producción: nombres con hash, sin 500 si falta uno.

``ManifestStaticFilesStorage`` agrega al nombre un hash del contenido
(turnos.887f8dbc5c78.css), así nginx puede cachearlos un año. Pero si una
plantilla pide con ``{% static %}`` un archivo que no está en el manifiesto,
tira ``ValueError`` y la página entera da 500. Pasa a propósito con el logo
de Mercado Pago (pagos/static/pagos/img/mercadopago.svg no se versiona: ver
pagos/templates/pagos/_boton_mercadopago.html, que lo oculta si no carga).
Acá, en ese caso, se usa el nombre sin hash: nginx responde 404 por ese
archivo y la página se ve igual.

Solo afecta las URLs que se arman al renderizar: ``collectstatic`` sigue
fallando si un CSS referencia un archivo que no existe.
"""

from django.contrib.staticfiles.storage import ManifestStaticFilesStorage


class EstaticosConHash(ManifestStaticFilesStorage):
    def stored_name(self, name):
        try:
            return super().stored_name(name)
        except ValueError:
            return name
