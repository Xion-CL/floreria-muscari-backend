import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.urls import reverse
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import DetailView, ListView

from apps.core.mixins import PanelAccessMixin, usuario_puede_gestionar

from . import mercadopago
from .forms import CheckoutForm
from .models import Pedido
from .services import StockInsuficiente, cambiar_estado, crear_pedido

logger = logging.getLogger(__name__)


def _site_url(request):
    return settings.SITE_URL or request.build_absolute_uri('/').rstrip('/')


def _iniciar_pago_mp(request, pedido):
    """Crea la preferencia y redirige a Mercado Pago. Si falla, devuelve None (el llamador decide)."""
    try:
        _, url = mercadopago.crear_preferencia(pedido, site_url=_site_url(request))
    except mercadopago.MercadoPagoError:
        return None
    return redirect(url)


class CheckoutView(LoginRequiredMixin, View):
    """Finalizar compra: exige sesión iniciada. El carrito vive en el navegador (localStorage)."""
    template_name = 'ventas/checkout.html'

    def get(self, request):
        u = request.user
        form = CheckoutForm(initial={
            'nombre_cliente': u.nombre_completo or u.username, 'email': u.email, 'telefono': u.telefono,
            'direccion_entrega': u.direccion, 'comuna': u.comuna, 'ciudad': u.ciudad,
        })
        return render(request, self.template_name, {'form': form})

    def post(self, request):
        form = CheckoutForm(request.POST)
        if form.is_valid():
            try:
                pedido = crear_pedido(usuario=request.user, form=form)
            except StockInsuficiente as exc:
                messages.error(request, str(exc))
                return render(request, self.template_name, {'form': form})
            if pedido.metodo_pago == 'MERCADOPAGO':
                respuesta = _iniciar_pago_mp(request, pedido)
                if respuesta is None:
                    # No se pudo abrir el pago: se libera la reserva y se avisa al cliente.
                    cambiar_estado(pedido, 'CANCELADO', request.user)
                    messages.error(request, 'No pudimos iniciar el pago con Mercado Pago. '
                                            'Intenta nuevamente o elige otro método de pago.')
                    return render(request, self.template_name, {'form': form})
                return respuesta
            messages.success(request, f'¡Pedido #{pedido.pk} creado con éxito!')
            return redirect(f"{reverse('ventas:pedido_detalle', args=[pedido.pk])}?nuevo=1")
        return render(request, self.template_name, {'form': form})


class PagarPedidoView(LoginRequiredMixin, View):
    """Reintenta el pago con Mercado Pago de un pedido propio pendiente de pago."""

    def post(self, request, pk):
        pedido = get_object_or_404(Pedido, pk=pk, usuario=request.user)
        if pedido.metodo_pago != 'MERCADOPAGO' or pedido.pago_realizado or pedido.estado != 'PENDIENTE':
            messages.error(request, 'Este pedido no admite pago con Mercado Pago.')
            return redirect('ventas:pedido_detalle', pk=pedido.pk)
        respuesta = _iniciar_pago_mp(request, pedido)
        if respuesta is None:
            messages.error(request, 'No pudimos iniciar el pago con Mercado Pago. Intenta nuevamente en unos minutos.')
            return redirect('ventas:pedido_detalle', pk=pedido.pk)
        return respuesta


class MercadoPagoRetornoView(LoginRequiredMixin, View):
    """A donde vuelve el cliente desde Mercado Pago. Los parámetros de la URL son solo informativos:
    el estado real se confirma consultando el pago a la API de Mercado Pago."""

    def get(self, request):
        g = request.GET
        pedido = None
        ref = g.get('external_reference', '')
        pago_id = g.get('payment_id') or g.get('collection_id')
        if pago_id and pago_id.isdigit():
            try:
                pedido = mercadopago.procesar_pago(pago_id, usuario=request.user)
            except mercadopago.MercadoPagoError:
                logger.warning('No se pudo verificar el pago %s al volver de Mercado Pago.', pago_id)
        if pedido is None and ref.isdigit():
            pedido = Pedido.objects.filter(pk=int(ref), usuario=request.user).first()
        if pedido is None:
            messages.warning(request, 'No pudimos identificar tu pedido. Revisa "Mis pedidos".')
            return redirect('ventas:mis_pedidos')
        if pedido.pago_realizado:
            messages.success(request, f'¡Pago recibido! Tu pedido #{pedido.pk} está confirmado.')
            return redirect(f"{reverse('ventas:pedido_detalle', args=[pedido.pk])}?nuevo=1")
        if g.get('status') in ('failure', 'rejected') or g.get('collection_status') == 'rejected':
            messages.error(request, 'El pago fue rechazado o cancelado. Tu carrito sigue intacto; '
                                    'puedes intentar pagar de nuevo desde el pedido.')
        else:
            messages.info(request, 'Tu pago aún no está confirmado. Te avisaremos apenas Mercado Pago lo acredite.')
        return redirect('ventas:pedido_detalle', pk=pedido.pk)


