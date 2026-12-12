"""
Lo que cuesta cada WhatsApp y SMS, y el consumo de cada empresa.

La cuenta de Twilio es de la plataforma (RDL360), no de cada empresa: Twilio
le cobra todo a la plataforma, y la plataforma decide como se lo cobra a cada
una. Para decidirlo hace falta saber cuanto gasta cada empresa, y eso sale de
la bitacora de avisos: cada mensaje tiene su empresa, su canal y su SID.

Twilio no dice el precio al aceptar el mensaje. Lo sabe minutos despues,
cuando el operador de telefonia lo cobra, y hay que preguntarselo mensaje por
mensaje. `completar_costos` hace esa pregunta para los que aun no lo tienen; la
corre el boton de la pantalla de consumo o el comando
`python manage.py completar_costos_twilio`.

El precio que da Twilio por mensaje es el suyo. En WhatsApp, Meta cobra
ademas por plantilla, y Twilio lo factura aparte: la factura de Twilio manda.
"""
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db.models import Count, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from .models import NotificationLog, Tenant

logger = logging.getLogger(__name__)

# Los canales que se pagan por mensaje.
CANALES = ('WHATSAPP', 'SMS')
# Un SID de mensaje de Twilio: SM (SMS y WhatsApp) o MM (MMS). Los de Meta
# directo (`wamid.`) no pasan por Twilio y no tienen precio que preguntar.
PREFIJOS_TWILIO = ('SM', 'MM')
# Antes de esto Twilio casi nunca tiene el precio todavia.
ESPERA = timedelta(minutes=2)
# Lo que no tuvo precio en este tiempo ya no lo va a tener (un mensaje que no
# salio, o uno que Twilio no cobra): se deja de preguntar. Holgado, porque el
# cron de mantenimiento corre una vez por semana.
SE_RINDE = timedelta(days=30)


def configurado():
    return bool(getattr(settings, 'TWILIO_ACCOUNT_SID', '')
                and getattr(settings, 'TWILIO_AUTH_TOKEN', ''))


def _cliente():
    from twilio.rest import Client
    return Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)


def pendientes():
    """Los mensajes de Twilio a los que todavia les falta el precio."""
    ahora = timezone.now()
    filtro = Q()
    for prefijo in PREFIJOS_TWILIO:
        filtro |= Q(provider_id__startswith=prefijo)
    return (NotificationLog.objects
            .filter(filtro, channel__in=CANALES, costo__isnull=True,
                    created_at__lte=ahora - ESPERA,
                    created_at__gte=ahora - SE_RINDE))


def aplicar_precio(registro, mensaje):
    """
    Copia al renglon el precio que Twilio dio para el mensaje. Devuelve True si
    ya lo tenia. Twilio lo da en negativo ("-0.00790") porque es un cargo.
    """
    precio = getattr(mensaje, 'price', None)
    if precio in (None, ''):
        return False
    try:
        registro.costo = abs(Decimal(str(precio)))
    except InvalidOperation:
        return False
    registro.moneda = (getattr(mensaje, 'price_unit', '') or 'USD')[:3].upper()
    try:
        registro.segmentos = int(getattr(mensaje, 'num_segments', None) or 0) or None
    except (TypeError, ValueError):
        registro.segmentos = None
    registro.save(update_fields=['costo', 'moneda', 'segmentos'])
    return True


def completar_costos(limite=100):
    """
    Pregunta a Twilio el precio de los mensajes que aun no lo tienen.
    Devuelve `(con_precio, sin_precio_aun, errores)`.
    """
    if not configurado():
        return 0, 0, ['twilio_not_configured']
    try:
        cliente = _cliente()
    except Exception as e:  # la libreria `twilio` falta en este entorno
        logger.warning('No se pudo abrir el cliente de Twilio: %s', e)
        return 0, 0, [f'twilio: {e}']
    con_precio = sin_precio = 0
    errores = []
    for registro in pendientes().order_by('created_at')[:limite]:
        try:
            mensaje = cliente.messages(registro.provider_id).fetch()
        except Exception as e:  # la red o un SID que Twilio ya no tiene
            errores.append(f'{registro.provider_id}: {e}')
            logger.warning('No se pudo leer el precio de %s: %s', registro.provider_id, e)
            continue
        if aplicar_precio(registro, mensaje):
            con_precio += 1
        else:
            sin_precio += 1
    return con_precio, sin_precio, errores


def mes_de(texto):
    """'2026-12' -> (inicio, fin) del mes en la zona de la plataforma; None si no sirve."""
    try:
        anio, mes = (int(x) for x in texto.split('-'))
        inicio = timezone.make_aware(datetime(anio, mes, 1))
    except (ValueError, AttributeError):
        return None
    fin = timezone.make_aware(datetime(anio + (mes == 12), mes % 12 + 1, 1))
    return inicio, fin


def consumo(inicio, fin):
    """
    Un renglon por empresa con lo que mando en el periodo, por canal.

    Se cuentan los que salieron hacia el proveedor (no los omitidos): un
    mensaje que fallo despues de aceptarse tambien puede cobrarse.
    """
    base = (NotificationLog.objects
            .filter(created_at__gte=inicio, created_at__lt=fin, channel__in=CANALES)
            .exclude(status='SKIPPED'))
    filas = {}
    # Sin `order_by()` el orden por fecha del modelo se mete en el GROUP BY.
    for fila in (base.order_by().values('tenant_id', 'channel')
                 .annotate(mensajes=Count('id'), suma_costo=Sum('costo'),
                           suma_segmentos=Sum('segmentos'),
                           sin_costo=Count('id', filter=Q(costo__isnull=True)))):
        t = filas.setdefault(fila['tenant_id'], {
            'WHATSAPP': None, 'SMS': None, 'costo': Decimal('0'), 'sin_costo': 0})
        # Con otro nombre que los campos: Django no deja que un total se
        # llame igual que la columna que suma.
        fila['costo'] = fila.pop('suma_costo')
        fila['segmentos'] = fila.pop('suma_segmentos')
        t[fila['channel']] = fila
        t['costo'] += fila['costo'] or Decimal('0')
        t['sin_costo'] += fila['sin_costo']
    nombres = dict(Tenant.objects.filter(pk__in=[k for k in filas if k])
                   .values_list('pk', 'name'))
    resultado = []
    for tenant_id, t in filas.items():
        t['tenant_id'] = tenant_id
        t['nombre'] = nombres.get(tenant_id) or str(_('No company (tests)'))
        resultado.append(t)
    resultado.sort(key=lambda t: (-t['costo'], t['nombre']))
    total = {
        'mensajes': sum((t['WHATSAPP'] or {}).get('mensajes', 0) + (t['SMS'] or {}).get('mensajes', 0)
                        for t in resultado),
        'costo': sum((t['costo'] for t in resultado), Decimal('0')),
        'sin_costo': sum(t['sin_costo'] for t in resultado),
    }
    return resultado, total
