"""
El costo de cada WhatsApp y SMS y el consumo por empresa. Twilio se sustituye
por un doble: lo que se prueba es lo que el WMS hace con lo que contesta.
"""
import sys
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from . import costos_twilio
from .models import NotificationLog, PlatformUser, Tenant, UserProfile

CON_TWILIO = override_settings(TWILIO_ACCOUNT_SID='AC123', TWILIO_AUTH_TOKEN='tok')
SIN_TWILIO = override_settings(TWILIO_ACCOUNT_SID='', TWILIO_AUTH_TOKEN='')


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.norte = Tenant.objects.create(name='Almacenes del Norte', type='organization',
                                          subdomain='norte')
        cls.sur = Tenant.objects.create(name='Bodegas del Sur', type='organization',
                                        subdomain='sur')
        cls.plat = User.objects.create_user('plat', password='x')
        PlatformUser.objects.create(user=cls.plat, role='staff')
        cls.operador = User.objects.create_user('ope', password='x')
        UserProfile.objects.create(user=cls.operador, tenant=cls.norte, role='admin')

    def _log(self, tenant, canal='SMS', sid='SM1', hace=timedelta(minutes=10),
             estado='SENT', **extra):
        r = NotificationLog.objects.create(tenant=tenant, channel=canal,
                                           event='OPERATION_CREATED', status=estado,
                                           provider_id=sid, **extra)
        NotificationLog.objects.filter(pk=r.pk).update(created_at=timezone.now() - hace)
        r.refresh_from_db()
        return r


class PrecioTests(Base):

    def test_el_precio_negativo_de_twilio_se_guarda_en_positivo(self):
        r = self._log(self.norte)
        ok = costos_twilio.aplicar_precio(r, SimpleNamespace(
            price='-0.00790', price_unit='USD', num_segments='2'))
        self.assertTrue(ok)
        r.refresh_from_db()
        self.assertEqual((r.costo, r.moneda, r.segmentos), (Decimal('0.00790'), 'USD', 2))

    def test_sin_precio_todavia_no_se_toca(self):
        r = self._log(self.norte)
        self.assertFalse(costos_twilio.aplicar_precio(r, SimpleNamespace(price=None)))
        r.refresh_from_db()
        self.assertIsNone(r.costo)

    def test_solo_se_preguntan_los_de_twilio_recientes_y_sin_precio(self):
        bueno = self._log(self.norte, sid='SMaaa')
        self._log(self.norte, sid='wamid.HBgM')                          # Meta directo
        self._log(self.norte, sid='SMbbb', hace=timedelta(seconds=30))   # muy reciente
        self._log(self.norte, sid='SMccc', hace=timedelta(days=40))      # ya no llegara
        self._log(self.norte, sid='SMddd', costo=Decimal('0.01'))        # ya lo tiene
        self._log(self.norte, canal='EMAIL', sid='SMeee')                # no se paga
        self.assertEqual(list(costos_twilio.pendientes()), [bueno])

    @CON_TWILIO
    def test_completar_pregunta_a_twilio_y_guarda(self):
        r = self._log(self.norte, sid='SMaaa')
        cliente = MagicMock()
        cliente.messages.return_value.fetch.return_value = SimpleNamespace(
            price='-0.0420', price_unit='usd', num_segments='1')
        with patch.object(costos_twilio, '_cliente', return_value=cliente):
            self.assertEqual(costos_twilio.completar_costos(), (1, 0, []))
        cliente.messages.assert_called_with('SMaaa')
        r.refresh_from_db()
        self.assertEqual((r.costo, r.moneda), (Decimal('0.0420'), 'USD'))

    @CON_TWILIO
    def test_un_error_de_twilio_no_detiene_a_los_demas(self):
        self._log(self.norte, sid='SMmal')
        bien = self._log(self.norte, sid='SMbien')
        cliente = MagicMock()

        def mensaje(sid):
            m = MagicMock()
            if sid == 'SMmal':
                m.fetch.side_effect = RuntimeError('404')
            else:
                m.fetch.return_value = SimpleNamespace(price='-0.01', price_unit='USD',
                                                       num_segments='1')
            return m
        cliente.messages.side_effect = mensaje
        with patch.object(costos_twilio, '_cliente', return_value=cliente):
            con, sin, errores = costos_twilio.completar_costos()
        self.assertEqual((con, sin, len(errores)), (1, 0, 1))
        bien.refresh_from_db()
        self.assertEqual(bien.costo, Decimal('0.01'))

    @SIN_TWILIO
    def test_sin_twilio_no_hace_nada(self):
        self._log(self.norte)
        self.assertEqual(costos_twilio.completar_costos(), (0, 0, ['twilio_not_configured']))

    @CON_TWILIO
    def test_sin_la_libreria_no_revienta(self):
        self._log(self.norte)
        with patch.object(costos_twilio, '_cliente', side_effect=ImportError('twilio')):
            con, sin, errores = costos_twilio.completar_costos()
        self.assertEqual((con, sin), (0, 0))
        self.assertIn('twilio', errores[0])

    @SIN_TWILIO
    def test_el_comando_avisa_si_no_hay_twilio(self):
        from io import StringIO
        salida = StringIO()
        call_command('completar_costos_twilio', stdout=salida)
        self.assertIn('no esta configurado', salida.getvalue())


