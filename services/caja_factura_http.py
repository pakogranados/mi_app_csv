"""Entrada HTTP sin datos fiscales ni verificadores del cliente.

CAJA_FACTURACION_SERVIDOR: mapa privado por empresa, con area_facturacion,
expediente_sat, expediente_fiscal y solicitudes por venta (datos fiscales).
La configuracion debe proceder de almacenamiento administrado del servidor.
No hay valor predeterminado de permiso ni datos fiscales inventados.
"""
from copy import deepcopy
from services.cfdi_pac_service import ErrorPAC
from services.caja_fiscal_integracion import reservar_factura_venta


def solicitar_factura(empresa, usuario, venta, configuracion, conectar):
    if any(type(v) is not int or v <= 0 for v in (empresa, usuario, venta)):
        return dict(ok=False, codigo='CONTEXTO_NO_AUTORIZADO'), 403
    try:
        c = deepcopy(configuracion[empresa])
        datos = c['solicitudes'][venta]
        if not isinstance(c['area_facturacion'], str) or not c['area_facturacion'].strip():
            raise ValueError
        sat, fiscal = c['expediente_sat'], c['expediente_fiscal']
        if not isinstance(sat, dict) or not isinstance(fiscal, dict):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return dict(ok=False, codigo='CONFIGURACION_FISCAL_PENDIENTE',
                    timbrado_habilitado=False), 423
    try:
        r = reservar_factura_venta(conectar, empresa, usuario, venta, datos,
            expediente_sat=sat, area_facturacion=c['area_facturacion'],
            expediente_fiscal=fiscal)
    except ErrorPAC as error:
        codigo = str(error)
        status = 403 if codigo == 'FACTURACION_NO_AUTORIZADA' else 409
        return dict(ok=False, codigo=codigo, timbrado_habilitado=False), status
    return dict(ok=True, **r), 200


MENSAJES = {
    'SUCURSAL_NO_VERIFICABLE': 'La venta no tiene una sucursal operativa verificable. No se puede facturar.',
    'CONTEXTO_NO_AUTORIZADO': 'Inicia sesión y selecciona una empresa activa.',
    'CSRF_INVALIDO': 'La sesión del formulario cambió. Consulta el estado nuevamente.',
    'EMPRESA_CAMBIO': 'La empresa activa cambió. Consulta el estado nuevamente.',
    'CONFIGURACION_FISCAL_PENDIENTE': 'Falta configurar el expediente fiscal de esta venta en el servidor.',
    'FACTURACION_NO_AUTORIZADA': 'No tienes permiso para solicitar ni consultar facturas.',
    'VENTA_NO_COBRADA_O_CANCELADA': 'La venta no está disponible: no pertenece a la empresa activa o está cancelada.',
    'VENTA_YA_FACTURADA_O_RESERVADA': 'Esta venta ya tiene una solicitud. Consulta su estado; no se reenviará.',
    'EVIDENCIA_NO_ENCONTRADA': 'La venta no tiene evidencia fiscal congelada.',
    'VALIDACION_FISCAL_PENDIENTE': 'El expediente o los catálogos fiscales requieren revisión.',
    'ESTADO_NO_DISPONIBLE': 'No se pudo comprobar el estado. No se solicitó una factura.',
}


