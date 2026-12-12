"""Trae de Twilio el precio de los WhatsApp y SMS que aun no lo tienen.

    python manage.py completar_costos_twilio
    python manage.py completar_costos_twilio --limite 500

Lo corre tambien el cron semanal (`mantenimiento --confirmar`). Ver
`warehouse/costos_twilio.py`.
"""
from django.core.management.base import BaseCommand

from warehouse import costos_twilio


class Command(BaseCommand):
    help = 'Trae de Twilio el precio de los mensajes que aun no lo tienen.'

    def add_arguments(self, parser):
        parser.add_argument('--limite', type=int, default=500)

    def handle(self, *args, **options):
        if not costos_twilio.configurado():
            self.stdout.write('Twilio no esta configurado: no hay precios que traer.')
            return
        con, sin, errores = costos_twilio.completar_costos(options['limite'])
        self.stdout.write(f'{con} con precio, {sin} todavia sin precio, '
                          f'{len(errores)} con error.')
        for e in errores[:10]:
            self.stdout.write(f'  {e}')
