"""
Avisos por Telegram: como se conecta cada persona, a quien le llega, lo que
contesta el bot y lo que queda en la bitacora. La API de Telegram se sustituye
por un doble: lo que se prueba es lo que decide el WMS.
"""
import json
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings

from . import avisos_push, telegram
from .models import (Catalog, Conversation, EnlaceTelegram, LADO_CLIENTE, Message,
                     NotificationLog, Tenant, UserProfile, WarehouseOperation)

CON_BOT = override_settings(TELEGRAM_BOT_TOKEN='123:abc', TELEGRAM_BOT_USERNAME='@rdl360_avisos_bot',
                            VAPID_PUBLIC_KEY='', VAPID_PRIVATE_KEY='',
                            SITE_BASE_URL='https://wms.example.com')
SIN_BOT = override_settings(TELEGRAM_BOT_TOKEN='', TELEGRAM_BOT_USERNAME='')


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(
            name='Almacenes del Norte', type='organization', subdomain='norte')
        cls.cliente = Catalog.objects.create(
            tenant=cls.tenant, category='CUSTOMER', name='Cliente Uno, SA de CV',
            push_on_message=True, push_on_create=True, push_cliente_on_create=True)
        cls.ana = User.objects.create_user('ana', password='x')
        UserProfile.objects.create(user=cls.ana, tenant=cls.tenant, role='staff')
        cls.beto = User.objects.create_user('beto', password='x')
        UserProfile.objects.create(user=cls.beto, tenant=cls.tenant, role='admin')
        cls.del_cliente = User.objects.create_user('cli', password='x')
        UserProfile.objects.create(user=cls.del_cliente, tenant=cls.tenant,
                                   role='customer', customer=cls.cliente)

    def _operacion(self):
        return WarehouseOperation.objects.create(
            tenant=self.tenant, operation_type='ENTRY', custom_id='ED261212-0001',
            customer=self.cliente, description='Prueba')

    def _conectar(self, usuario, chat_id):
        return EnlaceTelegram.objects.create(user=usuario, chat_id=chat_id, nombre='@x')

    def _webhook(self, texto, chat_id=555, secreto=None, **de):
        update = {'message': {'text': texto, 'chat': {'id': chat_id, 'type': 'private'},
                              'from': dict({'language_code': 'es', 'username': 'ana_tg'}, **de)}}
        return self.client.post(
            '/webhooks/telegram/', data=json.dumps(update), content_type='application/json',
            HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN=secreto if secreto is not None else telegram.secreto())


def _api_ok(metodo, **datos):
    return True, {}, 200


@CON_BOT
class ConectarTests(Base):

    def test_en_el_telefono_conectar_lleva_al_bot_con_un_codigo(self):
        self.client.force_login(self.ana)
        r = self.client.post('/cuenta/', {'action': 'telegram_conectar'},
                             HTTP_USER_AGENT='Mozilla/5.0 (iPhone) Mobile/15E148')
        enlace = EnlaceTelegram.objects.get(user=self.ana)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r['Location'], f'https://t.me/rdl360_avisos_bot?start={enlace.codigo}')
        self.assertIsNone(enlace.chat_id)

    def test_en_la_computadora_muestra_el_qr(self):
        self.client.force_login(self.ana)
        r = self.client.post('/cuenta/', {'action': 'telegram_conectar'},
                             HTTP_USER_AGENT='Mozilla/5.0 (Windows NT 10.0) Chrome/120')
        enlace = EnlaceTelegram.objects.get(user=self.ana)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, '<svg width="200" height="200"')
        self.assertContains(r, f'/start {enlace.codigo}')

    def test_iniciar_en_el_bot_lo_conecta_y_le_contesta(self):
        self.client.force_login(self.ana)
        self.client.post('/cuenta/', {'action': 'telegram_conectar'})
        codigo = EnlaceTelegram.objects.get(user=self.ana).codigo
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            r = self._webhook(f'/start {codigo}')
        self.assertEqual(r.status_code, 200)
        enlace = EnlaceTelegram.objects.get(user=self.ana)
        self.assertEqual((enlace.chat_id, enlace.nombre, enlace.codigo), (555, '@ana_tg', None))
        self.assertIsNotNone(enlace.conectado_at)
        contestado = api.call_args.kwargs['text']
        self.assertIn('Almacenes del Norte', contestado)
        self.assertIn('/stop', contestado)

    def test_un_codigo_usado_o_inventado_no_conecta(self):
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            self._webhook('/start inventado')
        self.assertFalse(EnlaceTelegram.objects.exists())
        self.assertIn('venció', api.call_args.kwargs['text'])

    def test_sin_la_contrasena_de_telegram_no_entra(self):
        self.client.force_login(self.ana)
        self.client.post('/cuenta/', {'action': 'telegram_conectar'})
        codigo = EnlaceTelegram.objects.get(user=self.ana).codigo
        r = self._webhook(f'/start {codigo}', secreto='otra')
        self.assertEqual(r.status_code, 403)
        self.assertIsNone(EnlaceTelegram.objects.get(user=self.ana).chat_id)

    def test_stop_lo_desconecta(self):
        self._conectar(self.ana, 555)
        with patch.object(telegram, '_api', side_effect=_api_ok):
            self._webhook('/stop')
        self.assertFalse(EnlaceTelegram.objects.exists())

    def test_los_grupos_no_cuentan(self):
        update = {'message': {'text': '/stop', 'chat': {'id': 555, 'type': 'group'}}}
        self._conectar(self.ana, 555)
        with patch.object(telegram, '_api', side_effect=_api_ok):
            self.client.post('/webhooks/telegram/', data=json.dumps(update),
                             content_type='application/json',
                             HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN=telegram.secreto())
        self.assertTrue(EnlaceTelegram.objects.exists())


