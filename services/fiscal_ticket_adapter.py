"""Adaptador puro de evidencia histórica de caja; no emite comprobantes.

Contrato v1: encabezado usa id, empresa_id, estado='pagada', cancelada,
fecha ISO con offset, zona_horaria IANA, moneda, subtotal (bruto), descuento,
iva (traslados menos retenciones), total, forma_pago, metodo_pago y pagos.
Cada pago contiene forma_pago, moneda e importe neto aplicado (sin cambio).
Partidas usan id, empresa_id, venta_id, mercancia_id, cantidad,
precio_unitario, subtotal bruto, descuento, base, impuestos y fiscal_historico.
Este último contiene origen='ticket', descripcion, clave_prod_serv,
clave_unidad y objeto_impuesto. No se acepta el nombre del catálogo actual.
Impuestos: impuesto, tipo ('traslado'/'retencion'), factor ('Tasa', 'Cuota',
'Exento'), base, tasa e importe; Exento no lleva tasa ni importe.
Las claves se validan estructuralmente, no contra catálogos SAT vigentes.
Monedas admitidas por este contrato: MXN, USD y EUR, con dos decimales.
No completar datos faltantes desde catálogos actuales. El llamador debe
aportar evidencia histórica verificable; este módulo no prueba su procedencia.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def adaptar_ticket_fiscal(empresa_id, encabezado, partidas):
    """Devuelve ok, errores [{codigo, campo}], snapshot_json y huella_sha256.

    No modifica entradas. Rechaza float y redondea impuestos y productos
    a centavos con ROUND_HALF_UP; conciliación exacta, sin tolerancias.
    """
    with localcontext() as ctx:
        ctx.prec = 80
        return _adaptar(empresa_id, encabezado, partidas)


def _adaptar(empresa_id, encabezado, partidas):
    errores = []

    def error(campo, codigo):
        errores.append({'codigo': codigo, 'campo': campo})

    def requerido(obj, clave, ruta):
        valor = obj.get(clave)
        if valor is None or valor == '':
            error(ruta + '.' + clave, 'DATO_FALTANTE')
        return valor

    def identidad(obj, clave, ruta):
        v = requerido(obj, clave, ruta)
        if v is not None and (type(v) is not int or v <= 0):
            error(ruta + '.' + clave, 'IDENTIDAD_INVALIDA')
        return v

    def numero(obj, clave, ruta, dinero=True):
        v = requerido(obj, clave, ruta)
        if v is None or v == '':
            return None
        try:
            if isinstance(v, bool) or not isinstance(v, (str, int, Decimal)):
                raise ValueError
            d = Decimal(v)
            if not d.is_finite() or d < 0 or d > Decimal('1e18'):
                raise ValueError
            if d.as_tuple().exponent < -6:
                raise ValueError
            if dinero and d != d.quantize(Decimal('.01')):
                raise ValueError
            return d
        except (InvalidOperation, ValueError):
            error(ruta + '.' + clave, 'NUMERO_INVALIDO')
            return None

    def texto(obj, clave, ruta, patron):
        v = requerido(obj, clave, ruta)
        if v is not None and (not isinstance(v, str) or not re.fullmatch(patron, v)):
            error(ruta + '.' + clave, 'VALOR_INVALIDO')
            return None
        return v

    def igual(a, b, ruta):
        if a is not None and b is not None and a != b:
            error(ruta, 'IMPORTE_INCONSISTENTE')

    def centavos(v):
        return v.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)

    def serial(v):
        if v is None:
            return None
        return format(v.normalize(), 'f') if v else '0'

    if type(empresa_id) is not int or empresa_id <= 0:
        error('empresa_id', 'EMPRESA_AUTENTICADA_INVALIDA')
    if not isinstance(encabezado, Mapping):
        error('encabezado', 'ENCABEZADO_INVALIDO')
        encabezado = {}
    h = encabezado
    ticket = identidad(h, 'id', 'encabezado')
    # v1 histórico permanece legible; v2 congela la sucursal acreditada.
    sucursal = identidad(h, 'sucursal_id', 'encabezado') if 'sucursal_id' in h else None
    empresa = identidad(h, 'empresa_id', 'encabezado')
    if empresa is not None and empresa != empresa_id:
        error('encabezado.empresa_id', 'EMPRESA_DISTINTA')
    cancelada = requerido(h, 'cancelada', 'encabezado')
    if type(cancelada) not in (bool, int) or cancelada not in (0, 1):
        error('encabezado.cancelada', 'CANCELACION_INVALIDA')
    elif cancelada:
        error('encabezado.cancelada', 'TICKET_CANCELADO')
    estado = requerido(h, 'estado', 'encabezado')
    if estado != 'pagada':
        error('encabezado.estado', 'ESTADO_NO_ADMITIDO')
    moneda = texto(h, 'moneda', 'encabezado', r'MXN|USD|EUR')
    zona = requerido(h, 'zona_horaria', 'encabezado')
    fecha = requerido(h, 'fecha', 'encabezado')
    tz = None
    if zona is not None:
        try:
            tz = timezone.utc if zona == 'UTC' else ZoneInfo(zona)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            error('encabezado.zona_horaria', 'ZONA_HORARIA_INVALIDA_O_NO_DISPONIBLE')
    fecha_iso = None
    if fecha is not None:
        try:
            dt = datetime.fromisoformat(fecha) if isinstance(fecha, str) else fecha
            if not isinstance(dt, datetime) or dt.utcoffset() is None:
                raise ValueError
            if tz and dt.astimezone(tz).utcoffset() != dt.utcoffset():
                raise ValueError
            fecha_iso = dt.isoformat()
        except (ValueError, TypeError, OverflowError):
            error('encabezado.fecha', 'FECHA_O_OFFSET_INVALIDO')
    montos = {k: numero(h, k, 'encabezado') for k in
              ('subtotal', 'descuento', 'iva', 'total')}
    forma = texto(h, 'forma_pago', 'encabezado', r'01|02|03|04|05|06|08|12|13|14|15|17|23|24|25|26|27|28|29|30|31|99')
    metodo = texto(h, 'metodo_pago', 'encabezado', r'PUE|PPD')
    pagos = requerido(h, 'pagos', 'encabezado')
    pagos_snapshot = []
    suma_pagos = Decimal(0)
    if not isinstance(pagos, list) or not pagos:
        error('encabezado.pagos', 'PAGOS_INVALIDOS')
    else:
        for i, pago in enumerate(pagos):
            ruta = f'encabezado.pagos[{i}]'
            if not isinstance(pago, Mapping):
                error(ruta, 'PAGO_INVALIDO')
                continue
            fp = texto(pago, 'forma_pago', ruta, r'01|02|03|04|05|06|08|12|13|14|15|17|23|24|25|26|27|28|29|30|31')
            pm = requerido(pago, 'moneda', ruta)
            if pm != moneda:
                error(ruta + '.moneda', 'MONEDA_PAGO_DISTINTA')
            importe = numero(pago, 'importe', ruta)
            if importe is not None:
                suma_pagos += importe
                if importe == 0:
                    error(ruta + '.importe', 'PAGO_NO_POSITIVO')
            pagos_snapshot.append({'forma_pago': fp, 'moneda': pm, 'importe': serial(importe)})
        igual(suma_pagos, montos['total'], 'encabezado.pagos')
        if len(pagos) == 1 and pagos_snapshot and pagos_snapshot[0]['forma_pago'] != forma:
            error('encabezado.forma_pago', 'FORMA_PAGO_INCONSISTENTE')
        if len(pagos) > 1 and forma not in [p['forma_pago'] for p in pagos_snapshot]:
            error('encabezado.forma_pago', 'FORMA_PAGO_INCONSISTENTE')
    if metodo == 'PPD' or forma == '99':
        error('encabezado.metodo_pago', 'PAGO_DIFERIDO_NO_ADMITIDO')

    if not isinstance(partidas, list) or not partidas:
        error('partidas', 'PARTIDAS_REQUERIDAS')
        partidas = []
    normalizadas, ids = [], set()
    sumas = {k: Decimal(0) for k in ('subtotal', 'descuento', 'iva')}
    for i, p in enumerate(partidas):
        ruta = f'partidas[{i}]'
        if not isinstance(p, Mapping):
            error(ruta, 'PARTIDA_INVALIDA')
            continue
        pid = identidad(p, 'id', ruta)
        if type(pid) is int:
            if pid in ids:
                error(ruta + '.id', 'PARTIDA_DUPLICADA')
            ids.add(pid)
        pe = identidad(p, 'empresa_id', ruta)
        pv = identidad(p, 'venta_id', ruta)
        if pe is not None and pe != empresa_id:
            error(ruta + '.empresa_id', 'EMPRESA_DISTINTA')
        if pv is not None and pv != ticket:
            error(ruta + '.venta_id', 'TICKET_DISTINTO')
        producto = identidad(p, 'mercancia_id', ruta)
        cantidad = numero(p, 'cantidad', ruta, False)
        precio = numero(p, 'precio_unitario', ruta, False)
        valores = {k: numero(p, k, ruta) for k in ('subtotal', 'descuento', 'base')}
        if cantidad == 0:
            error(ruta + '.cantidad', 'CANTIDAD_NO_POSITIVA')
        if cantidad is not None and precio is not None:
            igual(valores['subtotal'], centavos(cantidad * precio), ruta + '.subtotal')
        if valores['subtotal'] is not None and valores['descuento'] is not None:
            if valores['descuento'] > valores['subtotal']:
                error(ruta + '.descuento', 'DESCUENTO_EXCESIVO')
            igual(valores['base'], valores['subtotal'] - valores['descuento'], ruta + '.base')
        fiscal = requerido(p, 'fiscal_historico', ruta)
        fr = ruta + '.fiscal_historico'
        if not isinstance(fiscal, Mapping):
            error(fr, 'FISCAL_HISTORICO_REQUERIDO')
            fiscal = {}
        origen = texto(fiscal, 'origen', fr, r'ticket')
        descripcion = texto(fiscal, 'descripcion', fr, r'\S[\s\S]*')
        prod = texto(fiscal, 'clave_prod_serv', fr, r'[0-9]{8}')
        unidad = texto(fiscal, 'clave_unidad', fr, r'[A-Z0-9]{2,3}')
        objeto = texto(fiscal, 'objeto_impuesto', fr, r'01|02')
        impuestos = requerido(p, 'impuestos', ruta)
        impuestos_snapshot, vistos = [], set()
        neto = Decimal(0)
        if not isinstance(impuestos, list):
            error(ruta + '.impuestos', 'IMPUESTOS_INVALIDOS')
            impuestos = []
        if (objeto == '01' and impuestos) or (objeto == '02' and not impuestos):
            error(fr + '.objeto_impuesto', 'OBJETO_IMPUESTO_INCONSISTENTE')
        for j, imp in enumerate(impuestos):
            ir = f'{ruta}.impuestos[{j}]'
            if not isinstance(imp, Mapping):
                error(ir, 'IMPUESTO_INVALIDO')
                continue
            clave = texto(imp, 'impuesto', ir, r'001|002|003')
            tipo = texto(imp, 'tipo', ir, r'traslado|retencion')
            factor = texto(imp, 'factor', ir, r'Tasa|Cuota|Exento')
            base = numero(imp, 'base', ir)
            if factor != 'Cuota':
                igual(base, valores['base'], ir + '.base')
            else:
                igual(base, cantidad, ir + '.base')
            tasa = importe = None
            if factor == 'Exento':
                if tipo != 'traslado' or any(imp.get(k) is not None for k in ('tasa', 'importe')):
                    error(ir, 'EXENTO_INCONSISTENTE')
            else:
                tasa = numero(imp, 'tasa', ir, False)
                importe = numero(imp, 'importe', ir)
                if factor == 'Tasa' and tasa is not None and tasa > 1:
                    error(ir + '.tasa', 'TASA_INVALIDA')
                if base is not None and tasa is not None:
                    igual(importe, centavos(base * tasa), ir + '.importe')
                if importe is not None:
                    neto += importe if tipo == 'traslado' else -importe
            llave = (clave, tipo, factor)
            if llave in vistos:
                error(ir, 'IMPUESTO_DUPLICADO')
            vistos.add(llave)
            impuestos_snapshot.append(dict(impuesto=clave, tipo=tipo, factor=factor,
                                           base=serial(base), tasa=serial(tasa), importe=serial(importe)))
        for k in ('subtotal', 'descuento'):
            if valores[k] is not None:
                sumas[k] += valores[k]
        sumas['iva'] += neto
        normalizadas.append(dict(id=pid, empresa_id=pe, venta_id=pv, mercancia_id=producto,
            cantidad=serial(cantidad), precio_unitario=serial(precio),
            **{k: serial(v) for k, v in valores.items()},
            fiscal_historico=dict(origen=origen, descripcion=descripcion,
                clave_prod_serv=prod, clave_unidad=unidad, objeto_impuesto=objeto),
            impuestos=impuestos_snapshot))
    for k, v in sumas.items():
        igual(montos[k], v, 'encabezado.' + k)
    if all(v is not None for v in montos.values()):
        igual(montos['total'], montos['subtotal'] - montos['descuento'] + montos['iva'], 'encabezado.total')
    resultado = dict(ok=not errores, errores=errores, snapshot_json=None, huella_sha256=None)
    if not errores:
        snapshot = dict(version=1, origen='caja_sys', empresa_id=empresa_id,
            ticket_id=ticket, fecha=fecha_iso, zona_horaria=zona, moneda=moneda,
            forma_pago=forma, metodo_pago=metodo,
            **{k: serial(v) for k, v in montos.items()},
            partidas=sorted(normalizadas, key=lambda p: p['id']), pagos=pagos_snapshot)
        if sucursal is not None:
            snapshot.update(version=2, sucursal_id=sucursal)
        contenido = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        resultado.update(snapshot_json=contenido,
                         huella_sha256=hashlib.sha256(contenido.encode('utf-8')).hexdigest())
    return resultado
