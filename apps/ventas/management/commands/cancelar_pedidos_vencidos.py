from django.core.management.base import BaseCommand

from apps.ventas import mercadopago


class Command(BaseCommand):
    help = ('Cancela los pedidos de Mercado Pago sin pagar que superaron MP_RESERVA_MINUTOS '
            'y devuelve su stock al inventario. Se puede programar como Cron Job en Render.')

    def handle(self, *args, **options):
        n = mercadopago.cancelar_pedidos_vencidos()
        self.stdout.write(self.style.SUCCESS(f'Pedidos vencidos cancelados: {n}'))
