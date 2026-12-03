"""
Integración con Mercado Pago (Checkout Pro) usando su API REST.

No requiere dependencias nuevas: usa solo la librería estándar.

Flujo:
  1. `crear_preferencia(pedido, ...)`  -> devuelve la URL de pago de Mercado Pago.
  2. El cliente paga en Mercado Pago y vuelve a /compras/mp/retorno/.
  3. Mercado Pago avisa por webhook a /compras/mp/webhook/ (firma verificada con `firma_valida`).
  4. `procesar_pago(payment_id)` consulta el pago a la API de Mercado Pago (fuente de verdad: nunca se
     confía en el cuerpo de la notificación ni en los parámetros del navegador) y actualiza el pedido.
"""
import hashlib
import hmac
import json
import logging
import uuid
from datetime import timedelta, timezone as dt_timezone
from decimal import Decimal
from urllib import error as urlerror
from urllib import request as urlrequest

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Pedido
from .services import cambiar_estado

logger = logging.getLogger(__name__)

API_BASE = 'https://api.mercadopago.com'
TIMEOUT = 15


class MercadoPagoError(Exception):
    """Error al hablar con Mercado Pago (credenciales, red o respuesta inválida)."""


def configurado():
    return bool(settings.MP_ACCESS_TOKEN)


def _llamar(metodo, ruta, payload=None, idempotency_key=None):
    if not configurado():
        raise MercadoPagoError('Mercado Pago no está configurado (falta MP_ACCESS_TOKEN).')
    headers = {'Authorization': f'Bearer {settings.MP_ACCESS_TOKEN}', 'Accept': 'application/json'}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if idempotency_key:
        headers['X-Idempotency-Key'] = idempotency_key
    req = urlrequest.Request(API_BASE + ruta, data=data, headers=headers, method=metodo)
    try:
        with urlrequest.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode('utf-8') or '{}')
    except urlerror.HTTPError as exc:
        detalle = exc.read().decode('utf-8', 'replace')[:500]
        logger.error('Mercado Pago %s %s -> HTTP %s: %s', metodo, ruta, exc.code, detalle)
        raise MercadoPagoError(f'Mercado Pago respondió con error {exc.code}.') from exc
    except (urlerror.URLError, TimeoutError, ValueError) as exc:
        logger.error('Mercado Pago %s %s falló: %s', metodo, ruta, exc)
        raise MercadoPagoError('No se pudo comunicar con Mercado Pago.') from exc


def _entero(valor):
    return int(Decimal(valor))


def monto_a_cobrar(pedido):
    """Monto (CLP) que se cobra en Mercado Pago: el total del pedido, o el tope de prueba si está activo."""
    total = _entero(pedido.total)
    if settings.MP_MONTO_PRUEBA > 0:
        return min(total, settings.MP_MONTO_PRUEBA)
    return total


def crear_preferencia(pedido, *, site_url):
    """Crea la preferencia de pago y devuelve (preference_id, url_de_pago)."""
    items = [
        {
            'id': str(d.producto_id),
            'title': d.producto.nombre[:250],
            'quantity': d.cantidad,
            'unit_price': _entero(d.precio_unitario),
            'currency_id': 'CLP',
        }
        for d in pedido.detalles.select_related('producto')
    ]
    if pedido.costo_envio:
        items.append({'id': 'envio', 'title': 'Costo de envío', 'quantity': 1,
                      'unit_price': _entero(pedido.costo_envio), 'currency_id': 'CLP'})
    if sum(i['unit_price'] * i['quantity'] for i in items) != _entero(pedido.total):
        raise MercadoPagoError('Los montos del pedido no coinciden con los ítems a pagar.')
    cobro = monto_a_cobrar(pedido)
    if cobro != _entero(pedido.total):  # modo prototipo: se cobra un monto fijo mínimo
        items = [{'id': f'pedido-{pedido.pk}', 'title': f'Pedido #{pedido.pk} (cobro de prueba)',
                  'quantity': 1, 'unit_price': cobro, 'currency_id': 'CLP'}]

    retorno = f'{site_url}/compras/mp/retorno/'
    payload = {
        'items': items,
        'payer': {'email': pedido.email, 'name': pedido.nombre_cliente[:80]},
        'external_reference': str(pedido.pk),
        'back_urls': {'success': retorno, 'failure': retorno, 'pending': retorno},
        'statement_descriptor': 'MUSCARI',
        'expires': True,
        'expiration_date_to': (timezone.now() + timedelta(minutes=settings.MP_RESERVA_MINUTOS))
        .astimezone(dt_timezone.utc).isoformat(timespec='milliseconds'),
    }
    # Mercado Pago solo acepta auto_return y notification_url con URLs públicas https.
    if site_url.startswith('https://'):
        payload['auto_return'] = 'approved'
        payload['notification_url'] = f'{site_url}/compras/mp/webhook/'

    resp = _llamar('POST', '/checkout/preferences', payload, idempotency_key=str(uuid.uuid4()))
    pref_id = resp.get('id')
    url = resp.get('sandbox_init_point') if settings.MP_SANDBOX else resp.get('init_point')
    url = url or resp.get('init_point')
    if not pref_id or not url:
        raise MercadoPagoError('Mercado Pago no devolvió la URL de pago.')
    Pedido.objects.filter(pk=pedido.pk).update(mp_preference_id=pref_id)
    return pref_id, url


