"""
Avisos por Telegram: un canal gratis que no depende de Meta.

Es un bot de Telegram de la plataforma (RDL360). Telegram no cobra por
mensaje ni pide aprobar plantillas; solo exige que la persona le hable primero
al bot, y eso es justo el consentimiento: nadie recibe nada que no haya pedido.

Es un canal **de la persona**, como el push, no del cliente como el correo o el
SMS. Suena con los mismos avisos que el push y con las mismas casillas de la
ficha del cliente (`push_on_create`, `push_on_message`,
`push_cliente_on_create`); `avisos_push` llama aqui despues de mandar el suyo.

Como se conecta:

1. En Mi cuenta, «Conectar Telegram» crea un `EnlaceTelegram` con un codigo
   y lleva a `https://t.me/<bot>?start=<codigo>`.
2. La persona pulsa *Iniciar* en Telegram. Telegram le manda al WMS
   `/start <codigo>` por el webhook (`vista_webhook`), y el WMS guarda el chat.
3. Desde ahi le llegan los avisos. Si escribe `/stop`, si bloquea al bot o si
   pulsa «Desconectar» en Mi cuenta, deja de recibirlos.

Configuracion en Render: `TELEGRAM_BOT_TOKEN` y `TELEGRAM_BOT_USERNAME`, los
dos los da @BotFather al crear el bot. El webhook se registra solo en cada
despliegue (`python manage.py telegram_webhook`, en `build.sh`). Sin token no
se manda nada y todo lo demas sigue igual.
"""
import hashlib
import hmac
import html
import json
import logging
import secrets

from django.conf import settings
from django.http import HttpResponse, HttpResponseForbidden
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import EnlaceTelegram, UserProfile

logger = logging.getLogger(__name__)

TELEGRAM = 'TELEGRAM'
API = 'https://api.telegram.org/bot{token}/{metodo}'


def _ya_no_existe(codigo, descripcion):
    """
    Si Telegram dice que ya no se le puede escribir a esa persona: la bloqueo
    (403) o el chat ya no existe. Otros 400 son errores del mensaje, no de ella.
    """
    return codigo == 403 or (codigo == 400 and 'chat not found' in str(descripcion).lower())


def token():
    return (getattr(settings, 'TELEGRAM_BOT_TOKEN', '') or '').strip()


def nombre_del_bot():
    return (getattr(settings, 'TELEGRAM_BOT_USERNAME', '') or '').strip().lstrip('@')


def configurado():
    return bool(token() and nombre_del_bot())


def secreto():
    """
    La contrasena que Telegram manda en cada llamada al webhook, para saber
    que es el y no cualquiera. Sale del token, asi no hay otra variable que
    poner en Render.
    """
    return hashlib.sha256(('webhook:' + token()).encode()).hexdigest()[:48]


def url_del_webhook():
    return settings.SITE_BASE_URL.rstrip('/') + '/webhooks/telegram/'


def _api(metodo, **datos):
    """
    Llama a la API del bot. Devuelve `(ok, resultado o descripcion, codigo)`.
    Nunca propaga: un Telegram caido no puede tumbar lo que lo llamo.
    """
    import requests
    try:
        r = requests.post(API.format(token=token(), metodo=metodo), json=datos, timeout=10)
        cuerpo = r.json()
    except Exception as e:  # la red, o una respuesta que no es JSON
        return False, str(e), None
    if cuerpo.get('ok'):
        return True, cuerpo.get('result'), r.status_code
    return False, cuerpo.get('description', ''), cuerpo.get('error_code', r.status_code)


def poner_webhook():
    """
    Le dice a Telegram a donde mandar lo que le escriben al bot. Sin tirar lo
    que tenga guardado: un *Iniciar* que se pulso antes de registrar el webhook
    llega al registrarlo, y esa persona queda conectada sin repetirlo.
    """
    return _api('setWebhook', url=url_del_webhook(), secret_token=secreto(),
                allowed_updates=['message'], drop_pending_updates=False)


# Si este proceso ya comprobo que el webhook esta puesto.
_webhook_listo = False


def asegurar_webhook():
    """
    Registra el webhook si Telegram no lo tiene. El despliegue ya lo hace
    (`telegram_webhook` en `build.sh`), pero si ese paso no corrio, sin esto
    nadie podria conectarse: el *Iniciar* se quedaria en Telegram. Pregunta
    una vez por proceso, no en cada visita.
    """
    global _webhook_listo
    if _webhook_listo or not configurado():
        return
    ok, info, _codigo = _api('getWebhookInfo')
    if ok and (info or {}).get('url') == url_del_webhook():
        _webhook_listo = True
        return
    ok, resultado, codigo = poner_webhook()
    if ok:
        _webhook_listo = True
    else:
        logger.error('No se pudo registrar el webhook de Telegram: %s %s', codigo, resultado)