@CON_BOT
class WebhookSoloTests(Base):

    def setUp(self):
        telegram._webhook_listo = False

    def test_conectar_registra_el_webhook_si_telegram_no_lo_tiene(self):
        llamadas = []

        def api(metodo, **datos):
            llamadas.append((metodo, datos))
            return True, ({'url': ''} if metodo == 'getWebhookInfo' else {}), 200
        self.client.force_login(self.ana)
        with patch.object(telegram, '_api', side_effect=api):
            self.client.post('/cuenta/', {'action': 'telegram_conectar'})
            self.client.post('/cuenta/', {'action': 'telegram_conectar'})
        self.assertEqual([m for m, _d in llamadas], ['getWebhookInfo', 'setWebhook'])
        self.assertFalse(llamadas[1][1]['drop_pending_updates'])

    def test_si_ya_lo_tiene_no_lo_toca(self):
        def api(metodo, **datos):
            return True, {'url': telegram.url_del_webhook()}, 200
        with patch.object(telegram, '_api', side_effect=api) as llamada:
            telegram.asegurar_webhook()
        self.assertEqual(llamada.call_count, 1)

    def test_una_conexion_pendiente_lo_revisa_al_abrir_mi_cuenta(self):
        EnlaceTelegram.objects.create(user=self.ana, codigo='abc')
        self.client.force_login(self.ana)
        with patch.object(telegram, '_api', return_value=(True, {'url': ''}, 200)) as api:
            self.client.get('/cuenta/')
        self.assertEqual(api.call_args_list[0].args[0], 'getWebhookInfo')


class MiCuentaTests(Base):

    @SIN_BOT
    def test_sin_bot_no_hay_tarjeta(self):
        self.client.force_login(self.ana)
        self.assertNotContains(self.client.get('/cuenta/'), 'id="telegram"')

    @CON_BOT
    def test_la_ven_operadores_y_usuarios_del_cliente(self):
        for usuario in (self.ana, self.del_cliente):
            self.client.force_login(usuario)
            r = self.client.get('/cuenta/')
            self.assertContains(r, 'id="telegram"')
            self.assertContains(r, 'telegram_conectar')

    @CON_BOT
    def test_a_medias_muestra_el_mensaje_con_su_codigo(self):
        EnlaceTelegram.objects.create(user=self.ana, codigo='Cod3_x')
        self.client.force_login(self.ana)
        with patch.object(telegram, '_api', return_value=(True, {'url': telegram.url_del_webhook()}, 200)):
            r = self.client.get('/cuenta/')
        self.assertContains(r, '/start Cod3_x')
        self.assertContains(r, 'https://t.me/rdl360_avisos_bot?start=Cod3_x')
        self.assertNotContains(r, 'telegram_conectar')

    @CON_BOT
    def test_el_codigo_mandado_a_mano_tambien_conecta(self):
        EnlaceTelegram.objects.create(user=self.ana, codigo='Cod3_x')
        with patch.object(telegram, '_api', side_effect=_api_ok):
            self._webhook('/start Cod3_x')
        self.assertEqual(EnlaceTelegram.objects.get(user=self.ana).chat_id, 555)

    @CON_BOT
    def test_conectado_se_puede_probar_y_desconectar(self):
        self._conectar(self.ana, 555)
        self.client.force_login(self.ana)
        r = self.client.get('/cuenta/')
        self.assertContains(r, 'telegram_probar')
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            r = self.client.post('/cuenta/', {'action': 'telegram_probar'})
        self.assertContains(r, 'Check Telegram')
        self.assertEqual(api.call_args.kwargs['chat_id'], 555)
        self.client.post('/cuenta/', {'action': 'telegram_quitar'})
        self.assertFalse(EnlaceTelegram.objects.exists())


