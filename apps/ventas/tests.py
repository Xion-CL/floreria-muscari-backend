import hashlib
import hmac
import json
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.catalogo.models import Categoria, Producto
from apps.usuarios.models import Usuario
from apps.ventas import mercadopago
from apps.ventas.models import Pedido

SECRETO = 'secreto-de-prueba'


def firmar(data_id, request_id='req-1', ts='1700000000', secreto=SECRETO):
    manifiesto = f'id:{data_id.lower()};request-id:{request_id};ts:{ts};'
    v1 = hmac.new(secreto.encode(), manifiesto.encode(), hashlib.sha256).hexdigest()
    return {'HTTP_X_SIGNATURE': f'ts={ts},v1={v1}', 'HTTP_X_REQUEST_ID': request_id}


def datos_checkout(producto, cantidad=1, metodo='MERCADOPAGO'):
    return {
        'nombre_cliente': 'Ana Soto', 'email': 'ana@example.com', 'telefono': '+56 9 5555 0000',
        'direccion_entrega': 'Calle 1', 'comuna': 'Punta Arenas', 'ciudad': 'Punta Arenas',
        'metodo_pago': metodo, 'fecha_entrega_deseada': (timezone.localdate() + timedelta(days=2)).isoformat(),
        'items': json.dumps([{'id': producto.pk, 'quantity': cantidad}]),
    }


@override_settings(MP_ACCESS_TOKEN='TEST-token', MP_WEBHOOK_SECRET=SECRETO, MP_SANDBOX=True,
                   SITE_URL='https://floreria.example.com', MP_RESERVA_MINUTOS=60)
