"""
Envío de avisos al cliente (Tenant nivel 2) con bitácora de lo que se envió.

Antes esto vivía suelto dentro de `views.py`: el correo del alta salía siempre,
el WhatsApp dependía de un checkbox y ninguno de los dos dejaba constancia —
`_send_whatsapp` incluso se tragaba la excepción entera, así que un envío
fallido era indistinguible de uno exitoso. Aquí todo pasa por el mismo camino:
se resuelve el cliente, se consultan sus preferencias, se envía, y salga bien o
mal queda un renglón en `NotificationLog`.
"""
import functools
import logging
import threading
from datetime import timedelta
from email.utils import formataddr

from django import db
from django.conf import settings
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils import translation
from django.utils.translation import gettext as _

from .models import (Catalog, NotificationLog, UserProfile,
                     LADO_TENANT, LADO_CLIENTE)
from .utils import (datos_del_emisor, generar_pdf_factura,
                    generate_pdf_report, nombre_corto, operation_digital_url,
                    tenant_public_url)

logger = logging.getLogger(__name__)

# Canales
EMAIL    = 'EMAIL'
WHATSAPP = 'WHATSAPP'
PUSH     = 'PUSH'

# Eventos
EVENT_CREATED   = 'OPERATION_CREATED'
EVENT_RELEASED  = 'GOODS_RELEASED'
EVENT_DOCUMENTS = 'DOCUMENTS_ADDED'
EVENT_MANUAL    = 'MANUAL'
EVENT_MESSAGE   = 'CHAT_MESSAGE'
EVENT_PEDIMENTO_REVIEW = 'PEDIMENTO_REVIEW'
EVENT_PEDIMENTO_APPROVED = 'PEDIMENTO_APPROVED'
EVENT_PEDIMENTO_CORRECTIONS = 'PEDIMENTO_CORRECTION'
EVENT_CRUCE_POR_CONFIRMAR = 'CROSSING_TO_CONFIRM'
EVENT_CRUCE_CONFIRMADO = 'CROSSING_CONFIRMED'

# Estados
SENT    = 'SENT'
FAILED  = 'FAILED'
SKIPPED = 'SKIPPED'


# ── EL IDIOMA DE QUIEN LO RECIBE ──────────────────────────────────────────────
# Un correo y un PDF no se escriben en el idioma de quien los manda, sino en el
# del que los lee. El operador que captura una entrada a las tres de la manana
# no tiene por que acordarse de en que idioma habla cada cliente, asi que el
# idioma vive en la ficha del cliente y esto lo aplica al componer.


def idioma_del_cliente(customer):
    """El idioma de la ficha, o cadena vacia para el de la casa."""
    return getattr(customer, 'language', '') or ''


def en_idioma(codigo):
    """
    Context manager que compone un texto en el idioma pedido.

    Vacio significa el idioma de la casa, no "el que este puesto": si se deja
    correr el de la peticion, un correo escrito por un operador que trabaja en
    ingles le llegaria en ingles a un cliente que no lo eligio.
    """
    return translation.override(codigo or settings.LANGUAGE_CODE)


def en_el_idioma_de(customer):
    """
    Lo mismo, para el cliente al que se le escribe.

    Envuelve la composicion --el asunto, el cuerpo y el PDF adjunto--, no el
    envio: para cuando el envio ocurre, el idioma puesto es el del usuario que
    apreto el boton, y el correo saldria mitad en uno y mitad en otro.
    """
    return en_idioma(idioma_del_cliente(customer))


# ── RESOLUCIÓN DE CLIENTE Y DESTINATARIOS ─────────────────────────────────────

# Como se llama cada tipo de operacion en un correo o un WhatsApp, que es donde
# lo lee el cliente. Antes era un `if` de dos ramas: cualquier tipo que no fuera
# ENTRY se anunciaba como "Salida de Mercancias", de modo que una revision --que
# no saca nada de la bodega-- le habria dicho al cliente que su carga se fue.
NOMBRE_DEL_TIPO = {
    'ENTRY': ('Goods Receipt', 'Goods Receipt'),
    'EXIT':  ('Goods Dispatch', 'Goods Dispatch'),
    'TD':    ('Transfer', 'Transfer'),
    'RD':    ('Goods Inspection', 'Inspection'),
}


def nombre_del_tipo(operation_type, corto=False):
    # Se traduce al llamar y no al definir el diccionario: el idioma que manda
    # es el del cliente al que se le escribe, y ese no se sabe al importar.
    largo, breve = NOMBRE_DEL_TIPO.get(operation_type, ('Operation', 'Operation'))
    return _(breve) if corto else _(largo)


def resolve_customer(operation):
    """
    Entrada de catálogo del cliente de la operación.

    La operación puede apuntar al catálogo por FK o traer solo el nombre escrito
    a mano; en ese segundo caso se busca por nombre **dentro del tenant**. El
    `get_customer_email_raw()` del modelo hace esa misma búsqueda sin filtrar por
    tenant, lo que podía sacar el correo de un cliente homónimo de otra empresa.
    """
    if operation.customer_id:
        return operation.customer
    name = (operation.customer_name_manual or '').strip()
    if not name:
        return None
    return Catalog.objects.filter(
        tenant=operation.tenant, category='CUSTOMER',
        name__iexact=name, active=True).first()


def email_recipients(customer):
    """
    Correos del cliente: los del catálogo más los de sus usuarios con login.

    El alta de cliente nivel 2 (`create_customer`) crea un `User` con su propio
    correo; hasta ahora ese correo no recibía nada porque el envío miraba solo
    `contact_email`. Se devuelven en orden y sin repetidos, comparando sin
    distinguir mayúsculas.
    """
    if not customer:
        return []

    recipients, seen = [], set()

    def add(addr):
        # En minusculas: un correo capturado en mayusculas truena el envio en
        # Resend (modo de prueba) aunque sea la misma direccion.
        addr = (addr or '').strip().lower()
        if addr and addr.lower() not in seen:
            seen.add(addr.lower())
            recipients.append(addr)

    for addr in (customer.contact_email or '').split(','):
        add(addr)

    profiles = UserProfile.objects.filter(
        customer=customer, role='customer', user__is_active=True
    ).select_related('user')
    for profile in profiles:
        add(profile.user.email)

    return recipients


def whatsapp_number(customer):
    return (customer.whatsapp or '').strip() if customer else ''


def remitente_de(tenant):
    """
    El `from` y el `reply_to` de un correo que una empresa manda a su cliente.

    Devuelve la pareja. El correo sale del dominio de la plataforma -- es el
    unico verificado, y verificar el de cada empresa es un tramite de DNS con
    su gente de sistemas -- pero lo que el cliente lee en la bandeja es el
    nombre de su proveedor, no el nuestro: el nombre visible es texto libre y
    no necesita verificar nada.

    El Reply-To es la otra mitad y la que mas se nota: sin el, un cliente que
    conteste un aviso le escribe a un buzon que nadie abre. Con el, le escribe
    a su proveedor. Sale de `Tenant.reply_to_email`, que se captura en la ficha
    de la empresa.

    Sin empresa -- o antes de que nadie configure nada -- queda el remitente de
    siempre y ningun Reply-To, que es como funcionaba esto hasta ahora.

    Si la empresa tiene dominio propio verificado en Resend, la direccion es la
    suya (`avisos@dysergroup.com`) en vez de la de la plataforma. Mientras no
    este verificado se sigue con la de la plataforma: un remitente sin
    verificar lo rechaza Resend y el aviso no llegaria. Ver
    `warehouse/dominios_de_correo.py`.
    """
    direccion = getattr(settings, 'NOTIFICATIONS_FROM_EMAIL', None)         or settings.DEFAULT_FROM_EMAIL
    if tenant is None:
        return direccion, []
    from .dominios_de_correo import remitente_propio
    direccion = remitente_propio(tenant) or direccion
    # Sin direccion configurada no hay nada que adornar: Django pondra el
    # remitente por defecto y anteponerle un nombre aqui seria inventarse una
    # cabecera a medias.
    if direccion:
        direccion = formataddr((tenant.name, direccion))
    responder = (tenant.reply_to_email or '').strip()
    return direccion, ([responder] if responder else [])


