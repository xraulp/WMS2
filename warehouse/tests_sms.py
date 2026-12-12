"""
El celular de SMS del cliente y su consentimiento: quien lo da, quien lo
quita, que pasa al cambiar el numero y que queda en el historial.
"""
from django.contrib.auth.models import User
from django.test import TestCase

from . import sms
from .models import Catalog, ConsentimientoSms, Tenant, UserProfile


class NormalizarTests(TestCase):

    def test_numeros_de_mexico(self):
        for crudo in ['+52 55 1234 5678', '+52 (55) 1234-5678', '0052 5512345678',
                      '+521 55 1234 5678']:
            self.assertEqual(sms.normalizar(crudo), ('+525512345678', None), crudo)

    def test_numeros_de_estados_unidos(self):
        self.assertEqual(sms.normalizar('+1 (915) 555-0123'), ('+19155550123', None))

    def test_sin_codigo_de_pais_no_sirve(self):
        numero, error = sms.normalizar('55 1234 5678')
        self.assertEqual(numero, '')
        self.assertIn('+52', error)

    def test_otros_paises_y_largos_raros_no_sirven(self):
        self.assertTrue(sms.normalizar('+34 612 345 678')[1])
        self.assertTrue(sms.normalizar('+52 55 1234 567')[1])

    def test_vacio_no_es_error(self):
        self.assertEqual(sms.normalizar('  '), ('', None))

    def test_se_lee_con_espacios(self):
        self.assertEqual(sms.bonito('+525512345678'), '+52 55 1234 5678')
        self.assertEqual(sms.bonito('+19155550123'), '+1 915 555 0123')


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(
            name='Almacenes del Norte', type='organization', subdomain='norte')
        cls.cliente = Catalog.objects.create(
            tenant=cls.tenant, category='CUSTOMER', name='Cliente Uno, SA de CV')
        cls.otro = Catalog.objects.create(
            tenant=cls.tenant, category='CUSTOMER', name='Cliente Dos')
        cls.admin = User.objects.create_user('beto', password='x')
        UserProfile.objects.create(user=cls.admin, tenant=cls.tenant, role='admin')
        cls.del_cliente = User.objects.create_user('cli', password='x')
        UserProfile.objects.create(user=cls.del_cliente, tenant=cls.tenant,
                                   role='customer', customer=cls.cliente)

    def _ficha(self, **datos):
        self.client.force_login(self.admin)
        base = {'name': self.cliente.name, 'notify_email': 'on'}
        base.update(datos)
        r = self.client.post(f'/catalog/{self.cliente.pk}/edit/', base)
        self.cliente.refresh_from_db()
        return r

    def _cuenta(self, **datos):
        self.client.force_login(self.del_cliente)
        r = self.client.post('/cuenta/', dict(action='sms', **datos))
        self.cliente.refresh_from_db()
        return r


class FichaTests(Base):

    def test_el_operador_autoriza_y_queda_quien_y_cuando(self):
        self._ficha(sms_phone='+52 55 1234 5678', sms_consent='on', notify_sms='on',
                    notify_on_create='on')
        self.assertEqual(self.cliente.sms_phone, '+525512345678')
        self.assertTrue(self.cliente.sms_autorizado)
        self.assertTrue(self.cliente.notify_sms)
        self.assertEqual(self.cliente.sms_consent_by, self.admin)
        self.assertEqual(self.cliente.sms_consent_via, 'FICHA')
        alta = ConsentimientoSms.objects.get()
        self.assertEqual((alta.accion, alta.via, alta.phone, alta.user),
                         ('ALTA', 'FICHA', '+525512345678', self.admin))
        self.assertIn('Almacenes del Norte', alta.texto)
        self.assertTrue(self.cliente.wants_notification('SMS', 'OPERATION_CREATED'))

    def test_sin_la_casilla_hay_numero_pero_no_se_manda(self):
        self._ficha(sms_phone='+52 55 1234 5678', notify_sms='on')
        self.assertEqual(self.cliente.sms_phone, '+525512345678')
        self.assertFalse(self.cliente.sms_autorizado)
        self.assertFalse(self.cliente.wants_notification('SMS', 'OPERATION_CREATED'))

    def test_un_numero_mal_escrito_no_guarda_nada_y_avisa_en_el_formulario(self):
        r = self._ficha(sms_phone='55 1234 5678', sms_consent='on',
                        contact_email='nuevo@uno.com')
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r['HX-Retarget'], '#ced-error')
        self.assertContains(r, '+52', status_code=422)
        self.assertEqual(self.cliente.sms_phone, '')
        self.assertNotEqual(self.cliente.contact_email, 'nuevo@uno.com')
        self.assertFalse(ConsentimientoSms.objects.exists())

    def test_cambiar_el_numero_quita_la_autorizacion(self):
        self._ficha(sms_phone='+52 55 1234 5678', sms_consent='on')
        self._ficha(sms_phone='+52 81 1111 2222', sms_consent='on')
        # La casilla iba marcada, pero era la del numero anterior: el nuevo
        # queda autorizado con un renglon propio, y el viejo dado de baja.
        acciones = list(ConsentimientoSms.objects.order_by('created_at', 'id')
                        .values_list('accion', 'phone'))
        self.assertEqual(acciones, [('ALTA', '+525512345678'),
                                    ('BAJA', '+525512345678'),
                                    ('ALTA', '+528111112222')])

    def test_desmarcar_la_casilla_retira_y_queda_anotado(self):
        self._ficha(sms_phone='+52 55 1234 5678', sms_consent='on')
        self._ficha(sms_phone='+52 55 1234 5678')
        self.assertFalse(self.cliente.sms_autorizado)
        self.assertFalse(self.cliente.sms_baja_del_cliente)
        self.assertEqual(ConsentimientoSms.objects.filter(accion='BAJA').count(), 1)

    def test_la_ficha_muestra_el_numero_y_la_casilla(self):
        self._ficha(sms_phone='+52 55 1234 5678', sms_consent='on')
        r = self.client.get(f'/catalog/{self.cliente.pk}/edit/')
        self.assertContains(r, 'value="+52 55 1234 5678"')
        self.assertContains(r, 'name="sms_consent"')
        self.assertContains(r, 'id="ced-error"')

    def test_el_cliente_no_puede_editar_la_ficha(self):
        self.client.force_login(self.del_cliente)
        r = self.client.post(f'/catalog/{self.cliente.pk}/edit/', {
            'name': 'x', 'sms_phone': '+52 55 1234 5678', 'sms_consent': 'on'})
        self.assertEqual(r.status_code, 403)


