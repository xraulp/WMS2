"""
Registra en Telegram la direccion del webhook del bot. Corre en cada
despliegue (`build.sh`): es idempotente, y si cambia el dominio o el token
queda al dia solo. Sin bot configurado no hace nada, y nunca hace fallar el
despliegue.
"""
from django.core.management.base import BaseCommand

from warehouse import telegram


class Command(BaseCommand):
    help = 'Registra el webhook del bot de Telegram (avisos).'

    def handle(self, *args, **opciones):
        if not telegram.configurado():
            self.stdout.write('Telegram no esta configurado (TELEGRAM_BOT_TOKEN y '
                              'TELEGRAM_BOT_USERNAME); no se hace nada.')
            return
        ok, resultado, codigo = telegram.poner_webhook()
        if ok:
            self.stdout.write(f'Webhook de Telegram en {telegram.url_del_webhook()}')
        else:
            self.stdout.write(f'No se pudo registrar el webhook de Telegram: {codigo} {resultado}')
