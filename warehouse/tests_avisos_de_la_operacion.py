"""
La seccion «Avisos» del detalle de una operacion: el operador ve que salio, por
que canal, a quien y, si no salio, por que. El cliente no la ve.
"""
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import translation

from .avisos_de_la_operacion import avisos_de
from .models import Catalog, NotificationLog, Tenant, UserProfile, WarehouseOperation


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(name='Almacenes del Norte', type='organization',
                                           subdomain='norte')
        cls.cliente = Catalog.objects.create(tenant=cls.tenant, category='CUSTOMER',
                                             name='Cliente Uno')
        cls.ana = User.objects.create_user('ana', password='x')
        UserProfile.objects.create(user=cls.ana, tenant=cls.tenant, role='staff')
        cls.cli = User.objects.create_user('cli', password='x')
        UserProfile.objects.create(user=cls.cli, tenant=cls.tenant, role='customer',
                                   customer=cls.cliente)
        cls.op = WarehouseOperation.objects.create(
            tenant=cls.tenant, operation_type='ENTRY', custom_id='ED261213-0009',
            customer=cls.cliente)
        cls.otra = WarehouseOperation.objects.create(
            tenant=cls.tenant, operation_type='ENTRY', custom_id='ED261213-0010',
            customer=cls.cliente)

    def _log(self, canal, estado, op=None, **extra):
        return NotificationLog.objects.create(
            tenant=self.tenant, operation=op or self.op, customer=self.cliente,
            channel=canal, event='OPERATION_CREATED', status=estado, **extra)


class AvisosDeTests(Base):

    def test_cuenta_los_que_salieron_y_los_que_no(self):
        self._log('EMAIL', 'DELIVERED', recipient='cliente@example.com')
        self._log('TELEGRAM', 'SENT', recipient='cli')
        self._log('PUSH', 'SKIPPED', recipient='cli', detail='no_devices')
        self._log('WHATSAPP', 'SKIPPED', detail='no_recipient')
        self._log('EMAIL', 'SENT', op=self.otra)                  # de otra operacion
        renglones, enviados, sin_enviar = avisos_de(self.op)
        self.assertEqual((len(renglones), enviados, sin_enviar), (4, 2, 2))

    def test_los_motivos_van_en_palabras(self):
        self._log('PUSH', 'SKIPPED', detail='no_devices')
        self._log('WHATSAPP', 'SKIPPED', detail='no_recipient')
        self._log('EMAIL', 'SKIPPED', detail='no_recipient')
        self._log('SMS', 'FAILED', detail='HTTP 500 Twilio exploto')
        with translation.override('es'):
            renglones, _e, _s = avisos_de(self.op)
        motivos = {r['canal']: r['motivo'] for r in renglones}
        self.assertEqual(motivos['Aviso en el teléfono (push)'],
                         'Nadie activó este aviso en Mi cuenta.')
        self.assertEqual(motivos['WhatsApp'], 'La ficha del cliente no tiene número de teléfono.')
        self.assertEqual(motivos['Correo'], 'La ficha del cliente no tiene correo.')
        fallo = next(r for r in renglones if r['canal'] == 'SMS')
        self.assertEqual(fallo['motivo'], 'No se pudo enviar.')
        self.assertEqual(fallo['crudo'], 'HTTP 500 Twilio exploto')
        self.assertEqual(fallo['tono'], 'mal')

    def test_un_motivo_desconocido_no_se_muestra_crudo(self):
        self._log('PUSH', 'SKIPPED', detail='algo_nuevo_interno')
        renglones, _e, _s = avisos_de(self.op)
        self.assertNotIn('algo_nuevo_interno', renglones[0]['motivo'])


class PantallaTests(Base):

    def test_el_operador_ve_los_avisos_en_el_detalle(self):
        self._log('TELEGRAM', 'SENT', recipient='cli')
        self._log('PUSH', 'SKIPPED', recipient='beto', detail='no_devices')
        self.client.force_login(self.ana)
        r = self.client.get(f'/operations/{self.op.pk}/', HTTP_ACCEPT_LANGUAGE='es')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'class="op-avisos"')
        self.assertContains(r, '1 enviado')
        self.assertContains(r, '1 sin enviar')
        self.assertContains(r, 'Telegram')
        self.assertContains(r, 'Nadie activó este aviso en Mi cuenta.')

    def test_sin_avisos_lo_dice(self):
        self.client.force_login(self.ana)
        r = self.client.get(f'/operations/{self.op.pk}/', HTTP_ACCEPT_LANGUAGE='es')
        self.assertContains(r, 'class="op-avisos"')
        self.assertContains(r, 'Ninguno todavía')

    def test_el_cliente_no_ve_la_seccion(self):
        self._log('PUSH', 'SKIPPED', recipient='ana, beto', detail='no_devices')
        self.client.force_login(self.cli)
        r = self.client.get(f'/operations/{self.op.pk}/')
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'op-avisos')
        self.assertNotContains(r, 'ana, beto')


class ParaQuienTests(Base):

    def test_el_push_dice_si_fue_al_cliente_o_al_equipo(self):
        self._log('PUSH', 'SKIPPED', recipient='cli', detail='no_devices')
        self._log('PUSH', 'SKIPPED', recipient='ana, beto', detail='no_devices')
        self._log('TELEGRAM', 'SKIPPED', detail='no_operators')
        self._log('EMAIL', 'DELIVERED', recipient='c@example.com')
        with translation.override('es'):
            renglones, _e, _s = avisos_de(self.op)
        para = [(r['canal'], r['a_quien'], r['para']) for r in reversed(renglones)]
        self.assertEqual(para, [
            ('Aviso en el teléfono (push)', 'cli', 'al cliente'),
            ('Aviso en el teléfono (push)', 'ana, beto', 'a tu equipo'),
            ('Telegram', '', 'a tu equipo'),
            ('Correo', 'c@example.com', 'al cliente'),
        ])

    def test_omitido_se_dice_sin_enviar(self):
        self._log('PUSH', 'SKIPPED', detail='no_devices')
        with translation.override('es'):
            renglones, _e, _s = avisos_de(self.op)
        self.assertEqual(renglones[0]['estado'], 'Sin enviar')

    def test_la_conversacion_en_curso_se_explica(self):
        self._log('PUSH', 'SKIPPED', detail='en_conversacion')
        with translation.override('es'):
            renglones, _e, _s = avisos_de(self.op)
        self.assertEqual(renglones[0]['motivo'],
                         'Conversación en curso: ya se avisó del primer mensaje.')

    def test_la_seccion_va_antes_de_los_datos(self):
        self.client.force_login(self.ana)
        html = self.client.get(f'/operations/{self.op.pk}/').content.decode()
        self.assertLess(html.index('class="op-avisos"'), html.index('ED261213-0009</div>'))