class MiCuentaTests(Base):

    def test_el_cliente_autoriza_su_numero(self):
        r = self._cuenta(sms_phone='+52 55 1234 5678', sms_consent='on')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(self.cliente.sms_autorizado)
        self.assertEqual(self.cliente.sms_consent_via, 'CUENTA')
        self.assertEqual(self.cliente.sms_consent_by, self.del_cliente)
        self.assertEqual(ConsentimientoSms.objects.get().via, 'CUENTA')
        self.assertContains(r, 'Stop receiving SMS')

    def test_sin_marcar_la_casilla_no_queda_autorizado(self):
        self._cuenta(sms_phone='+52 55 1234 5678')
        self.assertFalse(self.cliente.sms_autorizado)

    def test_la_baja_del_cliente_solo_la_deshace_el_cliente(self):
        self._ficha(sms_phone='+52 55 1234 5678', sms_consent='on')
        self._cuenta(sms_off='1')
        self.assertFalse(self.cliente.sms_autorizado)
        self.assertTrue(self.cliente.sms_baja_del_cliente)

        # La ficha ya no puede volver a prenderlo.
        r = self._ficha(sms_phone='+52 55 1234 5678', sms_consent='on')
        self.assertEqual(r.status_code, 422)
        self.assertFalse(self.cliente.sms_autorizado)
        r = self.client.get(f'/catalog/{self.cliente.pk}/edit/')
        self.assertContains(r, 'only the customer can turn them back on')

        # El cliente si.
        self._cuenta(sms_phone='+52 55 1234 5678', sms_consent='on')
        self.assertTrue(self.cliente.sms_autorizado)
        self.assertFalse(self.cliente.sms_baja_del_cliente)

    def test_guardar_la_ficha_con_la_casilla_bloqueada_no_falla(self):
        # La casilla bloqueada no viaja en el formulario: guardar otra cosa
        # de la ficha no debe chocar con la baja del cliente.
        self._ficha(sms_phone='+52 55 1234 5678', sms_consent='on')
        self._cuenta(sms_off='1')
        r = self._ficha(sms_phone='+52 55 1234 5678', notes='otra cosa')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.cliente.notes, 'otra cosa')
        self.assertTrue(self.cliente.sms_baja_del_cliente)

    def test_un_numero_mal_escrito_se_devuelve_para_corregirlo(self):
        r = self._cuenta(sms_phone='5512345678', sms_consent='on')
        self.assertContains(r, 'value="5512345678"')
        self.assertFalse(self.cliente.sms_autorizado)

    def test_la_tarjeta_solo_la_ve_el_usuario_del_cliente(self):
        self.client.force_login(self.del_cliente)
        r = self.client.get('/cuenta/')
        self.assertContains(r, 'id="sms"')
        self.assertContains(r, 'Almacenes del Norte')
        self.assertContains(r, 'https://rdl360.com/privacidad')
        self.client.force_login(self.admin)
        r = self.client.get('/cuenta/')
        self.assertNotContains(r, 'id="sms"')

    def test_el_operador_no_puede_tocar_los_sms_desde_su_cuenta(self):
        self.client.force_login(self.admin)
        self.client.post('/cuenta/', {'action': 'sms', 'sms_phone': '+52 55 1234 5678',
                                      'sms_consent': 'on'})
        self.assertFalse(ConsentimientoSms.objects.exists())
