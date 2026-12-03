from django.db import migrations, models


def rellenar_nombres(apps, schema_editor):
    DetallePedido = apps.get_model('ventas', 'DetallePedido')
    for d in DetallePedido.objects.filter(nombre_producto='').select_related('producto'):
        if d.producto:
            d.nombre_producto = d.producto.nombre
            d.save(update_fields=['nombre_producto'])


class Migration(migrations.Migration):

    dependencies = [
        ('catalogo', '0003_producto_imagen_url_slug_blank'),
        ('ventas', '0002_mercadopago'),
    ]

    operations = [
        migrations.AddField(
            model_name='detallepedido',
            name='nombre_producto',
            field=models.CharField(
                blank=True,
                help_text='Snapshot del nombre del producto al momento de la compra',
                max_length=200,
            ),
        ),
        migrations.RunPython(rellenar_nombres, migrations.RunPython.noop),
    ]