def obtener_pago(payment_id):
    return _llamar('GET', f'/v1/payments/{payment_id}')


def firma_valida(*, x_signature, x_request_id, data_id):
    """Valida el encabezado `x-signature` de Mercado Pago (HMAC-SHA256 del manifiesto)."""
    secreto = settings.MP_WEBHOOK_SECRET
    if not secreto or not x_signature:
        return False
    partes = dict(p.strip().split('=', 1) for p in x_signature.split(',') if '=' in p)
    ts, v1 = partes.get('ts'), partes.get('v1')
    if not ts or not v1:
        return False
    manifiesto = ''
    if data_id:
        manifiesto += f'id:{data_id.lower()};'
    if x_request_id:
        manifiesto += f'request-id:{x_request_id};'
    manifiesto += f'ts:{ts};'
    esperado = hmac.new(secreto.encode(), manifiesto.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, v1)


def procesar_pago(payment_id, *, usuario=None):
    """
    Consulta el pago a Mercado Pago y actualiza el pedido asociado de forma atómica e idempotente.
    Devuelve el pedido actualizado o None si el pago no corresponde a un pedido válido.
    Si se entrega `usuario`, solo se acepta un pedido de ese usuario.
    """
    pago = obtener_pago(payment_id)
    ref = str(pago.get('external_reference') or '')
    if not ref.isdigit():
        logger.warning('Pago %s sin external_reference válido.', payment_id)
        return None

    with transaction.atomic():
        try:
            pedido = Pedido.objects.select_for_update().get(pk=int(ref))
        except Pedido.DoesNotExist:
            logger.warning('Pago %s apunta a un pedido inexistente (%s).', payment_id, ref)
            return None
        if usuario is not None and pedido.usuario_id != usuario.pk:
            logger.warning('Pago %s no pertenece al usuario %s.', payment_id, usuario.pk)
            return None
        if pedido.metodo_pago != 'MERCADOPAGO':
            logger.warning('Pago %s apunta a un pedido que no es de Mercado Pago.', payment_id)
            return None

        estado_mp = pago.get('status') or ''
        if estado_mp == 'approved':
            monto_ok = Decimal(str(pago.get('transaction_amount', '-1'))) == monto_a_cobrar(pedido)
            moneda_ok = (pago.get('currency_id') or 'CLP') == 'CLP'
            if not (monto_ok and moneda_ok):
                logger.error('Pago %s con monto/moneda distinto al pedido #%s; se ignora.', payment_id, pedido.pk)
                return None
            if pedido.pago_realizado and pedido.mp_payment_id == str(payment_id):
                return pedido  # notificación repetida: idempotente
            pedido.pago_realizado = True
            pedido.mp_payment_id = str(payment_id)
            pedido.mp_status = estado_mp
            if pedido.estado == 'PENDIENTE':
                pedido.estado = 'CONFIRMADO'
            elif pedido.estado == 'CANCELADO':
                logger.error('Pago %s aprobado sobre el pedido #%s ya cancelado: requiere reembolso manual.',
                             payment_id, pedido.pk)
            pedido.save()
        else:
            # rechazado / pendiente / en proceso / reembolsado: se registra, la reserva sigue hasta vencer.
            if not pedido.pago_realizado:
                pedido.mp_status = estado_mp
                pedido.save(update_fields=['mp_status', 'fecha_modificacion'])
            elif estado_mp in ('refunded', 'charged_back') and pedido.mp_payment_id == str(payment_id):
                pedido.mp_status = estado_mp
                pedido.save(update_fields=['mp_status', 'fecha_modificacion'])
    return pedido


def cancelar_pedidos_vencidos():
    """Cancela (y devuelve el stock de) pedidos de Mercado Pago sin pagar pasado el tiempo de reserva."""
    limite = timezone.now() - timedelta(minutes=settings.MP_RESERVA_MINUTOS)
    vencidos = Pedido.objects.filter(metodo_pago='MERCADOPAGO', estado='PENDIENTE', pago_realizado=False,
                                     fecha_creacion__lt=limite)
    total = 0
    for candidato in vencidos:
        with transaction.atomic():
            pedido = Pedido.objects.select_for_update().get(pk=candidato.pk)
            if pedido.pago_realizado or pedido.estado != 'PENDIENTE':
                continue  # se pagó justo ahora: no cancelar
            cambiar_estado(pedido, 'CANCELADO', None)
            total += 1
    return total
