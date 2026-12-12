"""
Los SMS al cliente: el numero y su consentimiento.

Un SMS solo sale si la empresa prendio el canal en la ficha (`notify_sms`), si
hay celular y si el cliente autorizo los SMS en ESE numero. El consentimiento
lo pide la ley y lo piden Twilio y los operadores de telefonia; sin el, un
numero toll-free de EE. UU. no pasa la verificacion y una queja de spam corta
el servicio a toda la plataforma.

Se puede autorizar desde dos sitios:

* La ficha del cliente, donde el operador marca que el cliente lo autorizo
  (por escrito o de palabra, al dar de alta su cuenta).
* «Mi cuenta», donde lo hace el propio usuario del cliente.

Y retirar desde los mismos dos. En Mexico el remitente alfanumerico no admite
respuestas, de modo que el STOP de EE. UU. no existe ahi: la baja vive en el
WMS. Si la dio el cliente, la ficha ya no puede volver a prenderlo; solo el
cliente, desde «Mi cuenta». Asi una baja nunca la deshace otra persona.

Cada alta y cada baja deja un renglon en `ConsentimientoSms` con el texto que
se acepto. Es la prueba.
"""
import re

from django.utils import timezone
from django.utils.translation import gettext as _

from .models import ConsentimientoSms

# Los paises a los que se manda. Otros cuestan distinto y piden registros
# propios, asi que se rechazan en vez de mandarse sin que nadie lo decida.
PAISES = {'52': 'MX', '1': 'US'}


def normalizar(crudo):
    """
    Devuelve `(numero, error)`: el numero en formato +52XXXXXXXXXX o
    +1XXXXXXXXXX, o el motivo por el que no sirve.

    Acepta espacios, guiones, puntos y parentesis, y el prefijo 00. El "1"
    que se ponia despues del +52 para celulares se quita: Mexico lo elimino en
    2019 y con el los mensajes no llegan.
    """
    texto = re.sub(r'[\s\-\.\(\)]', '', crudo or '')
    if not texto:
        return '', None
    if texto.startswith('00'):
        texto = '+' + texto[2:]
    if not texto.startswith('+') or not texto[1:].isdigit():
        return '', _('Write the mobile number with its country code: '
                     '+52 for Mexico or +1 for the United States.')
    digitos = texto[1:]
    if digitos.startswith('521') and len(digitos) == 13:
        digitos = '52' + digitos[3:]
    if digitos.startswith('52') and len(digitos) == 12:
        return '+' + digitos, None
    if digitos.startswith('1') and len(digitos) == 11:
        return '+' + digitos, None
    if digitos.startswith('52') or digitos.startswith('1'):
        return '', _('The number must have 10 digits after the country code.')
    return '', _('Only Mexican (+52) and US (+1) mobile numbers can receive SMS.')


def bonito(numero):
    """+525512345678 -> +52 55 1234 5678, para leerlo en pantalla."""
    if numero.startswith('+52') and len(numero) == 13:
        return f'+52 {numero[3:5]} {numero[5:9]} {numero[9:]}'
    if numero.startswith('+1') and len(numero) == 12:
        return f'+1 {numero[2:5]} {numero[5:8]} {numero[8:]}'
    return numero


def texto_del_consentimiento(customer):
    """
    Lo que se acepta al autorizar. Se guarda tal cual en el historial, en el
    idioma en que se mostro.
    """
    empresa = customer.tenant.name if customer.tenant_id else 'WMS'
    return _(
        'I authorize %(empresa)s to send operation notices by SMS to this '
        'mobile number, through the RDL360 platform. Message frequency varies. '
        'Message and data rates may apply. I can turn them off at any time in '
        'My account (or by replying STOP to messages from US numbers). '
        'Privacy notice: https://rdl360.com/privacidad'
    ) % {'empresa': empresa}


def ip_de(request):
    reenviada = request.META.get('HTTP_X_FORWARDED_FOR', '')
    ip = reenviada.split(',')[0].strip() if reenviada else request.META.get('REMOTE_ADDR')
    return ip or None


def _anotar(customer, accion, via, user, ip, texto=''):
    ConsentimientoSms.objects.create(
        tenant=customer.tenant, customer=customer, phone=customer.sms_phone,
        accion=accion, via=via, user=user, ip=ip, texto=texto)


def autorizar(customer, user, via, ip=None):
    """
    Deja autorizados los SMS en el numero que tenga el cliente. Devuelve el
    motivo si no se puede, o None. No guarda el cliente: lo hace quien llama.
    """
    if not customer.sms_phone:
        return _('Write the mobile number first.')
    if via == ConsentimientoSms.FICHA and customer.sms_baja_del_cliente:
        return _('The customer turned SMS off in My account; only the customer '
                 'can turn them back on.')
    if customer.sms_consent_at:
        return None
    customer.sms_consent_at = timezone.now()
    customer.sms_consent_by = user
    customer.sms_consent_via = via
    customer.sms_baja_del_cliente = False
    _anotar(customer, ConsentimientoSms.ALTA, via, user, ip,
            texto_del_consentimiento(customer))
    return None


def retirar(customer, user, via, ip=None, motivo=''):
    """Quita el consentimiento. No guarda el cliente: lo hace quien llama."""
    if via == ConsentimientoSms.CUENTA:
        customer.sms_baja_del_cliente = True
    if not customer.sms_consent_at:
        return
    _anotar(customer, ConsentimientoSms.BAJA, via, user, ip, motivo)
    customer.sms_consent_at = None
    customer.sms_consent_by = None
    customer.sms_consent_via = ''


def cambiar_numero(customer, nuevo, user, via, ip=None):
    """
    Pone otro celular. El consentimiento era del numero anterior, asi que se
    retira; y la baja que hubiera dado el cliente tambien era de ese numero.
    """
    if nuevo == customer.sms_phone:
        return
    if customer.sms_phone:
        retirar(customer, user, via, ip, motivo=_('Number changed'))
    customer.sms_phone = nuevo
    customer.sms_baja_del_cliente = False


def aplicar(customer, crudo, quiere, user, via, ip=None):
    """
    Lo que hacen la ficha y «Mi cuenta» al guardar: el numero escrito y la
    casilla de autorizacion. Devuelve el motivo si algo no sirve, o None; si
    hay motivo no se cambio nada.
    """
    numero, error = normalizar(crudo)
    if error:
        return error
    if quiere and not numero:
        return _('Write the mobile number first.')
    if quiere and via == ConsentimientoSms.FICHA and customer.sms_baja_del_cliente \
            and numero == customer.sms_phone and not customer.sms_consent_at:
        return _('The customer turned SMS off in My account; only the customer '
                 'can turn them back on.')
    cambiar_numero(customer, numero, user, via, ip)
    if quiere:
        return autorizar(customer, user, via, ip)
    retirar(customer, user, via, ip)
    return None
