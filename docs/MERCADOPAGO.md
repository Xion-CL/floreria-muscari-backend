# Mercado Pago (Checkout Pro) – configuración

## 1. Credenciales (modo prueba)
1. Entra a https://www.mercadopago.cl/developers/panel → **Tus integraciones** → crea una aplicación (Checkout Pro).
2. **Credenciales de prueba** → copia el **Access Token** (`TEST-...`).
3. **Webhooks** → modo prueba → URL: `https://TU-SITIO.onrender.com/compras/mp/webhook/` → evento **Pagos** →
   guarda y copia la **Clave secreta**.

## 2. Variables de entorno (Render → Environment)
| Variable | Valor |
|---|---|
| `MP_ACCESS_TOKEN` | Access Token de prueba (`TEST-...`) |
| `MP_WEBHOOK_SECRET` | Clave secreta del webhook |
| `MP_SANDBOX` | `true` (prueba) / `false` (producción) |
| `MP_MONTO_PRUEBA` | `100` en el prototipo: Mercado Pago cobra solo $100 por pedido (el pedido guarda su total real). `0` = cobrar el total |
| `MP_RESERVA_MINUTOS` | `60` (tiempo que se reserva el stock de un pedido sin pagar) |
| `PANEL_SOLO_STAFF` | `true` |

`SITE_URL` no hace falta en Render (se toma de `RENDER_EXTERNAL_URL`). Si no defines `MP_ACCESS_TOKEN`, la opción
"Mercado Pago" no aparece en el checkout.

## 3. Flujo
1. El cliente confirma el pedido con **Mercado Pago**: se crea el pedido `PENDIENTE` (transacción atómica, el stock
   queda reservado y los precios se recalculan en el servidor) y se crea la preferencia de pago.
2. Se redirige al cliente a Mercado Pago.
3. Al pagar, Mercado Pago llama al **webhook**. Se valida la firma `x-signature` (HMAC-SHA256), se consulta el pago a
   la API de Mercado Pago, se verifica monto y moneda y, si está `approved`, el pedido pasa a `CONFIRMADO` y
   `pago_realizado = True`. Es idempotente (notificaciones repetidas no duplican nada).
4. El cliente vuelve a `/compras/mp/retorno/`, que también confirma el pago contra la API (útil en local, donde el
   webhook no puede llegar). Si el pago falla, el pedido sigue pendiente y puede reintentar desde el detalle.
5. Pedidos sin pagar pasado `MP_RESERVA_MINUTOS` se cancelan y devuelven su stock:
   `python manage.py cancelar_pedidos_vencidos` (prográmalo como Cron Job en Render, p. ej. cada 15 minutos).

## 4. Probar en sandbox
Usa las tarjetas de prueba de Mercado Pago (https://www.mercadopago.cl/developers/es/docs/checkout-pro/additional-content/your-integrations/test/cards)
e inicia sesión en el checkout con un **usuario comprador de prueba** (no con tu cuenta real).

## 5. Notas
- Un pago aprobado sobre un pedido ya cancelado por vencimiento queda marcado como pagado y se registra en el log
  para reembolsarlo manualmente.
- Render gratis "duerme" el servicio: el primer webhook puede tardar; Mercado Pago reintenta si recibe 5xx.