@CON_BOT
class AvisosTests(Base):

    def test_operacion_nueva_llega_a_los_operadores_conectados_sin_push(self):
        self._conectar(self.beto, 777)
        self._conectar(self.ana, 555)
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            self.assertTrue(avisos_push.avisar_operacion_nueva(self._operacion(),
                                                               triggered_by=self.ana))
        # A quien la registro no le suena.
        self.assertEqual([c.kwargs['chat_id'] for c in api.call_args_list], [777])
        texto = api.call_args.kwargs['text']
        self.assertIn('ED261212-0001', texto)
        self.assertIn('https://wms.example.com/mobile/?tab=digital&amp;q=ED261212-0001', texto)
        log = NotificationLog.objects.get(channel='TELEGRAM')
        self.assertEqual((log.status, log.recipient), ('SENT', 'beto'))
        self.assertFalse(NotificationLog.objects.filter(channel='PUSH').exists())

    def test_respeta_la_casilla_de_la_ficha(self):
        self._conectar(self.beto, 777)
        self.cliente.push_on_create = False
        self.cliente.save()
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            avisos_push.avisar_operacion_nueva(self._operacion(), triggered_by=self.ana)
        api.assert_not_called()

    def test_al_cliente_le_llega_la_suya(self):
        self._conectar(self.del_cliente, 888)
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            avisos_push.avisar_al_cliente_operacion(self._operacion())
        self.assertEqual(api.call_args.kwargs['chat_id'], 888)

    def test_mensaje_del_cliente(self):
        self._conectar(self.beto, 777)
        op = self._operacion()
        conv = Conversation.objects.create(tenant=self.tenant, operation=op)
        m = Message.objects.create(conversation=conv, side=LADO_CLIENTE,
                                   author=self.del_cliente, author_name='cli',
                                   body='¿Ya llegó?')
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            avisos_push.avisar_mensaje_del_cliente(conv, mensaje=m, triggered_by=self.del_cliente)
        self.assertIn('¿Ya llegó?', api.call_args.kwargs['text'])

    def test_nadie_conectado_no_deja_renglon(self):
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            avisos_push.avisar_operacion_nueva(self._operacion(), triggered_by=self.ana)
        api.assert_not_called()
        self.assertFalse(NotificationLog.objects.filter(channel='TELEGRAM').exists())

    def test_si_lo_bloqueo_se_desconecta(self):
        self._conectar(self.beto, 777)
        with patch.object(telegram, '_api',
                          return_value=(False, 'Forbidden: bot was blocked by the user', 403)):
            self.assertFalse(avisos_push.avisar_operacion_nueva(self._operacion(),
                                                                triggered_by=self.ana))
        self.assertFalse(EnlaceTelegram.objects.exists())
        self.assertEqual(NotificationLog.objects.get(channel='TELEGRAM').status, 'FAILED')

    def test_un_error_del_mensaje_no_lo_desconecta(self):
        self._conectar(self.beto, 777)
        with patch.object(telegram, '_api',
                          return_value=(False, "Bad Request: can't parse entities", 400)):
            avisos_push.avisar_operacion_nueva(self._operacion(), triggered_by=self.ana)
        self.assertTrue(EnlaceTelegram.objects.exists())


class ComandoTests(TestCase):

    @SIN_BOT
    def test_sin_bot_no_hace_nada(self):
        salida = StringIO()
        call_command('telegram_webhook', stdout=salida)
        self.assertIn('no esta configurado', salida.getvalue())

    @CON_BOT
    def test_con_bot_registra_el_webhook_con_su_secreto(self):
        with patch.object(telegram, '_api', side_effect=_api_ok) as api:
            call_command('telegram_webhook', stdout=StringIO())
        args, kwargs = api.call_args
        self.assertEqual(args[0], 'setWebhook')
        self.assertEqual(kwargs['url'], 'https://wms.example.com/webhooks/telegram/')
        self.assertEqual(kwargs['secret_token'], telegram.secreto())