class ConsumoTests(Base):

    def _mes(self):
        hoy = timezone.localdate()
        return f'{hoy.year:04d}-{hoy.month:02d}'

    def test_suma_por_empresa_y_canal_sin_contar_omitidos(self):
        self._log(self.norte, 'SMS', costo=Decimal('0.04'), segmentos=1)
        self._log(self.norte, 'SMS', costo=Decimal('0.08'), segmentos=2)
        self._log(self.norte, 'WHATSAPP', costo=Decimal('0.005'))
        self._log(self.norte, 'WHATSAPP')                                 # sin precio aun
        self._log(self.norte, 'SMS', estado='SKIPPED', sid='')            # no salio
        self._log(self.norte, 'EMAIL', sid='re_1')                        # no se paga
        self._log(self.sur, 'SMS', costo=Decimal('0.50'), segmentos=10)
        filas, total = costos_twilio.consumo(*costos_twilio.mes_de(self._mes()))
        self.assertEqual([f['nombre'] for f in filas], ['Bodegas del Sur', 'Almacenes del Norte'])
        norte = filas[1]
        self.assertEqual(norte['SMS']['mensajes'], 2)
        self.assertEqual(norte['SMS']['segmentos'], 3)
        self.assertEqual(norte['WHATSAPP']['mensajes'], 2)
        self.assertEqual(norte['costo'], Decimal('0.125'))
        self.assertEqual(norte['sin_costo'], 1)
        self.assertEqual(total['mensajes'], 5)
        self.assertEqual(total['costo'], Decimal('0.625'))

    def test_el_mes_anterior_no_cuenta(self):
        self._log(self.norte, 'SMS', costo=Decimal('1'), hace=timedelta(days=70))
        filas, _total = costos_twilio.consumo(*costos_twilio.mes_de(self._mes()))
        self.assertEqual(filas, [])

    def test_los_de_prueba_sin_empresa_se_nombran(self):
        self._log(None, 'WHATSAPP', sid='wamid.X')
        filas, _total = costos_twilio.consumo(*costos_twilio.mes_de(self._mes()))
        self.assertEqual(filas[0]['nombre'], 'No company (tests)')

    def test_mes_mal_escrito(self):
        self.assertIsNone(costos_twilio.mes_de('diciembre'))
        inicio, fin = costos_twilio.mes_de('2026-12')
        self.assertEqual((inicio.month, fin.year, fin.month), (12, 2027, 1))

    def test_la_pantalla_la_ve_plataforma(self):
        self._log(self.norte, 'SMS', costo=Decimal('0.04'), segmentos=1)
        self.client.force_login(self.plat)
        r = self.client.get('/platform/consumo/')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Almacenes del Norte')
        self.assertContains(r, '0.0400')

    def test_un_operador_de_empresa_no_la_ve(self):
        self.client.force_login(self.operador)
        r = self.client.get('/platform/consumo/')
        self.assertNotEqual(r.status_code, 200)

    @SIN_TWILIO
    def test_el_boton_sin_twilio_lo_dice(self):
        self.client.force_login(self.plat)
        r = self.client.post('/platform/consumo/', {'mes': self._mes()})
        self.assertContains(r, 'Twilio is not configured')


@CON_TWILIO
class SidDelWhatsAppTests(Base):

    def test_el_whatsapp_por_twilio_guarda_su_sid(self):
        from . import notifications
        from .models import Catalog, WarehouseOperation
        cliente = Catalog.objects.create(tenant=self.norte, category='CUSTOMER', name='Uno')
        op = WarehouseOperation.objects.create(tenant=self.norte, operation_type='ENTRY',
                                               custom_id='ED1', customer=cliente)
        # Un `twilio` de mentira: la libreria puede no estar en la maquina
        # donde corren las pruebas, y aqui no se habla con Twilio.
        Client = MagicMock()
        Client.return_value.messages.create.return_value = SimpleNamespace(sid='SMwa1')
        falso = {'twilio': MagicMock(), 'twilio.rest': SimpleNamespace(Client=Client)}
        with override_settings(TWILIO_WHATSAPP_FROM='whatsapp:+14155238886'), \
                patch.dict(sys.modules, falso):
            enviado, _error = notifications._deliver_whatsapp(
                op, cliente, 'OPERATION_CREATED', '+5215512345678', 'hola')
        self.assertTrue(enviado)
        self.assertEqual(NotificationLog.objects.get(channel='WHATSAPP').provider_id, 'SMwa1')