# ── EL ENLACE CON CADA PERSONA ────────────────────────────────────────────────

def enlace_de(usuario):
    """El enlace ya conectado de esa persona, o None."""
    return (EnlaceTelegram.objects
            .filter(user=usuario, chat_id__isnull=False).first())


def pendiente_de(usuario):
    """La conexion que esa persona empezo y aun no termina en Telegram, o None."""
    return (EnlaceTelegram.objects
            .filter(user=usuario, chat_id__isnull=True, codigo__isnull=False).first())


def url_con_codigo(codigo):
    return f'https://t.me/{nombre_del_bot()}?start={codigo}'


def qr_svg(texto):
    """
    El QR de la direccion, en SVG para pegarlo en la pagina: se escanea con la
    camara del telefono desde la pantalla de la computadora, y asi no hace
    falta tener Telegram en la computadora.
    """
    import io
    import qrcode
    import qrcode.image.svg
    imagen = qrcode.make(texto, image_factory=qrcode.image.svg.SvgPathImage,
                         box_size=10, border=2)
    salida = io.BytesIO()
    imagen.save(salida)
    svg = salida.getvalue().decode()
    svg = svg[svg.index('<svg'):]
    # Tamano de pantalla y no de impresion (viene en mm).
    return svg.replace('width="', 'data-w="', 1).replace('height="', 'data-h="', 1)               .replace('<svg', '<svg width="200" height="200" role="img"', 1)


def url_para_conectar(usuario):
    """
    La direccion que abre el bot con un codigo nuevo de esa persona. Cada vez
    uno nuevo: un codigo que se quedo en otro lado ya no sirve.
    """
    asegurar_webhook()
    enlace, _creado = EnlaceTelegram.objects.get_or_create(user=usuario)
    enlace.codigo = secrets.token_urlsafe(18)
    enlace.save(update_fields=['codigo'])
    return url_con_codigo(enlace.codigo)


def desconectar(usuario):
    EnlaceTelegram.objects.filter(user=usuario).delete()


def _idioma_de(usuario, sugerido=''):
    perfil = UserProfile.objects.filter(user=usuario).select_related('customer').first()
    if perfil and perfil.language:
        return perfil.language
    if perfil and perfil.customer_id and getattr(perfil.customer, 'language', ''):
        return perfil.customer.language
    return sugerido


# ── EL ENVIO ──────────────────────────────────────────────────────────────────

def _texto(datos):
    """El aviso de push hecho mensaje: titulo en negritas, cuerpo y enlace."""
    partes = [f"<b>{html.escape(datos.get('title', ''))}</b>"]
    if datos.get('body'):
        partes.append(html.escape(datos['body']))
    if datos.get('url'):
        destino = settings.SITE_BASE_URL.rstrip('/') + datos['url']
        partes.append(f'<a href="{html.escape(destino)}">{html.escape(_("Open in the WMS"))}</a>')
    return '\n'.join(partes)


def enviar(enlace, texto):
    """
    Manda un mensaje a esa persona. Devuelve `None` si salio, o el error. Si
    Telegram dice que ya no se le puede escribir, el enlace se borra.
    """
    ok, resultado, codigo = _api('sendMessage', chat_id=enlace.chat_id, text=texto,
                                 parse_mode='HTML', disable_web_page_preview=True)
    if ok:
        enlace.last_ok_at = timezone.now()
        enlace.save(update_fields=['last_ok_at'])
        return None
    if _ya_no_existe(codigo, resultado):
        enlace.delete()
    return f'{codigo or ""} {resultado}'.strip()


def mandar(destinatarios, componer):
    """
    Lo mismo que `avisos_push.mandar`, por Telegram: `destinatarios` es una
    lista de `(usuario, idioma)` y `componer(idioma, es_movil)` da el aviso.
    Devuelve `(a_quien_llego, errores)`.
    """
    from .notifications import en_idioma

    idioma_de = {u.pk: idioma for u, idioma in destinatarios}
    llego, errores = [], []
    enlaces = (EnlaceTelegram.objects
               .filter(user_id__in=list(idioma_de), chat_id__isnull=False)
               .select_related('user'))
    for enlace in enlaces:
        with en_idioma(idioma_de.get(enlace.user_id, '')):
            texto = _texto(componer(idioma_de.get(enlace.user_id, ''), True))
        error = enviar(enlace, texto)
        if error:
            errores.append(error)
            logger.warning('Telegram a %s fallo: %s', enlace.user, error)
        else:
            llego.append(enlace.user.username)
    return llego, errores


