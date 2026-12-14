"""
Los avisos de una operacion, como los ve el operador de la empresa.

La bitacora (`NotificationLog`) ya guarda cada intento -- canal, a quien,
estado y motivo --, pero hasta ahora solo la leia el staff de plataforma. Con
varios usuarios registrando, la pregunta del dia a dia es «¿al cliente le
llego el aviso de **esta** entrada?», y se contesta en el detalle de la propia
operacion.

Aqui se traduce cada renglon a palabras: el operador no tiene por que saber que
`no_devices` quiere decir que nadie activo el aviso en su telefono. El texto
crudo del error se conserva aparte, para el `title`, por si soporte lo pide.
"""
from django.utils.translation import gettext as _

from .models import NotificationLog, UserProfile

# Lo que se muestra; una operacion con decenas de mensajes en el hilo no debe
# convertir el detalle en una bitacora.
MAXIMO = 50

BIEN = ('SENT', 'DELIVERED', 'READ')
MAL = ('FAILED', 'BOUNCED', 'COMPLAINED')


def _canal(canal):
    return {
        'EMAIL':    _('Email'),
        'WHATSAPP': 'WhatsApp',
        'SMS':      'SMS',
        'PUSH':     _('Phone notice (push)'),
        'TELEGRAM': 'Telegram',
    }.get(canal, canal)


def _motivo(r):
    """Por que no salio, o que paso despues, en una frase."""
    if r.status == 'FAILED':
        return _('Could not be sent.')
    if r.status == 'BOUNCED':
        return _('The address rejected it.')
    if r.status == 'COMPLAINED':
        return _('The recipient marked it as spam.')
    if r.status != 'SKIPPED':
        return ''
    detalle = (r.detail or '').strip()
    if detalle == 'no_recipient':
        if r.channel == 'EMAIL':
            return _("The customer's card has no email.")
        return _("The customer's card has no phone number.")
    return {
        'preference_off':          _("Turned off in the customer's card."),
        'no_devices':              _('Nobody turned on this notice in My account.'),
        'no_operators':            _('No other operator to notify.'),
        'no_customer_users':       _('The customer has no users in the WMS.'),
        'customer_not_in_catalog': _('The customer is not in the catalog.'),
        'already_notified':        _('It had already been sent.'),
        'aviso_reciente':          _('A notice went out a few minutes before.'),
        'twilio_not_configured':   _('This channel is not set up yet.'),
        'en_conversacion':         _('Conversation in progress: the first message was already notified.'),
        'viendo_el_hilo':          _('They had the thread open on screen.'),
    }.get(detalle, _('Not sent.'))


def _usuarios_del_cliente(operation):
    """Los nombres de usuario del cliente de la operacion."""
    if not operation.customer_id:
        return set()
    return set(UserProfile.objects
               .filter(customer_id=operation.customer_id, role='customer')
               .values_list('user__username', flat=True))


def _para_quien(r, del_cliente):
    """
    Si el aviso fue para el cliente o para el equipo de la empresa.

    El push y el Telegram salen a los dos lados con la misma etiqueta de canal;
    sin esto, dos renglones de «push» no dicen cual es cual. Se sabe por a
    quien le llego, o por el motivo cuando no le llego a nadie. El correo, el
    WhatsApp y el SMS de una operacion solo van al cliente.
    """
    if r.channel not in ('PUSH', 'TELEGRAM'):
        return _('to the customer') if r.event != 'CHAT_MESSAGE' else ''
    if r.detail == 'no_customer_users':
        return _('to the customer')
    if r.detail == 'no_operators':
        return _('to your team')
    nombres = {n.strip() for n in (r.recipient or '').split(',') if n.strip()}
    if not nombres:
        return ''
    return _('to the customer') if nombres & del_cliente else _('to your team')


def avisos_de(operation):
    """
    `(renglones, enviados, sin_enviar)` de la operacion, del mas nuevo al mas
    viejo. Cada renglon es un dict listo para la plantilla.
    """
    registros = list(NotificationLog.objects
                     .filter(operation=operation)
                     .order_by('-created_at', '-pk')[:MAXIMO])
    del_cliente = _usuarios_del_cliente(operation)
    renglones = []
    for r in registros:
        if r.status in BIEN:
            tono = 'bien'
        elif r.status in MAL:
            tono = 'mal'
        else:
            tono = 'nada'
        renglones.append({
            'cuando':  r.created_at,
            'evento':  r.get_event_display(),
            'canal':   _canal(r.channel),
            'a_quien': r.recipient,
            'para':    _para_quien(r, del_cliente),
            # «Omitida» es la palabra de la bitacora de soporte; aqui se dice
            # igual que en el resumen de arriba.
            'estado':  _('Not sent') if r.status == 'SKIPPED' else r.get_status_display(),
            'tono':    tono,
            'motivo':  _motivo(r),
            # El error tal cual, solo para el `title`: sirve a soporte y al
            # operador no le estorba.
            'crudo':   r.detail if r.status in MAL else '',
        })
    enviados = sum(1 for x in renglones if x['tono'] == 'bien')
    return renglones, enviados, len(renglones) - enviados