def get_cc_emails(tenant):
    cc = []
    for e in Catalog.objects.filter(category='CC_EMAIL', active=True, tenant=tenant).exclude(
            contact_email__isnull=True).exclude(contact_email=''):
        for addr in e.contact_email.split(','):
            addr = addr.strip().lower()
            if addr:
                cc.append(addr)
    return cc


def build_subject(operation):
    parts = []
    customer = operation.get_customer_display()
    if customer and customer != '—':
        parts.append(customer)
    if operation.po_order:
        parts.append(f"PO: {operation.po_order}")
    parts.append(operation.tenant.name if operation.tenant else 'WMS')
    parts.append(nombre_del_tipo(operation.operation_type))
    if operation.custom_id:
        parts.append(str(operation.custom_id))
    return ' | '.join(parts)


# ── BLINDAJE ──────────────────────────────────────────────────────────────────

def _never_breaks(default):
    """
    Un fallo avisando no puede tumbar lo que se estaba registrando.

    Guardar la operación es lo importante; el aviso es secundario. El error se
    loguea entero (con traza) y se devuelve como resultado para que la vista lo
    pinte, pero nunca sube hasta convertirse en un 500 que le borre el trabajo
    al operador.

    `default` puede ser un valor o una función que recibe la excepción.
    """
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                logger.exception('Fallo inesperado notificando en %s', fn.__name__)
                return default(e) if callable(default) else default
        return wrapper
    return decorator


# ── FUERA DE LA PETICIÓN ──────────────────────────────────────────────────────

def en_segundo_plano(fn, *args, **kwargs):
    """
    Manda un aviso sin que la pantalla lo espere.

    Se midió con el correo tal como está hoy: escribir un mensaje del chat
    costaba **diez segundos justos** —el `EMAIL_TIMEOUT`— porque el envío iba
    dentro de la petición y el hilo no se repintaba hasta que el servidor de
    correo terminaba de no contestar. Y no era solo el primer mensaje: la espera
    de 15 minutos que calla los avisos seguidos solo cuenta cuando el envío salió
    bien, así que cada mensaje volvía a intentarlo y volvía a costar diez
    segundos.

    **No sirve para todos los avisos.** El alta de una operación le dice al
    operador en pantalla si el correo salió o falló; mandarlo aparte convertiría
    ese aviso en una mentira. Esto es para los envíos cuyo resultado no se está
    mirando —hoy, el del chat—, donde lo único que la espera consigue es que la
    pantalla se quede quieta.

    El hilo **no** es `daemon`: si el servidor se está apagando, conviene que
    espere a que el aviso salga en vez de matarlo a medias. La conexión a la
    base se cierra al terminar porque cada hilo abre la suya, y dejarlas
    abiertas es quedarse sin cupo en el servidor de base de datos.
    """
    if not getattr(settings, 'AVISOS_EN_HILO', True):
        return fn(*args, **kwargs)

    # No todo lo que se puede llamar tiene nombre: un `partial` no lo tiene, y
    # un doble de prueba tampoco. El nombre es para leer un log y un volcado de
    # hilos, asi que no puede ser lo que reviente el aviso.
    como_se_llama = getattr(fn, '__name__', repr(fn))

    def tarea():
        try:
            fn(*args, **kwargs)
        except Exception:
            logger.exception('Fallo avisando en segundo plano desde %s', como_se_llama)
        finally:
            db.connections.close_all()

    hilo = threading.Thread(target=tarea, name='aviso-%s' % como_se_llama)
    hilo.start()
    return hilo


# ── BITÁCORA ──────────────────────────────────────────────────────────────────

def log_notification(operation, customer, channel, event, status,
                     recipient='', subject='', detail='', triggered_by=None,
                     tenant=None, provider_id=''):
    """
    Deja constancia de un envío. Nunca propaga: una bitácora rota no puede
    impedir que se registre la operación que la originó.

    `tenant` se pasa a mano en lo que no nace de una operación —hoy, la factura
    que la plataforma le manda a una empresa—. Sin él, ese renglón quedaría sin
    empresa y no se podría filtrar en la bitácora de envíos, que es para lo que
    se mira.

    `provider_id` es el id que Resend le dio al correo; sin él, el aviso de
    rebote que llegue después no tiene a qué renglón pegarse.
    """
    try:
        return NotificationLog.objects.create(
            tenant=(getattr(operation, 'tenant', None) if operation else None) or tenant,
            operation=operation,
            operation_custom_id=(operation.custom_id or '') if operation else '',
            customer=customer,
            channel=channel,
            event=event,
            status=status,
            recipient=(recipient or '')[:500],
            subject=(subject or '')[:300],
            detail=detail or '',
            triggered_by=triggered_by if (triggered_by and triggered_by.pk) else None,
            provider_id=(provider_id or '')[:100],
        )
    except Exception:
        logger.exception('No se pudo registrar la notificacion en NotificationLog')
        return None


# ── ENVÍO ─────────────────────────────────────────────────────────────────────

def enviar_y_registrar(correo, event, tenant=None, customer=None,
                       triggered_by=None):
    """
    Manda un correo ya armado y deja su renglón en la bitácora, salga o no.

    Es para los envíos que no nacen de una operación —el informe, la hoja de
    impuestos, la recuperación de contraseña— y que por eso no pasaban por
    `_deliver_email`: salían sin dejar rastro, y el aviso de rebote que manda
    Resend no tenía a qué renglón pegarse.

    **Si falla, la excepción sigue subiendo** después de anotarla. Cada vista
    que llama a esto ya sabe qué decirle a quien pulsó el botón, y ese mensaje
    no debe cambiar por registrar el envío.
    """
    destinatarios = ', '.join(list(correo.to) + list(correo.cc or []))
    try:
        correo.send()
    except Exception as e:
        log_notification(None, customer, EMAIL, event, FAILED,
                         recipient=destinatarios, subject=correo.subject,
                         detail=str(e), triggered_by=triggered_by, tenant=tenant)
        raise
    log_notification(None, customer, EMAIL, event, SENT,
                     recipient=destinatarios, subject=correo.subject,
                     triggered_by=triggered_by, tenant=tenant,
                     provider_id=getattr(correo, 'resend_id', ''))


# Tope por archivo adjunto. Los expedientes traen fotos y hasta video, y un
# correo de 40 MB lo rechaza cualquier servidor; además leerlo entero en memoria
# en un plan chico es la forma rápida de quedarse sin RAM.
MAX_ATTACHMENT_MB = 5


