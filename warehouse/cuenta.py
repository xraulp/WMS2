"""
La contrasena propia: cambiarla desde dentro, recuperarla desde fuera.

Hasta ahora una contrasena solo se podia cambiar desde arriba: la pantalla de
usuarios de la empresa se la reasigna a quien la haya perdido, y la de
plataforma ni siquiera eso -- solo crea, cambia el rol y revoca --. El efecto
era doble y ninguno bueno:

* Nadie podia cambiar la suya. Ni siquiera para dejar de usar la que le dieron
  el primer dia, que paso por un mensaje, por un papel o por los dos.
* Quien la perdia dependia de que otra persona se la reasignara, y el
  administrador de plataforma no tenia esa persona: por encima de el no hay
  nadie. Se resolvia entrando al servidor a correr un comando.

Aqui estan las dos piezas que faltaban. La de dentro es propia porque tiene una
regla que la de la pantalla de usuarios no tiene: se pide la contrasena actual.
Un administrador que reasigna no puede saberla; el dueno de la cuenta si, y
exigirla es lo que impide que una sesion abierta y sin vigilancia se convierta
en una cuenta robada.

La de fuera es la de Django, con sus plantillas puestas. No se reescribe: el
enlace de un solo uso, el `uidb64`, el token que caduca y el detalle de no
decir nunca si un correo existe estan resueltos ahi desde hace anos, y
cualquier version propia seria peor.
"""
from django.conf import settings
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth import views as auth_views
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.shortcuts import redirect, render
from django.utils.safestring import mark_safe
from django.template import loader
from django.urls import reverse_lazy
from django.utils.translation import gettext as _

from . import avisos_push, sms, telegram, vistas_push
from .context_processors import es_telefono
from .models import ConsentimientoSms, PlatformUser, UserProfile


def usuario_tiene_telegram_pendiente(usuario):
    from .models import EnlaceTelegram
    return EnlaceTelegram.objects.filter(user=usuario, chat_id__isnull=True).exists()


def cliente_con_sms(perfil):
    """
    El cliente cuyos SMS puede autorizar o apagar este usuario: el suyo, si es
    usuario de un cliente. Los operadores lo hacen en la ficha, no aqui.
    """
    if perfil is None or perfil.tenant_id is None or not perfil.is_customer():
        return None
    return perfil.customer


def _de_donde_viene(user, request):
    """
    La pantalla a la que devuelve el boton de volver.

    Es la misma decision que toma el login, y por el mismo motivo: un usuario de
    plataforma no tiene empresa y el tablero le responderia 404, y quien entra
    desde un telefono espera volver al movil y no al tablero ancho.
    """
    tiene_empresa = UserProfile.objects.filter(user=user, tenant__isnull=False).exists()
    if not tiene_empresa and PlatformUser.objects.filter(user=user).exists():
        return 'platform_dashboard'
    if es_telefono(request):
        return 'mobile_dashboard'
    return 'dashboard'


def _revisar_la_nueva(usuario, actual, nueva, repetida):
    """
    Devuelve el primer motivo por el que la nueva contrasena no sirve, o None.

    El orden importa: primero la identidad -- quien pide el cambio es el dueno
    de la cuenta --, despues que las dos copias coincidan, y solo al final la
    calidad. Al reves, alguien que se equivoco al repetirla recibiria una
    leccion sobre contrasenas comunes antes de enterarse de su erratas.
    """
    if not usuario.check_password(actual):
        return _('The current password is not correct.')
    if not nueva:
        return _('Type the new password.')
    if nueva != repetida:
        return _('The two copies of the new password do not match.')
    if nueva == actual:
        return _('The new password is the same as the current one.')
    try:
        # Los validadores de `AUTH_PASSWORD_VALIDATORS` estaban configurados y
        # no los usaba nadie: la pantalla de usuarios llama a `set_password` a
        # secas. Aqui si, porque aqui la elige quien la va a escribir todos los
        # dias, que es justo quien tiende a elegir su propio nombre.
        validate_password(nueva, usuario)
    except ValidationError as e:
        return ' '.join(e.messages)
    return None