def consultar_factura(empresa, usuario, venta, configuracion, conectar):
    """Solo SELECT, sin commit; empresa y permiso se comprueban en cada consulta."""
    if any(type(v) is not int or v <= 0 for v in (empresa, usuario, venta)):
        return dict(ok=False, codigo='CONTEXTO_NO_AUTORIZADO'), 403
    try:
        area = configuracion[empresa]['area_facturacion']
        if not isinstance(area, str) or not area.strip():
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return dict(ok=False, codigo='CONFIGURACION_FISCAL_PENDIENTE'), 423
    cn = c = None
    try:
        cn = conectar()
        c = cn.cursor()
        c.execute('SELECT ua.puede_autorizar FROM usuario_areas ua '
                  'JOIN areas_sistema a ON a.id=ua.area_id '
                  'WHERE ua.usuario_id=%s AND a.codigo=%s '
                  'AND ua.activo=1 AND a.activo=1', (usuario, area))
        permisos = c.fetchall()
        if len(permisos) != 1 or permisos[0][0] != 1:
            return dict(ok=False, codigo='FACTURACION_NO_AUTORIZADA'), 403
        c.execute('SELECT cancelada FROM caja_ventas WHERE empresa_id=%s AND id=%s',
                  (empresa, venta))
        v = c.fetchone()
        if v is None or v[0] != 0:
            return dict(ok=False, codigo='VENTA_NO_COBRADA_O_CANCELADA'), 409
        # Vinculo historico y ocupacion bloquean, incluso sin UUID o tras un fallo.
        c.execute('SELECT d.id, d.estado_emision, d.uuid FROM fiscal_ticket t '
                  'JOIN fiscal_documento d ON d.empresa_id=t.empresa_id AND '
                  '(EXISTS (SELECT 1 FROM fiscal_documento_ticket v '
                  'WHERE v.empresa_id=t.empresa_id AND v.ticket_fiscal_id=t.id '
                  'AND v.documento_id=d.id) OR EXISTS '
                  '(SELECT 1 FROM fiscal_ticket_ocupacion o '
                  'WHERE o.empresa_id=t.empresa_id AND o.ticket_fiscal_id=t.id '
                  'AND o.documento_id=d.id)) '
                  "WHERE t.empresa_id=%s AND t.origen='caja_sys' AND t.ticket_id=%s",
                  (empresa, venta))
        filas = c.fetchall()
        if filas:
            estados = {f[1] for f in filas}
            estado = (next(iter(estados)) if len(estados) == 1 else 'requiere_revision')
            etiquetas = {'pendiente': 'Reservada sin emisión',
                         'en_proceso': 'Resultado pendiente de revisión',
                         'timbrado': 'Documento timbrado registrado previamente'}
            etiqueta = etiquetas.get(estado, 'Solicitud registrada; requiere revisión')
            return dict(ok=True, estado='solicitud_existente', puede_solicitar=False,
                        estado_documento=estado if estado in etiquetas else 'requiere_revision',
                        mensaje=etiqueta + '. No se reenviará la solicitud.'), 200
        return dict(ok=True, estado='sin_solicitud', puede_solicitar=True,
                    mensaje='Sin solicitud. Puedes reservarla para revisión; no se emitirá CFDI.'), 200
    except Exception:
        return dict(ok=False, codigo='ESTADO_NO_DISPONIBLE'), 503
    finally:
        for recurso in (c, cn):
            if recurso is not None:
                try:
                    recurso.close()
                except Exception:
                    pass


def responder_factura(venta, conectar):
    from flask import current_app, g, jsonify, request, session
    from secrets import compare_digest, token_urlsafe
    empresa, usuario = getattr(g, 'empresa_id', None), session.get('usuario_id')
    config = current_app.config.get('CAJA_FACTURACION_SERVIDOR')
    token = session.get('caja_factura_csrf')
    if any(type(v) is not int or v <= 0 for v in (empresa, usuario, venta)):
        r, status = dict(ok=False, codigo='CONTEXTO_NO_AUTORIZADO'), 403
    elif request.method == 'POST' and (not isinstance(token, str) or
            not compare_digest(token.encode('utf-8'),
                               request.headers.get('X-CSRF-Token', '').encode('utf-8'))):
        r, status = dict(ok=False, codigo='CSRF_INVALIDO'), 403
    elif request.method == 'POST' and request.headers.get('X-Caja-Empresa') != str(empresa):
        r, status = dict(ok=False, codigo='EMPRESA_CAMBIO'), 409
    else:
        r, status = consultar_factura(empresa, usuario, venta, config, conectar)
        if request.method == 'POST' and r.get('ok'):
            if not r['puede_solicitar']:
                r, status = dict(ok=False, codigo='VENTA_YA_FACTURADA_O_RESERVADA'), 409
            else:
                r, status = solicitar_factura(empresa, usuario, venta, config, conectar)
                if r.get('ok'):
                    r.update(puede_solicitar=False,
                             mensaje='Solicitud reservada sin emisión. No se enviará al PAC.')
        if request.method == 'GET' and r.get('ok'):
            if not isinstance(token, str):
                token = token_urlsafe(32)
                session['caja_factura_csrf'] = token
            r['csrf_token'] = token
            r['empresa_id'] = empresa
    r['timbrado_habilitado'] = False
    if not r.get('ok'):
        r.update(puede_solicitar=False, mensaje=MENSAJES.get(r.get('codigo'),
                 'La solicitud fue rechazada. Revisa el expediente fiscal con el responsable.'))
    return jsonify(r), status, {'Cache-Control': 'no-store'}