def _attach_documents(email, operation):
    """
    Adjunta los archivos del expediente leyéndolos del storage.

    La versión anterior usaba `attach_file(doc.file.path)`, y `path` **no existe
    cuando los archivos viven en R2**: lanzaba NotImplementedError que un
    `except: pass` se tragaba. Resultado: desde la mudanza a R2 los correos
    salían sin los documentos y nadie se enteró. Hay que leer el contenido, que
    es lo que funciona con cualquier backend de almacenamiento.
    """
    limite = getattr(settings, 'EMAIL_MAX_ATTACHMENT_MB', MAX_ATTACHMENT_MB) * 1024 * 1024

    for doc in operation.documents.all():
        nombre = doc.original_name or (doc.file.name or '').rsplit('/', 1)[-1]
        try:
            if doc.file.size > limite:
                logger.info('Documento %s omitido del correo por tamaño (%s bytes)',
                            doc.pk, doc.file.size)
                continue
            doc.file.open('rb')
            try:
                contenido = doc.file.read()
            finally:
                doc.file.close()
            email.attach(nombre, contenido)
        except Exception:
            logger.warning('No se pudo adjuntar el documento %s (%s)', doc.pk, nombre)

# El Content-ID con el que la plantilla pide el logo: `<img src="cid:...">`.
LOGO_CID = 'logo-empresa'


def logo_para_correo(tenant):
    """
    El logo de la empresa listo para ir dentro del correo: `(bytes, nombre)`.

    Va **incrustado** (inline, por Content-ID) y no como enlace porque el
    almacen es privado: una URL firmada caduca y el correo se queda sin logo en
    cuanto alguien lo vuelve a abrir una semana despues. Incrustado, ademas,
    Outlook lo enseña sin que el cliente tenga que pulsar "descargar imagenes".

    Devuelve None sin empresa, sin logo o si el almacen no contesta: un aviso
    sin logo sale igual.
    """
    archivo = getattr(tenant, 'logo', None) if tenant else None
    if not archivo:
        return None
    try:
        archivo.open('rb')
        try:
            contenido = archivo.read()
        finally:
            archivo.close()
    except Exception:
        logger.warning('No se pudo leer el logo de %s para el correo',
                       getattr(tenant, 'name', '—'))
        return None
    return contenido, (archivo.name or 'logo.png').rsplit('/', 1)[-1]


def _adjuntar_logo(email, logo):
    """Mete el logo como imagen inline con el Content-ID que pide la plantilla."""
    from email.mime.image import MIMEImage
    contenido, nombre = logo
    ext = nombre.rsplit('.', 1)[-1].lower() if '.' in nombre else 'png'
    imagen = MIMEImage(contenido, _subtype={'jpg': 'jpeg'}.get(ext, ext))
    imagen.add_header('Content-ID', f'<{LOGO_CID}>')
    imagen.add_header('Content-Disposition', 'inline', filename=nombre)
    email.attach(imagen)


def _contexto_del_reporte(operation, message_body=''):
    """
    Lo que `report_email.html` necesita, y el logo que hay que incrustar.

    Las dos cosas salen juntas porque van atadas: la plantilla solo pide el
    `cid:` del logo si de verdad se va a adjuntar; un `cid:` sin imagen pinta un
    recuadro roto en el encabezado.

    En una entrada lleva ademas el enlace para subir la factura y los
    documentos (ver `carga_por_enlace.py`).
    """
    from .carga_por_enlace import dias_de_vigencia, enlace_para_subir

    logo = logo_para_correo(operation.tenant)
    contexto = {
        'operation': operation,
        'message_body': message_body,
        'logo_cid': LOGO_CID if logo else '',
    }
    if operation.operation_type == 'ENTRY' and operation.pk:
        contexto['enlace_documentos'] = enlace_para_subir(operation)
        contexto['dias_del_enlace'] = dias_de_vigencia()
    return contexto, logo


def _deliver_email(operation, customer, event, recipients, subject, html_body,
                   pdf=None, attach_documents=False, triggered_by=None,
                   logo=None):
    """Manda el correo y registra el resultado. Devuelve (enviado, error)."""
    if not recipients:
        log_notification(operation, customer, EMAIL, event, SKIPPED,
                         subject=subject, detail='no_recipient', triggered_by=triggered_by)
        return False, 'no_email'

    joined = ', '.join(recipients)
    tenant = operation.tenant if operation else None
    de, responder = remitente_de(tenant)
    try:
        email = EmailMessage(
            subject=subject,
            body=html_body,
            to=recipients,
            cc=get_cc_emails(tenant) if operation else [],
            from_email=de,
            reply_to=responder,
        )
        email.content_subtype = 'html'
        if logo:
            _adjuntar_logo(email, logo)
        if pdf is not None:
            email.attach(f'{operation.custom_id}.pdf', pdf, 'application/pdf')
        if attach_documents and operation:
            _attach_documents(email, operation)
        email.send()
    except Exception as e:
        log_notification(operation, customer, EMAIL, event, FAILED,
                         recipient=joined, subject=subject, detail=str(e),
                         triggered_by=triggered_by)
        logger.warning('Fallo el envio de correo de %s: %s',
                       getattr(operation, 'custom_id', '—'), e)
        return False, str(e)

    log_notification(operation, customer, EMAIL, event, SENT,
                     recipient=joined, subject=subject, triggered_by=triggered_by,
                     provider_id=getattr(email, 'resend_id', ''))
    return True, None


def sid_de(mensaje):
    """El SID que Twilio le dio al mensaje, o '' si no vino uno."""
    sid = getattr(mensaje, 'sid', '')
    return sid if isinstance(sid, str) else ''


def _deliver_whatsapp(operation, customer, event, number, body, triggered_by=None):
    """Manda el WhatsApp y registra el resultado. Devuelve (enviado, error)."""
    if not number:
        log_notification(operation, customer, WHATSAPP, event, SKIPPED,
                         detail='no_recipient', triggered_by=triggered_by)
        return False, 'no_number'

    sid   = getattr(settings, 'TWILIO_ACCOUNT_SID', '')
    token = getattr(settings, 'TWILIO_AUTH_TOKEN', '')
    from_ = getattr(settings, 'TWILIO_WHATSAPP_FROM', '')
    if not (sid and token and from_):
        # Antes esto era un `return` silencioso: quien miraba la pantalla creía
        # que el mensaje había salido.
        log_notification(operation, customer, WHATSAPP, event, SKIPPED,
                         recipient=number, detail='twilio_not_configured',
                         triggered_by=triggered_by)
        return False, 'twilio_not_configured'

    try:
        from twilio.rest import Client
        mensaje = Client(sid, token).messages.create(
            body=body, from_=from_, to=f'whatsapp:{number}')
    except Exception as e:
        log_notification(operation, customer, WHATSAPP, event, FAILED,
                         recipient=number, detail=str(e), triggered_by=triggered_by)
        # `twilio` faltó meses en producción y el `except: pass` de la versión
        # anterior escondió el ModuleNotFoundError todo ese tiempo.
        logger.warning('Fallo el envio de WhatsApp de %s: %s',
                       getattr(operation, 'custom_id', '—'), e)
        return False, str(e)

    # El SID de Twilio es con lo que despues se pregunta cuanto costo.
    log_notification(operation, customer, WHATSAPP, event, SENT,
                     recipient=number, triggered_by=triggered_by,
                     provider_id=sid_de(mensaje))
    return True, None


# ── CUERPOS DE MENSAJE ────────────────────────────────────────────────────────