def revisar_el_correo(correo, usuario=None):
    """
    Devuelve el motivo por el que el correo no sirve, o None.

    Se rechaza el que ya tenga otra cuenta. Django no lo exige -- su modelo
    permite repetirlo -- pero el olvido si: pedir la recuperacion con un correo
    compartido manda un mensaje por cada cuenta, y quien lo recibe no sabe cual
    de los dos enlaces es el suyo.

    `usuario` es quien ya tiene ese correo puesto y por tanto no compite
    consigo mismo. Va vacio cuando se esta dando de alta a alguien, que es el
    otro sitio desde donde se llama: las pantallas de alta lo piden para que
    nadie nazca sin forma de recuperar su contrasena.
    """
    if not correo:
        # Vaciarlo es legitimo: es renunciar a la recuperacion, no un error.
        return None
    try:
        validate_email(correo)
    except ValidationError:
        return _('That does not look like an email address.')
    repetido = User.objects.filter(email__iexact=correo)
    if usuario is not None:
        repetido = repetido.exclude(pk=usuario.pk)
    if repetido.exists():
        return _('Another account already uses that email address.')
    return None


@login_required
def mi_cuenta(request):
    """
    La cuenta de quien entro: su contrasena y su correo de recuperacion.

    Las dos cosas viven en la misma pantalla a proposito. Una contrasena sin
    correo detras no se puede recuperar, y hoy casi nadie tiene correo puesto:
    de los catorce usuarios de produccion lo tiene uno. Separarlas en dos
    pantallas seria repartir el problema en dos sitios a los que hay que llegar
    por separado.

    No usa `get_tenant_or_404`: el administrador de plataforma no pertenece a
    ninguna empresa y tambien tiene contrasena que cambiar.
    """
    usuario = request.user
    perfil  = UserProfile.objects.filter(user=usuario).select_related('tenant').first()

    msg, msg_error, seccion = '', False, ''
    sms_escrito = None

    if request.method == 'POST':
        accion = request.POST.get('action')

        if accion == 'password':
            seccion = 'password'
            actual   = request.POST.get('current_password', '')
            nueva    = request.POST.get('new_password', '')
            repetida = request.POST.get('new_password2', '')
            problema = _revisar_la_nueva(usuario, actual, nueva, repetida)
            if problema:
                msg, msg_error = problema, True
            else:
                usuario.set_password(nueva)
                usuario.save(update_fields=['password'])
                # Sin esto la sesion se invalida con el cambio y la pantalla
                # siguiente seria el login: quien acaba de cambiar su contrasena
                # con exito no tiene por que volver a escribirla.
                update_session_auth_hash(request, usuario)
                msg = _('Password changed. It is not stored anywhere — the only '
                        'copy is the one you remember.')

        elif accion == 'email':
            seccion = 'email'
            correo   = request.POST.get('email', '').strip()
            problema = revisar_el_correo(correo, usuario)
            if problema:
                msg, msg_error = problema, True
            else:
                usuario.email = correo
                usuario.save(update_fields=['email'])
                msg = (_('Recovery email saved.') if correo
                       else _('Recovery email removed. Without one, only an '
                              'administrator can reset your password.'))

        elif accion == 'sms' and cliente_con_sms(perfil) is not None:
            # El numero y la autorizacion de SMS de su empresa. Lo que se
            # acepta queda guardado con su texto en `ConsentimientoSms`.
            seccion = 'sms'
            cliente = cliente_con_sms(perfil)
            if request.POST.get('sms_off'):
                crudo, quiere = cliente.sms_phone, False
            else:
                crudo = request.POST.get('sms_phone', '')
                quiere = request.POST.get('sms_consent') == 'on'
            problema = sms.aplicar(cliente, crudo, quiere, usuario,
                                   ConsentimientoSms.CUENTA, sms.ip_de(request))
            if problema:
                msg, msg_error = problema, True
                sms_escrito = crudo
            elif quiere:
                cliente.save()
                msg = _('Done: SMS notices are authorized on this number.')
            else:
                cliente.save()
                msg = _('Done: SMS notices are off. Nobody but you can turn them back on.')

        elif accion and accion.startswith('telegram_') and vistas_push.puede_recibir_push(perfil)                 and telegram.configurado():
            # Telegram es de la persona, como el push: cada quien conecta el
            # suyo. Conectar lleva al bot con un codigo nuevo; la conexion la
            # cierra el webhook cuando la persona pulsa *Iniciar*.
            seccion = 'telegram'
            if accion == 'telegram_conectar':
                url = telegram.url_para_conectar(usuario)
                # En el telefono se abre Telegram directo. En la computadora
                # se queda aqui y muestra el QR para escanearlo con el
                # telefono: no todos tienen Telegram en la computadora.
                if es_telefono(request):
                    return redirect(url)
            if accion == 'telegram_quitar':
                telegram.desconectar(usuario)
                msg = _('Telegram disconnected. WMS notices will not reach you there anymore.')
            elif accion == 'telegram_probar':
                error = telegram.mandar_prueba(usuario)
                if error:
                    msg, msg_error = _('The test message did not go out: %(error)s') % {
                        'error': error}, True
                else:
                    msg = _('Test message sent. Check Telegram.')

    # Una conexion de Telegram a medias: que el webhook este puesto, para que
    # el *Iniciar* que ya se pulso llegue y se complete.
    if (telegram.configurado() and vistas_push.puede_recibir_push(perfil)
            and usuario_tiene_telegram_pendiente(usuario)):
        telegram.asegurar_webhook()

    telegram_pendiente = (telegram.pendiente_de(usuario)
                          if telegram.configurado() and vistas_push.puede_recibir_push(perfil)
                          else None)
    cliente_sms = cliente_con_sms(perfil)
    return render(request, 'warehouse/cuenta.html', {
        'perfil': perfil,
        'tenant': perfil.tenant if perfil else None,
        'rol_de_plataforma': PlatformUser.objects.filter(user=usuario).first(),
        'volver_a': _de_donde_viene(usuario, request),
        'msg': msg, 'msg_error': msg_error, 'seccion': seccion,
        # El aviso de que la recuperacion no funcionara sin correo se pinta
        # aqui, en la pantalla donde se arregla, y no solo cuando ya es tarde.
        'correo_del_sistema': bool(settings.DEFAULT_FROM_EMAIL),
        # Los avisos push, para operadores y usuarios de cliente; cada uno ve
        # el texto de lo que le puede llegar. Sin llaves en el entorno la
        # tarjeta dice que falta configurarlo en vez de ofrecer un boton que no
        # puede funcionar.
        'push_para_mi': vistas_push.puede_recibir_push(perfil),
        'push_es_cliente': bool(perfil and perfil.is_customer()),
        'push_llave': avisos_push.llave_publica() if avisos_push.push_disponible() else '',
        # Si las llaves de Render estan mal pegadas, se dice aqui, que es donde
        # se nota: el aviso de prueba fallaria sin explicar por que.
        'push_problema': (avisos_push.problema_con_las_llaves()
                          if avisos_push.push_disponible() else ''),
        'push_dispositivos': usuario.push_subscriptions.count(),
        # Telegram, para los mismos que el push, si la plataforma tiene bot.
        'telegram_para_mi': (vistas_push.puede_recibir_push(perfil)
                             and telegram.configurado()),
        'telegram_enlace': telegram.enlace_de(usuario),
        'telegram_bot': telegram.nombre_del_bot(),
        # Una conexion a medias: su codigo, para mandarlo a mano si Telegram
        # abrio el chat sin el boton Iniciar (pasa en Telegram Desktop cuando
        # el chat ya existia) y solo salio un `/start` sin codigo.
        'telegram_pendiente': telegram_pendiente,
        'telegram_qr': (mark_safe(telegram.qr_svg(telegram.url_con_codigo(telegram_pendiente.codigo)))
                        if telegram_pendiente else ''),
        'sms_cliente': cliente_sms,
        # Con un error se devuelve lo que se tecleo, para corregirlo.
        'sms_phone_bonito': (sms_escrito if sms_escrito is not None
                             else sms.bonito(cliente_sms.sms_phone) if cliente_sms else ''),
        'sms_texto': sms.texto_del_consentimiento(cliente_sms) if cliente_sms else '',
    })


