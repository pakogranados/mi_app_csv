"""Captura pura, sin persistencia ni integración con rutas.

El resultado conserva una copia independiente de TODA la evidencia, incluso
cuando es inválida. El llamador es responsable de custodiarla en memoria.
datos_pago usa las claves explícitas del adaptador: forma_pago, metodo_pago,
moneda y pagos (importes netos aplicados). Cobro y cambio se conservan pero
no se reinterpretan en capturar_evidencia_fiscal. El auxiliar operativo
solo deriva el neto cuando existe un recibido explicito verificable.

La huella corresponde al sobre original, no al snapshot normalizado del
adaptador. JSON canónico v1: claves ordenadas, UTF-8, sin espacios; cada valor
lleva tipo para distinguir Decimal, float, texto y datetime sin perderlos.
No acredita procedencia, autenticidad ni vigencia de catálogos SAT.
"""

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json

from services.fiscal_ticket_adapter import adaptar_ticket_fiscal


def _tipado(valor):
    if valor is None:
        return ['null', None]
    if type(valor) in (str, bool, int):
        return [type(valor).__name__, valor]
    if isinstance(valor, Decimal):
        return ['decimal', str(valor)]
    if type(valor) is float:
        return ['float', valor.hex()]
    if isinstance(valor, datetime):
        return ['datetime', valor.isoformat(), valor.fold]
    if isinstance(valor, Mapping):
        if any(type(k) is not str for k in valor):
            raise TypeError('Las claves deben ser texto')
        return ['map', {k: _tipado(v) for k, v in valor.items()}]
    if isinstance(valor, (list, tuple)):
        return ['list' if isinstance(valor, list) else 'tuple',
                [_tipado(v) for v in valor]]
    raise TypeError('Tipo de evidencia no admitido')


def _equivalentes(a, b):
    """Compara sin redondear, multiplicar ni corregir el dato original."""
    try:
        if isinstance(a, bool) or isinstance(b, bool):
            return type(a) is type(b) and a == b
        if not isinstance(a, (str, int, float, Decimal)) or not isinstance(b, (str, int, float, Decimal)):
            return a == b
        da, db = Decimal(str(a)), Decimal(str(b))
        return da.is_finite() and db.is_finite() and da == db
    except (InvalidOperation, ValueError):
        return a == b