def _whatsapp_body(operation, event):
    tenant_name = operation.tenant.name if operation.tenant else 'WMS'
    if event == EVENT_RELEASED:
        titulo = _('Goods released')
    elif event == EVENT_DOCUMENTS:
        titulo = _('New documents')
    else:
        titulo = nombre_del_tipo(operation.operation_type, corto=True)

    return (f"*{tenant_name.upper()} — {titulo}*\n"
            f"{_('ID')}: {operation.custom_id}\n"
            f"{_('Date')}: {operation.date}\n"
            f"{_('Customer')}: {operation.get_customer_display()}\n"
            f"{_('Shipper')}: {operation.get_shipper_display()}\n"
            f"{_('PO / Order')}: {operation.po_order or '—'}\n"
            f"{_('Description')}: {operation.description or '—'}\n"
            f"{_('Bundles')}: {operation.bundle_qty or '—'}\n"
            f"{_('Weight')}: {operation.weight_lbs or '—'} LBS")


def _event_email_body(operation, event, extra=None):
    return render_to_string('warehouse/email/event_email.html', {
        'operation': operation,
        'event': event,
        'tenant_name': operation.tenant.name if operation.tenant else 'WMS',
        'digital_url': operation_digital_url(operation, '/dashboard/'),
        'extra': extra or {},
    })


# ── EVENTOS ───────────────────────────────────────────────────────────────────

@_never_breaks(lambda e: (False, str(e)))
def notify_operation_created(operation, triggered_by=None, message_body='',
                             force_whatsapp=False):
    """
    Aviso de que la operación quedó registrada, con el reporte en PDF adjunto.

    Devuelve `(email_enviado, error)` con el mismo contrato que tenía
    `_send_operation_email`, porque la vista de alta pinta el resultado.

    `force_whatsapp` es el checkbox del formulario: una orden explícita del
    operador, así que se manda aunque el cliente no tenga el canal activado en
    sus preferencias. Sin el checkbox, el WhatsApp sale solo si el cliente lo
    pidió.
    """
    customer = resolve_customer(operation)
    with en_el_idioma_de(customer):
        subject = build_subject(operation)

    email_sent, email_error = False, 'no_email'
    if customer is None:
        log_notification(operation, None, EMAIL, EVENT_CREATED, SKIPPED,
                         subject=subject, detail='customer_not_in_catalog',
                         triggered_by=triggered_by)
    elif not customer.wants_notification(EMAIL, EVENT_CREATED):
        log_notification(operation, customer, EMAIL, EVENT_CREATED, SKIPPED,
                         subject=subject, detail='preference_off',
                         triggered_by=triggered_by)
        email_error = 'preference_off'
    else:
        with en_el_idioma_de(customer):
            contexto, logo = _contexto_del_reporte(operation, message_body)
            html_body = render_to_string(
                'warehouse/email/report_email.html', contexto)
            pdf = None
            try:
                pdf = generate_pdf_report(operation)
            except Exception as e:
                logger.warning('No se pudo generar el PDF de %s: %s',
                               operation.custom_id, e)
        email_sent, email_error = _deliver_email(
            operation, customer, EVENT_CREATED, email_recipients(customer),
            subject, html_body, pdf=pdf, attach_documents=True,
            triggered_by=triggered_by, logo=logo)
        if email_sent:
            mark_email_sent(operation)

    wants_wa = bool(customer and customer.wants_notification(WHATSAPP, EVENT_CREATED))
    if force_whatsapp or wants_wa:
        with en_el_idioma_de(customer):
            cuerpo_wa = _whatsapp_body(operation, EVENT_CREATED)
        _deliver_whatsapp(operation, customer, EVENT_CREATED,
                          whatsapp_number(customer),
                          cuerpo_wa,
                          triggered_by=triggered_by)

    # El push a los operadores va aparte y en segundo plano: el resultado que
    # pinta la pantalla de alta es el del correo al cliente, y esperar a los
    # servicios de push de cada telefono solo la dejaria quieta.
    from . import avisos_push
    if avisos_push.hay_por_donde():
        en_segundo_plano(avisos_push.avisar_operacion_nueva, operation,
                         triggered_by=triggered_by)
        en_segundo_plano(avisos_push.avisar_al_cliente_operacion, operation,
                         triggered_by=triggered_by)

    return email_sent, email_error


@_never_breaks(False)
def notify_goods_released(entry_op, exit_op=None, triggered_by=None,
                          already_notified=None):
    """
    Aviso de que una entrada en almacén salió despachada.

    El cliente de la entrada liberada no siempre es el mismo que el de la salida
    que la despacha, así que este aviso se dirige al de la entrada. Cuando sí
    coinciden, `already_notified` evita mandarle dos correos por lo mismo: trae
    las direcciones a las que ya se escribió en esta misma operación.

    Nace apagado (`notify_on_release` es False por omisión) para no empezar a
    mandar correos que hoy nadie recibe sin que el cliente lo pida.
    """
    customer = resolve_customer(entry_op)
    if customer is None:
        return False

    already = {a.lower() for a in (already_notified or [])}
    extra = {'exit_op': exit_op}
    with en_el_idioma_de(customer):
        subject = (f"{customer.name} | "
                   f"{entry_op.tenant.name if entry_op.tenant else 'WMS'} | "
                   f"{_('Goods released')} | {entry_op.custom_id}")

    sent = False
    if customer.wants_notification(EMAIL, EVENT_RELEASED):
        recipients = [a for a in email_recipients(customer) if a.lower() not in already]
        if not recipients and already:
            log_notification(entry_op, customer, EMAIL, EVENT_RELEASED, SKIPPED,
                             subject=subject, detail='already_notified',
                             triggered_by=triggered_by)
        else:
            with en_el_idioma_de(customer):
                cuerpo = _event_email_body(entry_op, EVENT_RELEASED, extra)
            sent, _error = _deliver_email(
                entry_op, customer, EVENT_RELEASED, recipients, subject,
                cuerpo, triggered_by=triggered_by)

    if customer.wants_notification(WHATSAPP, EVENT_RELEASED):
        with en_el_idioma_de(customer):
            cuerpo_wa = _whatsapp_body(entry_op, EVENT_RELEASED)
        _deliver_whatsapp(entry_op, customer, EVENT_RELEASED,
                          whatsapp_number(customer),
                          cuerpo_wa,
                          triggered_by=triggered_by)
    return sent


@_never_breaks(False)
def notify_documents_added(operation, documents, triggered_by=None):
    """
    Aviso de que se subieron documentos nuevos al expediente de una operación.

    No se dispara cuando quien sube es el propio cliente: no tiene sentido
    avisarle de sus propios archivos.
    """
    if not documents:
        return False

    customer = resolve_customer(operation)
    if customer is None:
        return False

    names = [d.original_name or d.digital_name or '' for d in documents]
    extra = {'documents': names, 'count': len(names)}
    with en_el_idioma_de(customer):
        subject = (f"{customer.name} | "
                   f"{operation.tenant.name if operation.tenant else 'WMS'} | "
                   f"{_('New documents')} | {operation.custom_id}")

    sent = False
    if customer.wants_notification(EMAIL, EVENT_DOCUMENTS):
        with en_el_idioma_de(customer):
            cuerpo = _event_email_body(operation, EVENT_DOCUMENTS, extra)
        sent, _error = _deliver_email(
            operation, customer, EVENT_DOCUMENTS, email_recipients(customer),
            subject, cuerpo, triggered_by=triggered_by)

    if customer.wants_notification(WHATSAPP, EVENT_DOCUMENTS):
        with en_el_idioma_de(customer):
            cuerpo_wa = _whatsapp_body(operation, EVENT_DOCUMENTS)
        _deliver_whatsapp(operation, customer, EVENT_DOCUMENTS,
                          whatsapp_number(customer),
                          cuerpo_wa,
                          triggered_by=triggered_by)
    return sent


# ── ENVÍOS MANUALES (botones del detalle de la operación) ─────────────────────