# ── LA RECUPERACION DESDE FUERA ───────────────────────────────────────────────
#
# Las cuatro pantallas de Django con sus plantillas puestas. Se declaran como
# clases y no con `as_view(...)` en las rutas para que el fichero de rutas siga
# leyendose de un vistazo.

class FormularioDeRecuperacion(PasswordResetForm):
    """
    El de Django, con el envío anotado en la bitácora.

    La recuperación es el correo que más importa que llegue —quien lo pide ya
    no puede entrar— y era de los que no dejaban rastro. Con el renglón, el
    webhook de Resend puede marcar el rebote y soporte ve por qué no llegó.

    El cuerpo se arma igual que en Django. Lo que no cambia es que un fallo se
    anota y **no sube**, por dos razones. Django lo calla a propósito, porque
    contestar distinto según si el correo salió delataría qué direcciones
    tienen cuenta. Y el servidor de correo es lo que más se cae de todo esto:
    con `EMAIL_TIMEOUT` a diez segundos, dejarlo subir le daría a quien perdió
    su contraseña un "Internal Server Error", justo cuando ya no puede entrar.

    Por eso la vista no necesita atrapar nada. Antes lo hacía para pintar «no se
    pudo enviar», pero desde que Django calla el fallo ese aviso nunca salía.
    """

    def send_mail(self, subject_template_name, email_template_name, context,
                  from_email, to_email, html_email_template_name=None):
        from .notifications import enviar_y_registrar

        asunto = ''.join(loader.render_to_string(subject_template_name,
                                                 context).splitlines())
        cuerpo = loader.render_to_string(email_template_name, context)
        correo = EmailMultiAlternatives(asunto, cuerpo, from_email, [to_email])
        if html_email_template_name is not None:
            correo.attach_alternative(
                loader.render_to_string(html_email_template_name, context),
                'text/html')

        usuario = context['user']
        perfil = UserProfile.objects.filter(user=usuario).select_related('tenant').first()
        try:
            enviar_y_registrar(correo, 'PASSWORD_RESET',
                               tenant=perfil.tenant if perfil else None,
                               triggered_by=usuario)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                'No se pudo enviar el correo de recuperacion al usuario %s',
                usuario.pk)


class PedirElEnlace(auth_views.PasswordResetView):
    form_class = FormularioDeRecuperacion
    template_name = 'warehouse/password/reset_form.html'
    email_template_name = 'warehouse/password/reset_email.txt'
    html_email_template_name = 'warehouse/password/reset_email.html'
    subject_template_name = 'warehouse/password/reset_subject.txt'
    success_url = reverse_lazy('password_reset_done')

    @property
    def from_email(self):
        return settings.DEFAULT_FROM_EMAIL


class EnlaceEnviado(auth_views.PasswordResetDoneView):
    template_name = 'warehouse/password/reset_done.html'


class EscribirLaNueva(auth_views.PasswordResetConfirmView):
    template_name = 'warehouse/password/reset_confirm.html'
    success_url = reverse_lazy('password_reset_complete')


class YaEstaCambiada(auth_views.PasswordResetCompleteView):
    template_name = 'warehouse/password/reset_complete.html'