@method_decorator(csrf_exempt, name='dispatch')
class MercadoPagoWebhookView(View):
    """Notificaciones de Mercado Pago. Exige firma válida (x-signature) y confirma el pago contra la API."""

    def post(self, request):
        data_id = request.GET.get('data.id') or request.GET.get('id') or ''
        tipo = request.GET.get('type') or request.GET.get('topic') or ''
        firmado = mercadopago.firma_valida(
            x_signature=request.headers.get('x-signature', ''),
            x_request_id=request.headers.get('x-request-id', ''),
            data_id=data_id,
        )
        if not firmado:
            if settings.MP_WEBHOOK_SECRET or not settings.DEBUG:
                logger.warning('Webhook de Mercado Pago rechazado: firma inválida o clave no configurada.')
                return HttpResponse(status=401)
            logger.warning('DEBUG: webhook aceptado sin firma (MP_WEBHOOK_SECRET vacío).')
        if tipo != 'payment' or not data_id.isdigit():
            return HttpResponse(status=200)  # otros eventos: se confirman sin procesar
        try:
            mercadopago.procesar_pago(data_id)
        except mercadopago.MercadoPagoError:
            return HttpResponse(status=503)  # Mercado Pago reintentará la notificación
        return HttpResponse(status=200)


class MisPedidosView(LoginRequiredMixin, ListView):
    template_name = 'ventas/mis_pedidos.html'
    context_object_name = 'pedidos'
    paginate_by = 10

    def get_queryset(self):
        return Pedido.objects.filter(usuario=self.request.user).annotate(n_items=Count('detalles'))


class PedidoDetalleView(LoginRequiredMixin, DetailView):
    template_name = 'ventas/pedido_detalle.html'
    context_object_name = 'pedido'

    def get_queryset(self):
        return Pedido.objects.prefetch_related('detalles__producto')

    def get_object(self, queryset=None):
        pedido = super().get_object(queryset)
        if pedido.usuario_id != self.request.user.pk and not usuario_puede_gestionar(self.request.user):
            raise PermissionDenied
        return pedido

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['es_nuevo'] = self.request.GET.get('nuevo') == '1'
        ctx['estados'] = Pedido.ESTADO_CHOICES
        ctx['puede_gestionar'] = usuario_puede_gestionar(self.request.user)
        p = ctx['pedido']
        ctx['puede_pagar_mp'] = (p.usuario_id == self.request.user.pk and p.metodo_pago == 'MERCADOPAGO'
                                 and not p.pago_realizado and p.estado == 'PENDIENTE')
        return ctx


class PedidoPanelListView(PanelAccessMixin, ListView):
    template_name = 'ventas/panel_pedidos.html'
    context_object_name = 'pedidos'
    paginate_by = 12

    def get_queryset(self):
        g = self.request.GET
        qs = Pedido.objects.select_related('usuario').annotate(n_items=Count('detalles'))
        if g.get('estado'):
            qs = qs.filter(estado=g['estado'])
        if g.get('q'):
            q = g['q']
            qs = qs.filter(Q(nombre_cliente__icontains=q) | Q(email__icontains=q) | Q(telefono__icontains=q))
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        params = self.request.GET.copy()
        params.pop('page', None)
        ctx.update({'estados': Pedido.ESTADO_CHOICES, 'estado_sel': self.request.GET.get('estado', ''),
                    'q': self.request.GET.get('q', ''), 'querystring': params.urlencode()})
        return ctx


class PedidoEstadoView(PanelAccessMixin, View):
    def post(self, request, pk):
        pedido = get_object_or_404(Pedido, pk=pk)
        nuevo = request.POST.get('estado')
        if nuevo not in dict(Pedido.ESTADO_CHOICES):
            messages.error(request, 'Estado inválido.')
        else:
            cambiar_estado(pedido, nuevo, request.user)
            messages.success(request, f'Pedido #{pedido.pk} actualizado a "{dict(Pedido.ESTADO_CHOICES)[nuevo]}".')
        destino = request.POST.get('next', '')
        if destino and url_has_allowed_host_and_scheme(destino, allowed_hosts={request.get_host()}):
            return redirect(destino)
        return redirect('ventas:panel_pedidos')