class MercadoPagoTests(TestCase):
    def setUp(self):
        cat = Categoria.objects.create(nombre='Ramos', icono='💐', orden=1)
        self.prod = Producto.objects.create(nombre='Ramo Rojo', categoria=cat, descripcion='Rosas',
                                            descripcion_corta='Rosas', precio_original=20000, stock=10)
        self.user = Usuario.objects.create_user('ana', 'ana@example.com', 'pw12345678')
        self.client.login(username='ana', password='pw12345678')

    # ---- helpers
    def _pedido_mp(self, cantidad=1):
        pref = {'id': 'PREF-1', 'init_point': 'https://mp.test/init', 'sandbox_init_point': 'https://mp.test/sandbox'}
        with mock.patch.object(mercadopago, '_llamar', return_value=pref) as llamar:
            resp = self.client.post(reverse('ventas:checkout'), datos_checkout(self.prod, cantidad))
        return resp, llamar

    def _pago(self, pedido, status='approved', monto=None, pid='111'):
        return {'id': int(pid), 'status': status, 'external_reference': str(pedido.pk),
                'transaction_amount': float(pedido.total if monto is None else monto), 'currency_id': 'CLP'}

    # ---- checkout
    def test_checkout_crea_pedido_pendiente_y_redirige_a_mercado_pago(self):
        resp, llamar = self._pedido_mp(2)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], 'https://mp.test/sandbox')
        pedido = Pedido.objects.get()
        self.assertEqual((pedido.estado, pedido.pago_realizado, pedido.mp_preference_id), ('PENDIENTE', False, 'PREF-1'))
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.stock, 8)  # reservado
        _, ruta, payload = llamar.call_args.args[:3]
        self.assertEqual(ruta, '/checkout/preferences')
        self.assertEqual(payload['external_reference'], str(pedido.pk))
        self.assertEqual(payload['notification_url'], 'https://floreria.example.com/compras/mp/webhook/')
        total_items = sum(i['unit_price'] * i['quantity'] for i in payload['items'])
        self.assertEqual(total_items, int(pedido.total))

    def test_checkout_error_de_mp_cancela_pedido_y_devuelve_stock(self):
        with mock.patch.object(mercadopago, '_llamar', side_effect=mercadopago.MercadoPagoError('x')):
            resp = self.client.post(reverse('ventas:checkout'), datos_checkout(self.prod, 3))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Pedido.objects.get().estado, 'CANCELADO')
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.stock, 10)

    @override_settings(MP_ACCESS_TOKEN='')
    def test_sin_credenciales_no_se_ofrece_mercado_pago(self):
        resp = self.client.get(reverse('ventas:checkout'))
        self.assertNotContains(resp, 'Mercado Pago</option>')
        resp = self.client.post(reverse('ventas:checkout'), datos_checkout(self.prod))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Pedido.objects.count(), 0)

    def test_monto_de_la_preferencia_ignora_precios_del_navegador(self):
        datos = datos_checkout(self.prod)
        datos['items'] = json.dumps([{'id': self.prod.pk, 'quantity': 1, 'price': 1}])
        with mock.patch.object(mercadopago, '_llamar',
                               return_value={'id': 'P', 'init_point': 'https://mp.test/i'}) as llamar:
            self.client.post(reverse('ventas:checkout'), datos)
        self.assertEqual(llamar.call_args.args[2]['items'][0]['unit_price'], 20000)

    @override_settings(MP_MONTO_PRUEBA=100)
    def test_modo_prototipo_cobra_solo_el_monto_minimo(self):
        _, llamar = self._pedido_mp(2)
        pedido = Pedido.objects.get()
        items = llamar.call_args.args[2]['items']
        self.assertEqual([(i['unit_price'], i['quantity']) for i in items], [(100, 1)])
        self.assertEqual(int(pedido.total), 2 * 20000 + 3500)  # conserva su total real (con envío)
        self.client.logout()
        self._webhook_monto(pedido, 100)
        pedido.refresh_from_db()
        self.assertTrue(pedido.pago_realizado)

    @override_settings(MP_MONTO_PRUEBA=100)
    def test_modo_prototipo_rechaza_pago_por_monto_distinto(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        self._webhook_monto(pedido, 20000)
        pedido.refresh_from_db()
        self.assertFalse(pedido.pago_realizado)

    def _webhook_monto(self, pedido, monto):
        return self._webhook(pedido, monto=monto)

    # ---- firma
    def test_firma_valida_e_invalida(self):
        h = firmar('123')
        self.assertTrue(mercadopago.firma_valida(x_signature=h['HTTP_X_SIGNATURE'], x_request_id='req-1', data_id='123'))
        self.assertFalse(mercadopago.firma_valida(x_signature=h['HTTP_X_SIGNATURE'], x_request_id='req-1', data_id='124'))
        self.assertFalse(mercadopago.firma_valida(x_signature='', x_request_id='req-1', data_id='123'))
        self.assertFalse(mercadopago.firma_valida(x_signature='ts=1,v1=abc', x_request_id='req-1', data_id='123'))

    # ---- webhook
    def _webhook(self, pedido, status='approved', monto=None, firma=True, pid='111'):
        extra = firmar(pid) if firma else {}
        with mock.patch.object(mercadopago, 'obtener_pago', return_value=self._pago(pedido, status, monto, pid)) as op:
            resp = self.client.post(f'{reverse("ventas:mp_webhook")}?type=payment&data.id={pid}',
                                    data='{}', content_type='application/json', **extra)
        return resp, op

    def test_webhook_aprobado_confirma_pedido_y_es_idempotente(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        self.client.logout()  # el webhook lo llama Mercado Pago, sin sesión ni CSRF
        resp, _ = self._webhook(pedido)
        self.assertEqual(resp.status_code, 200)
        pedido.refresh_from_db()
        self.assertEqual((pedido.pago_realizado, pedido.estado, pedido.mp_payment_id, pedido.mp_status),
                         (True, 'CONFIRMADO', '111', 'approved'))
        self._webhook(pedido)  # repetido
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.stock, 9)  # el stock no se toca de nuevo

    def test_webhook_firma_invalida_es_rechazado(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        resp, op = self._webhook(pedido, firma=False)
        self.assertEqual(resp.status_code, 401)
        op.assert_not_called()
        pedido.refresh_from_db()
        self.assertFalse(pedido.pago_realizado)

    def test_webhook_monto_distinto_no_marca_pagado(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        self._webhook(pedido, monto=100)
        pedido.refresh_from_db()
        self.assertFalse(pedido.pago_realizado)
        self.assertEqual(pedido.estado, 'PENDIENTE')

    def test_webhook_rechazado_registra_estado_y_mantiene_reserva(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        self._webhook(pedido, status='rejected')
        pedido.refresh_from_db()
        self.assertEqual((pedido.pago_realizado, pedido.estado, pedido.mp_status), (False, 'PENDIENTE', 'rejected'))

    def test_webhook_error_de_api_pide_reintento(self):
        self._pedido_mp()
        with mock.patch.object(mercadopago, 'obtener_pago', side_effect=mercadopago.MercadoPagoError('x')):
            resp = self.client.post(f'{reverse("ventas:mp_webhook")}?type=payment&data.id=111',
                                    data='{}', content_type='application/json', **firmar('111'))
        self.assertEqual(resp.status_code, 503)

    def test_webhook_otros_eventos_responden_200_sin_procesar(self):
        with mock.patch.object(mercadopago, 'obtener_pago') as op:
            resp = self.client.post(f'{reverse("ventas:mp_webhook")}?type=merchant_order&data.id=5',
                                    data='{}', content_type='application/json', **firmar('5'))
        self.assertEqual(resp.status_code, 200)
        op.assert_not_called()

    @override_settings(MP_WEBHOOK_SECRET='', DEBUG=False)
    def test_webhook_sin_clave_en_produccion_se_rechaza(self):
        resp = self.client.post(f'{reverse("ventas:mp_webhook")}?type=payment&data.id=1', data='{}',
                                content_type='application/json')
        self.assertEqual(resp.status_code, 401)

    # ---- retorno del cliente
    def test_retorno_aprobado_verifica_con_la_api(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        with mock.patch.object(mercadopago, 'obtener_pago', return_value=self._pago(pedido)):
            resp = self.client.get(reverse('ventas:mp_retorno'), {'payment_id': '111', 'status': 'approved'})
        self.assertRedirects(resp, f"{reverse('ventas:pedido_detalle', args=[pedido.pk])}?nuevo=1")
        pedido.refresh_from_db()
        self.assertTrue(pedido.pago_realizado)

    def test_retorno_no_confia_en_parametros_del_navegador(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        # el navegador dice "approved", pero no hay payment_id verificable: no se marca pagado
        self.client.get(reverse('ventas:mp_retorno'), {'status': 'approved', 'external_reference': str(pedido.pk)})
        pedido.refresh_from_db()
        self.assertFalse(pedido.pago_realizado)

    def test_retorno_de_pago_ajeno_no_se_acepta(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        Usuario.objects.create_user('otro', 'o@example.com', 'pw12345678')
        self.client.login(username='otro', password='pw12345678')
        with mock.patch.object(mercadopago, 'obtener_pago', return_value=self._pago(pedido)):
            self.client.get(reverse('ventas:mp_retorno'), {'payment_id': '111'})
        pedido.refresh_from_db()
        self.assertFalse(pedido.pago_realizado)

    def test_retorno_rechazado_conserva_pedido_para_reintentar(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        resp = self.client.get(reverse('ventas:mp_retorno'), {'status': 'failure', 'external_reference': str(pedido.pk)},
                               follow=True)
        self.assertContains(resp, 'Pagar con Mercado Pago')
        pedido.refresh_from_db()
        self.assertEqual(pedido.estado, 'PENDIENTE')

    def test_reintentar_pago(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        with mock.patch.object(mercadopago, '_llamar', return_value={'id': 'P2', 'init_point': 'https://mp.test/i2'}):
            resp = self.client.post(reverse('ventas:pedido_pagar', args=[pedido.pk]))
        self.assertEqual(resp['Location'], 'https://mp.test/i2')
        pedido.refresh_from_db()
        self.assertEqual(pedido.mp_preference_id, 'P2')

    # ---- vencimiento
    def test_pedidos_vencidos_se_cancelan_y_devuelven_stock(self):
        self._pedido_mp(4)
        pedido = Pedido.objects.get()
        Pedido.objects.filter(pk=pedido.pk).update(fecha_creacion=timezone.now() - timedelta(minutes=61))
        call_command('cancelar_pedidos_vencidos')
        pedido.refresh_from_db()
        self.prod.refresh_from_db()
        self.assertEqual((pedido.estado, self.prod.stock), ('CANCELADO', 10))

    def test_pedido_pagado_no_se_cancela_por_vencimiento(self):
        self._pedido_mp()
        pedido = Pedido.objects.get()
        Pedido.objects.filter(pk=pedido.pk).update(fecha_creacion=timezone.now() - timedelta(hours=3),
                                                   pago_realizado=True)
        self.assertEqual(mercadopago.cancelar_pedidos_vencidos(), 0)