def avisar(operation, customer, evento, destinatarios, componer, titulo,
           triggered_by=None):
    """
    Manda el aviso a los que tienen Telegram conectado y deja su renglon en la
    bitacora. Si ninguno lo tiene, no deja nada: la mayoria no lo usa, y un
    renglon omitido por cada aviso solo llenaria la bitacora.
    """
    from .notifications import FAILED, SENT, log_notification

    if not configurado() or not destinatarios:
        return False
    usuarios = [u.pk for u, _idioma in destinatarios]
    if not EnlaceTelegram.objects.filter(user_id__in=usuarios, chat_id__isnull=False).exists():
        return False
    llego, errores = mandar(destinatarios, componer)
    log_notification(operation, customer, TELEGRAM, evento,
                     SENT if llego else FAILED,
                     recipient=', '.join(llego), subject=titulo,
                     detail='; '.join(errores[:3]), triggered_by=triggered_by)
    return bool(llego)


def mandar_prueba(usuario):
    """Un mensaje de prueba a quien lo pide. Devuelve el error o None."""
    enlace = enlace_de(usuario)
    if enlace is None:
        return _('Telegram is not connected.')
    from .notifications import en_idioma
    with en_idioma(_idioma_de(usuario)):
        texto = _texto({
            'title': _('Test notification'),
            'body': _('If you can read this, WMS notices reach you on Telegram.'),
        })
    return enviar(enlace, texto)


# ── LO QUE LE ESCRIBEN AL BOT ─────────────────────────────────────────────────

def _contestar(chat_id, texto):
    _api('sendMessage', chat_id=chat_id, text=texto, parse_mode='HTML')


def atender(update):
    """
    Lo que hace el bot con un mensaje. Solo entiende `/start <codigo>`, que
    conecta a la persona, y `/stop`, que la desconecta; a todo lo demas
    contesta como se conecta.
    """
    from .notifications import en_idioma

    mensaje = update.get('message') or {}
    chat = mensaje.get('chat') or {}
    if chat.get('type') != 'private' or not chat.get('id'):
        return
    chat_id = chat['id']
    de = mensaje.get('from') or {}
    sugerido = 'es' if str(de.get('language_code', '')).startswith('es') else 'en'
    texto = (mensaje.get('text') or '').strip()

    if texto.startswith('/start') and len(texto.split()) == 2:
        codigo = texto.split()[1]
        enlace = EnlaceTelegram.objects.filter(codigo=codigo).select_related('user').first()
        if enlace is not None:
            enlace.chat_id = chat_id
            enlace.nombre = ('@' + de['username']) if de.get('username') else (de.get('first_name') or '')[:100]
            enlace.codigo = None
            enlace.conectado_at = timezone.now()
            enlace.save()
            perfil = (UserProfile.objects.filter(user=enlace.user)
                      .select_related('tenant').first())
            empresa = perfil.tenant.name if perfil and perfil.tenant else 'WMS'
            with en_idioma(_idioma_de(enlace.user, sugerido)):
                _contestar(chat_id, _(
                    'Done: WMS notices from %(empresa)s for user %(usuario)s will '
                    'arrive here. To stop them, send /stop or disconnect Telegram '
                    'in My account.') % {
                        'empresa': html.escape(empresa),
                        'usuario': html.escape(enlace.user.username)})
            return
        with en_idioma(sugerido):
            _contestar(chat_id, _('That link has expired. Open My account in the WMS and '
                                  'press «Connect Telegram» again.'))
        return

    if texto.startswith('/stop'):
        borrados, _detalle = EnlaceTelegram.objects.filter(chat_id=chat_id).delete()
        with en_idioma(sugerido):
            _contestar(chat_id, _('Done: you will not receive WMS notices here anymore.')
                       if borrados else _('This chat was not receiving WMS notices.'))
        return

    with en_idioma(sugerido):
        _contestar(chat_id, _('This bot only sends WMS notices. To connect, open My account '
                              'in the WMS and press «Connect Telegram». If this chat opens '
                              'without the Start button, copy the message with your code '
                              'that My account shows and send it here.'))


@csrf_exempt
@require_POST
def vista_webhook(request):
    """
    Lo que Telegram manda cuando alguien le escribe al bot. Siempre contesta
    200 salvo que no sea Telegram: con otro codigo, Telegram reintenta el
    mismo mensaje una y otra vez.
    """
    if not configurado():
        return HttpResponse(status=404)
    recibido = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    if not hmac.compare_digest(recibido, secreto()):
        return HttpResponseForbidden()
    try:
        atender(json.loads(request.body or b'{}'))
    except Exception:
        logger.exception('Fallo al atender un mensaje de Telegram')
    return HttpResponse('ok')