@_never_breaks(lambda e: (False, str(e)))
def send_manual_email(operation, recipient, subject, message_body='', triggered_by=None):
    """
    Reenvío a mano desde el detalle. Es una orden explícita del operador, así que
    no consulta preferencias; sí queda registrada como cualquier otro envío.
    """
    contexto, logo = _contexto_del_reporte(operation, message_body)
    html_body = render_to_string('warehouse/email/report_email.html', contexto)
    pdf = None
    try:
        pdf = generate_pdf_report(operation)
    except Exception as e:
        logger.warning('No se pudo generar el PDF de %s: %s', operation.custom_id, e)

    sent, error = _deliver_email(
        operation, resolve_customer(operation), EVENT_MANUAL, [recipient],
        subject, html_body, pdf=pdf, attach_documents=True,
        triggered_by=triggered_by, logo=logo)
    if sent:
        mark_email_sent(operation)
    return sent, error


@_never_breaks(lambda e: (False, str(e)))
def send_manual_whatsapp(operation, triggered_by=None):
    customer = resolve_customer(operation)
    with en_el_idioma_de(customer):
        cuerpo = _whatsapp_body(operation, EVENT_CREATED)
    return _deliver_whatsapp(operation, customer, EVENT_MANUAL,
                             whatsapp_number(customer), cuerpo,
                             triggered_by=triggered_by)


def mark_email_sent(operation):
    operation.email_sent = True
    operation.email_sent_at = timezone.now()
    operation.save(update_fields=['email_sent', 'email_sent_at'])


# ── FACTURACIÓN DE LA PLATAFORMA ──────────────────────────────────────────────

def enviar_factura(factura, triggered_by=None):
    """
    Manda la factura al correo de facturación de la empresa, con el PDF adjunto.

    Devuelve (enviado, motivo). El motivo es lo que se le enseña a quien pulsó
    el botón, así que dice qué falta en vez de "error".

    Queda registrado en la misma bitácora de envíos que los avisos a clientes.
    Es de otro nivel —lo manda la plataforma, no una empresa— pero la pregunta
    que se le hace a esa pantalla es la misma: «¿le llegó o no?». Tener dos
    sitios donde mirar es lo que hace que nadie mire en ninguno.
    """
    destino = (factura.tenant.billing_email or '').strip()
    if not destino:
        log_notification(None, None, EMAIL, 'INVOICE_SENT', SKIPPED,
                         subject=factura.numero, detail='no_billing_email',
                         triggered_by=triggered_by, tenant=factura.tenant)
        # Este no lo lee el destinatario sino quien pulso el boton, asi que va
        # en el idioma del usuario y no en el de la empresa facturada.
        return False, _('%(empresa)s has no billing email. It is set when the '
                        'company is created, or in its record.') % {
                            'empresa': factura.tenant.name}

    asunto = 'Invoice %s · %s' % (factura.numero, factura.tenant.name)
    cuerpo = render_to_string('warehouse/email/invoice_email.html', {
        'factura': factura,
        'emisor': datos_del_emisor(),
    })

    try:
        # Este no lo manda una empresa sino la plataforma, asi que no lleva
        # ni el nombre ni el Reply-To del tenant: lo firma quien cobra, y se
        # contesta a quien cobra.
        correo = EmailMessage(
            subject=asunto, body=cuerpo, to=[destino],
            from_email=(getattr(settings, 'BILLING_FROM_EMAIL', None)
                        or settings.DEFAULT_FROM_EMAIL),
            reply_to=([settings.PLATFORM_BILLING_EMAIL]
                      if getattr(settings, 'PLATFORM_BILLING_EMAIL', '') else []))
        correo.content_subtype = 'html'
        correo.attach('%s.pdf' % factura.numero,
                      generar_pdf_factura(factura), 'application/pdf')
        correo.send()
    except Exception as e:
        log_notification(None, None, EMAIL, 'INVOICE_SENT', FAILED,
                         recipient=destino, subject=asunto, detail=str(e),
                         triggered_by=triggered_by, tenant=factura.tenant)
        logger.warning('Fallo el envio de la factura %s: %s', factura.numero, e)
        return False, _('Could not send: %(error)s') % {'error': e}

    log_notification(None, None, EMAIL, 'INVOICE_SENT', SENT,
                     recipient=destino, subject=asunto,
                     triggered_by=triggered_by, tenant=factura.tenant,
                     provider_id=getattr(correo, 'resend_id', ''))

    factura.enviada_el = timezone.now()
    factura.save(update_fields=['enviada_el'])
    return True, destino


# ── EL HILO DE LA OPERACIÓN ───────────────────────────────────────────────────

# Cuánto se calla el aviso después de haber avisado a ese lado. El correo es lo
# que hace que el chat exista —nadie se queda mirando la pantalla esperando—,
# pero un correo por mensaje convierte una conversación de diez líneas en diez
# correos y a la tercera vez el destinatario deja de abrirlos. Con esta espera
# se avisa del primer mensaje y se callan los siguientes mientras la
# conversación sigue viva; cuando se enfría, el siguiente mensaje vuelve a
# avisar.
AVISO_ESPERA = timedelta(minutes=15)

# Cuánto del mensaje se copia en el correo. Lo suficiente para saber si hay que
# atenderlo ahora; el resto se lee en el expediente, que es donde vive.
AVISO_EXTRACTO = 300


def correos_del_tenant(tenant):
    """
    A quién se avisa dentro de la empresa cuando escribe un cliente.

    A todos los operadores activos que tengan correo, no solo a los
    administradores: del lado de la empresa contesta quien esté en el turno, y
    dirigir el aviso a una sola persona es la forma de que un mensaje se quede
    esperando a que esa persona vuelva de vacaciones. Funciona como un buzón
    compartido, y por eso importa la espera de `AVISO_ESPERA`.
    """
    return [addr for addr, _idioma in _operadores_con_correo(tenant)]


def _operadores_con_correo(tenant):
    """
    Los correos de los operadores activos de la empresa, con el idioma que
    cada uno eligio en su perfil (vacio = el de la casa). Sin repetidos.
    """
    if not tenant:
        return []

    correos, vistos = [], set()
    perfiles = UserProfile.objects.filter(
        tenant=tenant, user__is_active=True
    ).exclude(role='customer').select_related('user')
    for perfil in perfiles:
        if not perfil.is_operator():
            continue
        addr = (perfil.user.email or '').strip().lower()
        if addr and addr.lower() not in vistos:
            vistos.add(addr.lower())
            correos.append((addr, perfil.language or ''))
    return correos


def _hay_que_avisar(conversation, campo, ahora):
    """Si toca avisar a ese lado o si todavía está dentro de la espera."""
    ultimo = getattr(conversation, campo, None)
    return not ultimo or (ahora - ultimo) >= AVISO_ESPERA