def capturar_evidencia_fiscal(empresa_id, encabezado, carrito_original,
                             partidas, datos_pago, *, flujo):
    """Devuelve evidencia_original, evidencia_json, huella_sha256 y validacion.

    flujo debe ser '/caja_cobrar' o '/caja/pagar'. La correspondencia carrito /
    partidas es posicional, uno a uno; no agrega ni reordena productos.
    No aplica defaults operativos ni interpreta nombres como claves SAT.
    ok exige carrito consistente y validación fiscal completa.
    """
    evidencia = deepcopy(dict(empresa_id=empresa_id, flujo=flujo,
        encabezado=encabezado, carrito_original=carrito_original,
        partidas=partidas, datos_pago=datos_pago))
    errores = []

    def error(campo, codigo):
        errores.append(dict(campo=campo, codigo=codigo))

    contenido = huella = None
    try:
        contenido = json.dumps(dict(version=1, evidencia=_tipado(evidencia)),
            ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        huella = hashlib.sha256(contenido.encode('utf-8')).hexdigest()
    except (TypeError, ValueError, UnicodeError):
        error('evidencia_original', 'EVIDENCIA_NO_SERIALIZABLE')

    h = deepcopy(encabezado) if isinstance(encabezado, Mapping) else encabezado
    if not isinstance(datos_pago, Mapping):
        error('datos_pago', 'DATOS_PAGO_INVALIDOS')
    elif isinstance(h, Mapping):
        h = dict(h)
        for clave in ('forma_pago', 'metodo_pago', 'moneda', 'pagos'):
            if clave in datos_pago:
                if clave in h and h[clave] != datos_pago[clave]:
                    error('datos_pago.' + clave, 'PAGO_ENCABEZADO_INCONSISTENTE')
                elif clave not in h:
                    h[clave] = deepcopy(datos_pago[clave])

    formatos = {
        '/caja_cobrar': {'cant': 'cantidad', 'pu': 'precio_unitario', 'desc': 'descuento'},
        '/caja/pagar': {'cantidad': 'cantidad', 'precio': 'precio_unitario'},
    }
    campos = formatos.get(flujo) if isinstance(flujo, str) else None
    if campos is None:
        error('flujo', 'FLUJO_NO_ADMITIDO')
    if not isinstance(carrito_original, list) or not carrito_original:
        error('carrito_original', 'CARRITO_REQUERIDO')
    elif campos is not None:
        if not isinstance(partidas, list) or len(carrito_original) != len(partidas):
            error('partidas', 'CARRITO_PARTIDAS_LONGITUD_DISTINTA')
        for i, item in enumerate(carrito_original):
            ruta = f'carrito_original[{i}]'
            if not isinstance(item, Mapping):
                error(ruta, 'ITEM_INVALIDO')
                continue
            otro = ('cantidad', 'precio') if flujo == '/caja_cobrar' else ('cant', 'pu', 'desc')
            if any(k in item for k in otro):
                error(ruta, 'FORMATO_CARRITO_MIXTO_O_DISTINTO')
            p = partidas[i] if isinstance(partidas, list) and i < len(partidas) else {}
            p = p if isinstance(p, Mapping) else {}
            ids = ('id', 'mercancia_id') if flujo == '/caja_cobrar' else ('id',)
            presentes = [item[k] for k in ids if k in item]
            if not presentes:
                error(ruta + '.id', 'DATO_FALTANTE')
            for valor in presentes:
                if type(valor) is not int or valor <= 0 or valor != p.get('mercancia_id'):
                    error(ruta + '.id', 'PRODUCTO_CARRITO_INCONSISTENTE')
            for origen, destino in campos.items():
                if origen not in item:
                    error(ruta + '.' + origen, 'DATO_FALTANTE')
                elif destino in p and not _equivalentes(item[origen], p[destino]):
                    error(ruta + '.' + origen, 'CARRITO_PARTIDA_INCONSISTENTE')

    partidas_validacion = deepcopy(partidas)
    if isinstance(partidas_validacion, list):
        for i, partida in enumerate(partidas_validacion):
            fiscal = partida.get('fiscal_historico') if isinstance(partida, Mapping) else None
            if isinstance(fiscal, Mapping) and fiscal.get('verificada') is False:
                error(f'partidas[{i}].fiscal_historico', 'CLASIFICACION_SAT_NO_VERIFICADA')
                # Las claves originales quedan en el sobre historico; no se
                # presentan al adaptador como clasificacion fiscal acreditada.
                partida['fiscal_historico'] = {'origen': 'ticket'}
    validacion = adaptar_ticket_fiscal(empresa_id, h, partidas_validacion)
    faltantes = {e['campo'] for e in validacion['errores']
                 if e['codigo'] == 'DATO_FALTANTE'}
    # El adaptador tambien informa errores de estructura al faltar listas.
    # Conservar DATO_FALTANTE permite clasificar ausencia como incompleta.
    errores.extend(e for e in validacion['errores']
                   if not (e['campo'] in faltantes and e['codigo'] in
                           ('PAGOS_INVALIDOS', 'IMPUESTOS_INVALIDOS')))
    return dict(ok=not errores, errores=errores, evidencia_original=evidencia,
                evidencia_json=contenido, huella_sha256=huella, validacion=validacion)


def completar_captura_operativa(encabezado, carrito, partidas, totales, *, flujo):
    """Enriquece solo con evidencia de la operacion, sin catalogos ni defaults SAT.

    El subtotal operativo es neto. El contrato fiscal exige bruto y descuento
    separados. Los impuestos y datos SAT solo se copian si existen en el item;
    una tasa operativa aislada no acredita impuesto, factor ni objeto SAT.
    """
    h, ps = deepcopy(encabezado), deepcopy(partidas)
    for item, partida in zip(carrito, ps):
        for clave in ('fiscal_historico', 'impuestos'):
            if clave in item:
                partida[clave] = deepcopy(item[clave])
        if flujo == '/caja/pagar':
            # Esta ruta comercial no aplica descuentos al detalle.
            partida['descuento'] = 0
            partida['base'] = partida['subtotal']
    if isinstance(totales, Mapping):
        descuentos = [p.get('descuento') for p in ps]
        try:
            descuento = sum((Decimal(str(v)) for v in descuentos), Decimal(0))
            bruto = sum((Decimal(str(p['subtotal'])) for p in ps), Decimal(0))
            if descuento.is_finite() and bruto.is_finite():
                h['descuento'] = descuento
                h['subtotal'] = bruto
        except (InvalidOperation, ValueError, TypeError, KeyError):
            pass  # El adaptador conserva y reporta los datos invalidos.
        if 'iva' in totales:
            h['iva'] = deepcopy(totales['iva'])
    return h, ps


def completar_fecha_y_pago(encabezado, datos_pago, *, fecha_venta, zona_configurada):
    """Fecha DB y zona administrativa verificada, nunca zona del cliente.

    Solo construye un pago individual con recibido explicito, moneda y forma.
    El cambio sigue la aritmetica comercial; el adaptador concilia el neto.
    SYSTEM y offsets fijos no acreditan una zona IANA. Fechas locales ambiguas
    o inexistentes quedan sin fecha fiscal con offset, conservando el original.
    """
    from datetime import timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    h, pago = deepcopy(encabezado), deepcopy(datos_pago)
    h.pop('fecha', None)
    h.pop('zona_horaria', None)
    h['zona_configurada_original'] = zona_configurada
    if fecha_venta is not None:
        h['fecha_venta_original'] = fecha_venta
    try:
        if not isinstance(zona_configurada, str) or zona_configurada == 'SYSTEM':
            raise ValueError
        zona = timezone.utc if zona_configurada == 'UTC' else ZoneInfo(zona_configurada)
        dt = datetime.fromisoformat(fecha_venta) if isinstance(fecha_venta, str) else fecha_venta
        if isinstance(dt, datetime):
            if dt.tzinfo is None:
                candidatos = [dt.replace(tzinfo=zona, fold=f) for f in (0, 1)]
                if candidatos[0].utcoffset() != candidatos[1].utcoffset():
                    raise ValueError
                dt = candidatos[0]
                original = datetime.fromisoformat(fecha_venta) if isinstance(fecha_venta, str) else fecha_venta
                if dt.astimezone(timezone.utc).astimezone(zona).replace(tzinfo=None) != original:
                    raise ValueError
            h['fecha'] = dt.astimezone(zona).isoformat()
            h['zona_horaria'] = zona_configurada
    except (ValueError, TypeError, ZoneInfoNotFoundError, OverflowError):
        pass  # Ausencia fiscal conservada y reportada por el adaptador.

    try:
        recibido = pago.get('monto_cobrado')
        if isinstance(recibido, bool) or not isinstance(recibido, (str, int, Decimal)):
            raise ValueError
        recibido = Decimal(str(recibido).replace(',', '').strip())
        total = Decimal(str(h['total']))
        if (not recibido.is_finite() or recibido < 0 or not total.is_finite()
                or recibido != recibido.quantize(Decimal('.01'))):
            raise ValueError
        cambio = max(recibido - total, Decimal(0))
        pago['importe_recibido'] = recibido
        pago['cambio'] = cambio
        pago['pago_neto_aplicado'] = recibido - cambio
        if pago.get('forma_pago') and pago.get('moneda'):
            pago['pagos'] = [dict(forma_pago=pago['forma_pago'],
                                  moneda=pago['moneda'], importe=recibido - cambio)]
    except (InvalidOperation, ValueError, TypeError, KeyError):
        pass
    return h, pago