@_never_breaks(lambda e: (False, str(e)))
def avisar_mensaje_nuevo(conversation, lado, mensaje=None, triggered_by=None):
    """
    Avisa al otro lado de que hay un mensaje nuevo en el hilo.

    `lado` es de quién viene el mensaje, así que el aviso va al contrario: lo
    que escribe el cliente lo reciben los operadores de la empresa, y lo que
    escribe la empresa lo recibe el cliente por los mismos correos a los que ya
    se le mandan los avisos de sus operaciones.

    Cuando la espera todavía no se cumplió no se manda nada, pero **sí queda el
    renglón** en la bitácora con el motivo. Es a propósito: la pregunta que se
    le hace a esa pantalla es «¿por qué no me avisaron?», y un silencio sin
    registro no la responde.

    Devuelve `(enviado, error)`: enviado si salio al menos un correo, y el
    primer error si alguno fallo.
    """
    operation = conversation.operation
    customer  = resolve_customer(operation)
    ahora     = timezone.now()

    # El push y el Telegram a los operadores salen antes de mirar la espera
    # del correo porque llevan la suya (`avisar_mensaje_del_cliente`), con el
    # mismo plazo pero contada por su lado. Esto ya corre en segundo plano. Un
    # fallo del push no puede quitarle el correo a nadie.
    if lado == LADO_CLIENTE:
        try:
            from . import avisos_push
            avisos_push.avisar_mensaje_del_cliente(
                conversation, mensaje=mensaje, triggered_by=triggered_by)
        except Exception:
            logger.exception('Fallo el push del mensaje de %s', operation.custom_id)

    # El aviso va en dos direcciones y el idioma es el del que lee. Si escribio
    # la empresa, lo recibe el cliente en el idioma de su ficha. Si escribio el
    # cliente, lo reciben los operadores, cada uno en el que eligio en su
    # perfil: sale un correo por idioma. Antes salia uno solo en el de la casa
    # -- el ingles --, y a quien trabaja en español le llegaba en un idioma que
    # no eligio.
    if lado == LADO_CLIENTE:
        por_idioma = {}
        for addr, idioma in _operadores_con_correo(operation.tenant):
            por_idioma.setdefault(idioma, []).append(addr)
        # Sin nadie a quien avisar, un solo grupo vacio: `_deliver_email` lo
        # anota como omitido, que es como quedaba hasta ahora.
        grupos = list(por_idioma.items()) or [('', [])]
        campo  = 'avisado_al_tenant_at'
        # El nombre de la empresa como se firma, no como esta en el acta: en el
        # asunto y en la primera linea del correo, «Customer Test, SA. de CV»
        # ocupa el ancho util sin decir mas que «Customer Test».
        quien  = nombre_corto(
            customer.name if customer else operation.get_customer_display())
    else:
        grupos = [(idioma_del_cliente(customer), email_recipients(customer))]
        campo  = 'avisado_al_cliente_at'
        quien  = nombre_corto(
            operation.tenant.name if operation.tenant else 'WMS')

    def asunto(idioma):
        with en_idioma(idioma):
            return f"{_('New message')} | {build_subject(operation)}"

    if not _hay_que_avisar(conversation, campo, ahora):
        todos = [addr for _idioma, destinos in grupos for addr in destinos]
        log_notification(operation, customer, EMAIL, EVENT_MESSAGE, SKIPPED,
                         recipient=', '.join(todos), subject=asunto(grupos[0][0]),
                         detail='aviso_reciente', triggered_by=triggered_by)
        return False, 'aviso_reciente'

    enviado, primer_error = False, None
    for idioma, destinatarios in grupos:
        with en_idioma(idioma):
            cuerpo = render_to_string('warehouse/email/chat_email.html', {
                'operation':   operation,
                'tenant_name': operation.tenant.name if operation.tenant else 'WMS',
                'de_quien':    quien,
                'extracto':    (mensaje.body[:AVISO_EXTRACTO] if mensaje else ''),
                'recortado':   bool(mensaje and len(mensaje.body) > AVISO_EXTRACTO),
                # La firma del correo lleva las dos: arriba ya se dijo que
                # empresa escribio, y aqui quien de esa empresa lo hizo.
                'firma':       ('%s · %s' % (quien, mensaje.author_name)
                                if mensaje and mensaje.author_name else ''),
                'digital_url': operation_digital_url(operation, '/dashboard/'),
                # Un mensaje puede ser solo un archivo, y entonces el extracto
                # va vacio: sin esto el aviso diria que alguien escribio y no
                # ensenaria nada. Van los nombres digitales, que son los que
                # ese archivo va a tener en el expediente y en el ZIP.
                'adjuntos':    ([a.digital_name or a.original_name
                                 for a in mensaje.adjuntos.all()] if mensaje else []),
            })

        salio, error = _deliver_email(
            operation, customer, EVENT_MESSAGE, destinatarios, asunto(idioma),
            cuerpo, triggered_by=triggered_by)
        enviado = enviado or salio
        primer_error = primer_error or error

    if enviado:
        setattr(conversation, campo, ahora)
        conversation.save(update_fields=[campo])

    return enviado, primer_error


# ── EL PEDIMENTO, A REVISION ──────────────────────────────────────────────────

@_never_breaks(lambda e: (False, str(e)))
def avisar_pedimento_en_revision(pedimento, triggered_by=None):
    """
    Le avisa al cliente de que tiene un pedimento esperando su revision.

    Sin esto el cliente solo se enteraba si entraba a la pantalla de
    pedimentos, y mientras no lo aprueba no se valida ni se paga: el camion se
    queda esperando una firma que nadie sabe que le estan pidiendo.

    No nace de una operacion -- un pedimento junta bultos de varias -- y por eso
    no pasa por `_deliver_email`, que saca de la operacion el remitente y las
    copias. Aqui salen de la empresa del pedimento, por el mismo camino que el
    informe y la hoja de impuestos, y deja su renglon en la bitacora salga o no.

    Devuelve `(enviado, error)`, igual que el resto de avisos.
    """
    customer = pedimento.customer
    tenant   = pedimento.tenant
    empresa  = tenant.name if tenant else 'WMS'
    destinatarios = email_recipients(customer)

    renglones = list(pedimento.renglones.select_related('operation'))
    # El numero de pedido manda: es con lo que el cliente identifica su
    # embarque. La entrada interna va de dato secundario.
    pedidos = []
    for r in renglones:
        po = (r.operation.po_order or '').strip()
        if po and po not in pedidos:
            pedidos.append(po)

    with en_el_idioma_de(customer):
        partes = [_('Pedimento to review')]
        if pedidos:
            partes.append('PO ' + ', '.join(pedidos))
        partes += [nombre_corto(customer.name), nombre_corto(empresa),
                   pedimento.etiqueta]
        subject = ' | '.join(p for p in partes if p)

        cuerpo = render_to_string('warehouse/email/pedimento_revision_email.html', {
            'pedimento':   pedimento,
            'renglones':   renglones,
            'tenant_name': empresa,
            'cliente':     customer.name,
            'url':         f"{tenant_public_url(tenant)}/pedimentos/",
        })

    if not destinatarios:
        log_notification(None, customer, EMAIL, EVENT_PEDIMENTO_REVIEW, SKIPPED,
                         subject=subject, detail='no_recipient',
                         triggered_by=triggered_by, tenant=tenant)
        return False, 'no_email'

    de, responder = remitente_de(tenant)
    correo = EmailMessage(subject=subject, body=cuerpo, to=destinatarios,
                          cc=get_cc_emails(tenant), from_email=de,
                          reply_to=responder)
    correo.content_subtype = 'html'
    try:
        enviar_y_registrar(correo, EVENT_PEDIMENTO_REVIEW, tenant=tenant,
                           customer=customer, triggered_by=triggered_by)
    except Exception as e:
        logger.warning('Fallo el aviso de revision de %s: %s',
                       pedimento.etiqueta, e)
        return False, str(e)
    return True, None


# ── LA RESPUESTA DEL CLIENTE, A LA CASA ───────────────────────────────────────

def _avisar_a_la_casa(pedimento, event, plantilla, titulo, triggered_by=None):
    """
    Le cuenta a la casa lo que el cliente contesto sobre un pedimento.

    Va a los mismos que reciben los mensajes del chat -- los operadores activos
    con correo -- y por el mismo motivo: contesta quien este en el turno.

    Cada uno lo recibe en el idioma que eligio en su perfil: sale un correo por
    idioma. El de la casa es el ingles, y mandarselo asi a quien trabaja en
    español seria escribirle en un idioma que no eligio.

    `titulo` es la primera palabra del asunto, sin traducir: se traduce aqui,
    una vez por idioma.

    Devuelve `(enviado, error)`: enviado si salio al menos uno, y el primer
    error si alguno fallo.
    """
    customer = pedimento.customer
    tenant   = pedimento.tenant
    empresa  = tenant.name if tenant else 'WMS'

    por_idioma = {}
    for addr, idioma in _operadores_con_correo(tenant):
        por_idioma.setdefault(idioma, []).append(addr)

    renglones = list(pedimento.renglones.select_related('operation'))
    pedidos = []
    for r in renglones:
        po = (r.operation.po_order or '').strip()
        if po and po not in pedidos:
            pedidos.append(po)

    # Quien contesto, con nombre si lo tiene. La respuesta es del cliente, pero
    # la da una persona, y si algo no cuadra es a ella a quien se llama.
    firmante = pedimento.revisado_por
    quien = ''
    if firmante is not None:
        quien = firmante.get_full_name() or firmante.username
    nombre_cliente = nombre_corto(customer.name)

    def componer(idioma):
        with en_idioma(idioma):
            partes = [_(titulo), nombre_cliente]
            if pedidos:
                partes.append('PO ' + ', '.join(pedidos))
            partes.append(pedimento.etiqueta)
            subject = ' | '.join(p for p in partes if p)
            cuerpo = render_to_string(plantilla, {
                'pedimento':   pedimento,
                'renglones':   renglones,
                'tenant_name': empresa,
                'cliente':     nombre_cliente,
                'quien':       ('%s · %s' % (quien, nombre_cliente)) if quien
                               else nombre_cliente,
                'url':         (f"{tenant_public_url(tenant)}/pedimentos/"
                                f"?customer={customer.pk}"),
            })
        return subject, cuerpo

    if not por_idioma:
        subject, _cuerpo = componer('')
        log_notification(None, customer, EMAIL, event, SKIPPED,
                         subject=subject, detail='no_recipient',
                         triggered_by=triggered_by, tenant=tenant)
        return False, 'no_email'

    de, responder = remitente_de(tenant)
    enviado, primer_error = False, None
    for idioma, destinatarios in por_idioma.items():
        subject, cuerpo = componer(idioma)
        correo = EmailMessage(subject=subject, body=cuerpo, to=destinatarios,
                              from_email=de, reply_to=responder)
        correo.content_subtype = 'html'
        try:
            enviar_y_registrar(correo, event, tenant=tenant, customer=customer,
                               triggered_by=triggered_by)
            enviado = True
        except Exception as e:
            logger.warning('Fallo el aviso %s de %s: %s', event,
                           pedimento.etiqueta, e)
            primer_error = primer_error or str(e)
    return enviado, primer_error


@_never_breaks(lambda e: (False, str(e)))
def avisar_pedimento_aprobado(pedimento, triggered_by=None):
    """
    Le avisa a la casa de que el cliente aprobo un pedimento.

    Es la señal para validarlo y pagarlo. Sin el aviso, la aprobacion se
    quedaba en la pantalla esperando a que alguien de la casa pasara a mirar,
    y el tramo que el cliente ya cerro volvia a parar el camion.
    """
    return _avisar_a_la_casa(
        pedimento, EVENT_PEDIMENTO_APPROVED,
        'warehouse/email/pedimento_aprobado_email.html',
        'Pedimento approved', triggered_by=triggered_by)


@_never_breaks(lambda e: (False, str(e)))
def avisar_correcciones_pedidas(pedimento, triggered_by=None):
    """
    Le avisa a la casa de que el cliente devolvio un pedimento con correcciones.

    El pedimento vuelve a estar en manos de la casa, y el correo trae lo que el
    cliente escribio: quien lo lee puede ponerse a corregir sin abrir nada.
    """
    return _avisar_a_la_casa(
        pedimento, EVENT_PEDIMENTO_CORRECTIONS,
        'warehouse/email/pedimento_correcciones_email.html',
        'Corrections requested', triggered_by=triggered_by)


# ── EL CRUCE QUE LA CASA CREO POR EL CLIENTE ──────────────────────────────────

def _lo_que_va_en_el_cruce(tarea):
    """Los renglones de la tarea con lo que cruza cada uno, los pedidos y el total."""
    renglones = list(tarea.renglones.select_related('operation'))
    pedidos = []
    for r in renglones:
        po = (r.operation.po_order or '').strip()
        if po and po not in pedidos:
            pedidos.append(po)

    # Un renglon sin bultos cruza la entrada entera; con bultos, solo esos (el
    # caso de 19 de 20).
    for r in renglones:
        r.cruzan = r.bultos or r.operation.bundle_qty
    return renglones, pedidos, sum(r.cruzan or 0 for r in renglones)


@_never_breaks(lambda e: (False, str(e)))
def avisar_cruce_por_confirmar(tarea, triggered_by=None):
    """
    Le pide al cliente que confirme un cruce que la casa creo en su nombre.

    Pasa cuando el cliente llama por telefono: la casa arma la tarea con lo que
    entendio, y el cliente recibe "esto es lo que entendimos, confirmalo". Un
    toque, no un tramite: es la instruccion telefonica puesta por escrito, y
    convierte un "yo te dije otra cosa" en algo que se puede mirar. Sin el
    aviso, la tarea se quedaba esperando una confirmacion que el cliente no
    sabia que le pedian.

    Mismo camino que el aviso de pedimento por revisar: los correos del
    cliente, en su idioma, a nombre de la empresa, y su renglon en la bitacora.

    Devuelve `(enviado, error)`, igual que el resto de avisos.
    """
    customer = tarea.customer
    tenant   = tarea.tenant
    empresa  = tenant.name if tenant else 'WMS'
    destinatarios = email_recipients(customer)
    renglones, pedidos, total = _lo_que_va_en_el_cruce(tarea)

    creador = tarea.created_by
    quien = (creador.get_full_name() or creador.username) if creador else ''

    with en_el_idioma_de(customer):
        partes = [_('Crossing to confirm')]
        if pedidos:
            partes.append('PO ' + ', '.join(pedidos))
        partes += [nombre_corto(customer.name), nombre_corto(empresa),
                   '%s · %s' % (tarea.custom_id,
                                tarea.fecha_de_cruce.strftime('%d/%m/%Y'))]
        subject = ' | '.join(p for p in partes if p)

        cuerpo = render_to_string('warehouse/email/cruce_por_confirmar_email.html', {
            'tarea':       tarea,
            'renglones':   renglones,
            'total':       total,
            'tenant_name': empresa,
            'cliente':     customer.name,
            'quien':       ('%s · %s' % (quien, nombre_corto(empresa))) if quien
                           else nombre_corto(empresa),
            'url':         f"{tenant_public_url(tenant)}/cruces/#tarea-{tarea.pk}",
        })

    if not destinatarios:
        log_notification(None, customer, EMAIL, EVENT_CRUCE_POR_CONFIRMAR, SKIPPED,
                         subject=subject, detail='no_recipient',
                         triggered_by=triggered_by, tenant=tenant)
        return False, 'no_email'

    de, responder = remitente_de(tenant)
    correo = EmailMessage(subject=subject, body=cuerpo, to=destinatarios,
                          cc=get_cc_emails(tenant), from_email=de,
                          reply_to=responder)
    correo.content_subtype = 'html'
    try:
        enviar_y_registrar(correo, EVENT_CRUCE_POR_CONFIRMAR, tenant=tenant,
                           customer=customer, triggered_by=triggered_by)
    except Exception as e:
        logger.warning('Fallo el aviso de confirmacion de %s: %s',
                       tarea.custom_id, e)
        return False, str(e)
    return True, None


@_never_breaks(lambda e: (False, str(e)))
def avisar_cruce_confirmado(tarea, triggered_by=None):
    """
    Le avisa a la casa de que el cliente confirmo un cruce que ella armo.

    Es la otra mitad de `avisar_cruce_por_confirmar`: sin este aviso, el "si, es
    eso" del cliente se quedaba en la pantalla hasta que alguien pasara a mirar.

    Mismos destinatarios que las respuestas sobre un pedimento: los operadores
    activos con correo, cada uno en su idioma.

    Devuelve `(enviado, error)`, igual que el resto de avisos.
    """
    customer = tarea.customer
    tenant   = tarea.tenant
    empresa  = tenant.name if tenant else 'WMS'
    nombre_cliente = nombre_corto(customer.name)

    por_idioma = {}
    for addr, idioma in _operadores_con_correo(tenant):
        por_idioma.setdefault(idioma, []).append(addr)

    renglones, pedidos, total = _lo_que_va_en_el_cruce(tarea)
    quien = ''
    if triggered_by is not None:
        quien = triggered_by.get_full_name() or triggered_by.username

    def componer(idioma):
        with en_idioma(idioma):
            partes = [_('Crossing confirmed'), nombre_cliente]
            if pedidos:
                partes.append('PO ' + ', '.join(pedidos))
            partes.append('%s · %s' % (tarea.custom_id,
                                       tarea.fecha_de_cruce.strftime('%d/%m/%Y')))
            subject = ' | '.join(p for p in partes if p)
            cuerpo = render_to_string('warehouse/email/cruce_confirmado_email.html', {
                'tarea':       tarea,
                'renglones':   renglones,
                'total':       total,
                'tenant_name': empresa,
                'quien':       ('%s · %s' % (quien, nombre_cliente)) if quien
                               else nombre_cliente,
                'url':         (f"{tenant_public_url(tenant)}/cruces/"
                                f"?customer={customer.pk}#tarea-{tarea.pk}"),
            })
        return subject, cuerpo

    if not por_idioma:
        subject, _cuerpo = componer('')
        log_notification(None, customer, EMAIL, EVENT_CRUCE_CONFIRMADO, SKIPPED,
                         subject=subject, detail='no_recipient',
                         triggered_by=triggered_by, tenant=tenant)
        return False, 'no_email'

    de, responder = remitente_de(tenant)
    enviado, primer_error = False, None
    for idioma, destinatarios in por_idioma.items():
        subject, cuerpo = componer(idioma)
        correo = EmailMessage(subject=subject, body=cuerpo, to=destinatarios,
                              from_email=de, reply_to=responder)
        correo.content_subtype = 'html'
        try:
            enviar_y_registrar(correo, EVENT_CRUCE_CONFIRMADO, tenant=tenant,
                               customer=customer, triggered_by=triggered_by)
            enviado = True
        except Exception as e:
            logger.warning('Fallo el aviso de cruce confirmado de %s: %s',
                           tarea.custom_id, e)
            primer_error = primer_error or str(e)
    return enviado, primer_error


# ── LOS PAPELES DE ENTREGA DEL CRUCE ──────────────────────────────────────────

EVENT_CRUCE_DOCUMENTOS = 'CROSSING_DOCUMENTS'

# Lo que cabe en un correo. Resend acepta hasta 40 MB en total; se deja margen
# porque los adjuntos viajan en base64, que engorda un tercio. Lo que no cabe
# no se pierde: va listado en el cuerpo, para bajarlo del sistema.
MAX_ADJUNTO_DE_ENTREGA_MB = 15
MAX_TOTAL_DE_ENTREGA_MB = 25


@_never_breaks(lambda e: (False, str(e), []))
def enviar_documentos_de_entrega(tarea, lista, triggered_by=None):
    """
    Le manda al cliente los papeles de entrega del cruce que se eligieron.

    `lista` son `entrega.Archivo`. Van adjuntos con el nombre de la tarea
    delante; los que pasan del tope de tamaño se quedan fuera y se nombran en
    el cuerpo, con el enlace a la tarea.

    Devuelve `(enviado, error, fuera)`, con `fuera` los nombres que no cupieron.
    """
    from . import entrega

    customer = tarea.customer
    tenant   = tarea.tenant
    empresa  = tenant.name if tenant else 'WMS'
    destinatarios = email_recipients(customer)
    _renglones, pedidos, _total = _lo_que_va_en_el_cruce(tarea)

    por_archivo = MAX_ADJUNTO_DE_ENTREGA_MB * 1024 * 1024
    tope = MAX_TOTAL_DE_ENTREGA_MB * 1024 * 1024

    with en_el_idioma_de(customer):
        adjuntos, fuera, usados, total = [], [], set(), 0
        for archivo in lista:
            nombre = entrega.nombre_en_el_zip(tarea, archivo, usados)
            if archivo.tamano and archivo.tamano > por_archivo:
                fuera.append(nombre)
                continue
            try:
                contenido = archivo.leer()
            except Exception:
                logger.warning('No se pudo leer %s para el correo de %s',
                               archivo.clave, tarea.custom_id)
                fuera.append(nombre)
                continue
            if len(contenido) > por_archivo or total + len(contenido) > tope:
                fuera.append(nombre)
                continue
            total += len(contenido)
            adjuntos.append((nombre, contenido))

        partes = [_('Crossing documents')]
        if pedidos:
            partes.append('PO ' + ', '.join(pedidos))
        partes += [nombre_corto(customer.name), nombre_corto(empresa),
                   '%s · %s' % (tarea.custom_id,
                                tarea.fecha_de_cruce.strftime('%d/%m/%Y'))]
        subject = ' | '.join(p for p in partes if p)

        cuerpo = render_to_string('warehouse/email/cruce_documentos_email.html', {
            'tarea':       tarea,
            'tenant_name': empresa,
            'cliente':     customer.name,
            'pedidos':     pedidos,
            'adjuntos':    [n for n, _c in adjuntos],
            'fuera':       fuera,
            'url':         (f"{tenant_public_url(tenant)}/cruces/"
                            f"{tarea.pk}/documents/"),
        })

    if not destinatarios:
        log_notification(None, customer, EMAIL, EVENT_CRUCE_DOCUMENTOS, SKIPPED,
                         subject=subject, detail='no_recipient',
                         triggered_by=triggered_by, tenant=tenant)
        return False, 'no_email', fuera
    if not adjuntos:
        return False, 'nothing_fits', fuera

    de, responder = remitente_de(tenant)
    correo = EmailMessage(subject=subject, body=cuerpo, to=destinatarios,
                          cc=get_cc_emails(tenant), from_email=de,
                          reply_to=responder)
    correo.content_subtype = 'html'
    for nombre, contenido in adjuntos:
        correo.attach(nombre, contenido)
    try:
        enviar_y_registrar(correo, EVENT_CRUCE_DOCUMENTOS, tenant=tenant,
                           customer=customer, triggered_by=triggered_by)
    except Exception as e:
        logger.warning('Fallo el envio de documentos de %s: %s',
                       tarea.custom_id, e)
        return False, str(e), fuera
    return True, None, fuera
