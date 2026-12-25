"""Captura fiscal y preparacion de factura; sin acceso al transporte PAC.

La captura reutiliza fiscal_ticket_adapter a traves de caja_fiscal_capture.
La captura usa la transaccion del cobro y su savepoint. La solicitud de factura
3O.2 posee una transaccion independiente posterior al cobro; no lo modifica.
Un resultado 'preparada_en_transaccion' NO acredita commit ni persistencia final.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Protocol

from services.caja_fiscal_capture import capturar_evidencia_fiscal


def reservar_factura_venta(conectar, empresa_id, usuario_id, venta_id,
                          datos_fiscales, *, expediente_sat, area_facturacion, expediente_fiscal=None):
    """3O.2. Entrada interna; fabrica, expediente y area son del servidor.

    Sin transporte PAC. Entrada usada por la ruta de preparacion. Datos fiscales se
    validan con implementaciones internas, nunca con callbacks del cliente.
    Cada llamada posee conexion nueva, autocommit=False y su transaccion.
    """
    from decimal import Decimal
    from services.cfdi_pac_repository import RepositorioPAC
    from services.cfdi_pac_service import ErrorPAC
    from services.caja_fiscal_repository import CAMPOS, FacturaVentaRepository
    from services.sat_catalog_verifier import LocalSatCatalogVerifier
    from services.caja_fiscal_validator import FiscalValidator
    if any(type(v) is not int or v <= 0 for v in (empresa_id, usuario_id, venta_id)):
        raise ErrorPAC('IDENTIDAD_INVALIDA')
    with RepositorioPAC(conectar, vincular_caja=True)._tx() as c:
        # Misma fuente y semantica de usuario_tiene_permiso(..., 'autorizar').
        # La pertenencia a empresa procede del contexto autenticado, no del POST.
        c.execute('SELECT ua.puede_autorizar FROM usuario_areas ua '
                  'JOIN areas_sistema a ON a.id=ua.area_id '
                  'WHERE ua.usuario_id=%s AND a.codigo=%s '
                  'AND ua.activo=1 AND a.activo=1 FOR UPDATE',
                  (usuario_id, area_facturacion))
        permisos = c.fetchall()
        if len(permisos) != 1 or permisos[0][0] != 1:
            raise ErrorPAC('FACTURACION_NO_AUTORIZADA')
        # Caja guarda solo ventas cobradas; no existe columna estado operativa.
        c.execute('SELECT id, total, cancelada, fecha FROM caja_ventas '
                  'WHERE empresa_id=%s AND id=%s FOR UPDATE', (empresa_id, venta_id))
        venta = c.fetchone()
        if venta is None or venta[2] != 0:
            raise ErrorPAC('VENTA_NO_COBRADA_O_CANCELADA')
        c.execute('SELECT ' + ', '.join(CAMPOS) + ' FROM fiscal_caja_evidencia '
                  "WHERE empresa_id=%s AND origen='caja_sys' AND venta_id=%s FOR UPDATE",
                  (empresa_id, venta_id))
        fila = c.fetchone()
        if fila is None:
            raise ErrorPAC('EVIDENCIA_NO_ENCONTRADA')
        evidencia = PlanEvidencia(*fila)
        # Primera validacion estructural para comparar el cobro vigente.
        from services.fiscal_ticket_service import preparar_ticket_desde_evidencia
        ticket = preparar_ticket_desde_evidencia(evidencia, empresa_id)
        if not ticket['ok']:
            raise ErrorPAC('EVIDENCIA_INVALIDA')
        h = ticket['plan']['encabezado']
        if type(h.get('sucursal_id')) is not int or h['sucursal_id'] <= 0:
            raise ErrorPAC('SUCURSAL_NO_VERIFICABLE')
        if (h['ticket_id'] != venta_id or h['total'] != Decimal(str(venta[1]))
                or h['fecha_operacion'] != venta[3]):
            raise ErrorPAC('VENTA_EVIDENCIA_CONFLICTO')
        preparado = preparar_factura_venta(empresa_id, usuario_id, venta_id,
            dict(id=venta_id, empresa_id=empresa_id, estado='pagada', cancelada=False),
            evidencia, datos_fiscales, autorizar=lambda *args: True,
            verificar_clasificacion_sat=LocalSatCatalogVerifier(c, expediente_sat),
            verificar_datos_fiscales=FiscalValidator(expediente_fiscal))
        if not preparado['ok']:
            raise ErrorPAC('VALIDACION_FISCAL_PENDIENTE')
        resultado = FacturaVentaRepository(c).reservar_documento(
            preparado['plan'], datos_fiscales['emisor'])
    return resultado


def preparar_factura_venta(empresa_id, usuario_id, venta_id, venta, evidencia,
                          datos_fiscales, *, autorizar=None,
                          verificar_clasificacion_sat=None,
                          verificar_datos_fiscales=None):
    """3O.1: solicitud offline desde registros confiables, nunca desde POST.

    No crea ventas, documentos ni movimientos. El resultado es un plan sin
    persistir. Empresa/usuario vienen de la sesion; venta/evidencia del servidor.
    La ruta operativa sigue cerrada. No acepta banderas de autorizacion/SAT.
    """
    from copy import deepcopy
    from services.fiscal_ticket_service import preparar_ticket_desde_evidencia
    from services.cfdi_xml_service import generar_xml_cfdi
    from services.cfdi_facturama_json import json_desde_xml

    def rechazo(codigo):
        return dict(ok=False, estado='bloqueada', errores=[codigo], plan=None)

    if any(type(v) is not int or v <= 0 for v in (empresa_id, usuario_id, venta_id)):
        return rechazo('IDENTIDAD_INVALIDA')
    if not callable(autorizar) or autorizar(empresa_id, usuario_id, venta_id) is not True:
        return rechazo('FACTURACION_NO_AUTORIZADA')
    if (not isinstance(venta, Mapping) or venta.get('empresa_id') != empresa_id
            or type(venta.get('id')) is not int or venta['id'] != venta_id):
        return rechazo('VENTA_DISTINTA')
    if venta.get('estado') != 'pagada' or venta.get('cancelada') is not False:
        return rechazo('VENTA_NO_COBRADA_O_CANCELADA')
    if venta.get('documento_fiscal_id') is not None or venta.get('uuid') is not None:
        return rechazo('VENTA_YA_FACTURADA_O_RESERVADA')
    preparado = preparar_ticket_desde_evidencia(evidencia, empresa_id)
    if not preparado['ok']:
        return dict(ok=False, estado='bloqueada', errores=preparado['errores'], plan=None)
    h = preparado['plan']['encabezado']
    if type(h.get('sucursal_id')) is not int or h['sucursal_id'] <= 0:
        return rechazo('SUCURSAL_NO_VERIFICABLE')
    if h['ticket_id'] != venta_id:
        return rechazo('VENTA_DISTINTA')
    snapshot = json.loads(h['snapshot'])
    if (not callable(verificar_clasificacion_sat)
            or verificar_clasificacion_sat(deepcopy(snapshot)) is not True):
        return rechazo('CLASIFICACION_SAT_NO_VERIFICADA')
    borrador = generar_xml_cfdi(evidencia, empresa_id, datos_fiscales,
        verificar_datos_fiscales=verificar_datos_fiscales)
    if not borrador['ok']:
        return dict(ok=False, estado='bloqueada', errores=borrador['errores'], plan=None)
    # Una identidad estable por venta: no depende de una clave enviada por cliente.
    clave = f'caja_sys:{empresa_id}:{venta_id}'
    cuerpo = json_desde_xml(borrador['xml'], folio=clave)
    return dict(ok=True, estado='preparada_sin_emision', errores=[], plan=dict(
        empresa_id=empresa_id, venta_id=venta_id, origen='caja_sys',
        usuario_id=usuario_id, clave=clave, ticket=preparado['plan'],
        receptor=deepcopy(datos_fiscales['receptor']), solicitud=cuerpo,
        xml_original=borrador['xml'], documento_id=None, uuid=None,
        xml_timbrado=None, timbrado_habilitado=False))


def simular_reserva_venta(*, lector, diario, doble, venta_id, **contexto):
    """Puente interno de reserva confirmada al orquestador existente, solo ensayo.

    Lector autenticado carga documento, ticket, vínculo y ocupación persistidos.
    No reserva otra venta ni modifica el documento SQL con un UUID simulado.
    No se registra como transporte en la ruta HTTP de reserva.
    """
    from services.caja_cfdi_durable import LectorFiscalAutenticado
    from services.caja_cfdi_orquestador import OrquestadorFiscal, DiarioEnsayo, DoblePAC
    from services.cfdi_pac_service import ErrorPAC
    if (type(lector) is not LectorFiscalAutenticado or type(diario) is not DiarioEnsayo
            or type(doble) is not DoblePAC):
        raise ErrorPAC('SOLO_DOBLES_OFFLINE')
    reserva = lector.leer(**{k: contexto[k] for k in
        ('empresa_id', 'documento_id', 'usuario_id', 'expediente_fiscal')})
    if type(venta_id) is not int or reserva['venta_id'] != venta_id:
        raise ErrorPAC('VENTA_DISTINTA')
    ticket = reserva['ticket']
    snapshot = json.loads(ticket['snapshot'])
    sucursal = snapshot.get('sucursal_id')
    if type(sucursal) is not int or sucursal <= 0:
        raise ErrorPAC('SUCURSAL_NO_VERIFICABLE')
    if type(ticket.get('sucursal_id')) is not int or ticket['sucursal_id'] != sucursal:
        raise ErrorPAC('SUCURSAL_CONFLICTO')
    return OrquestadorFiscal(leer_reserva=lambda *a: reserva,
        autorizar=lambda *a: True).simular(diario=diario, doble=doble, **contexto)


def simular_factura_venta(plan, *, expediente, transporte):
    """Solo ensayo: reserva durable por venta y adaptador existente sin sockets.

    expediente es un directorio confiable de laboratorio. Su hijo por venta es
    exclusivo entre procesos y reinicios; incluso un fallo impide reenviar.
    Los UUID/XML devueltos son fixtures, nunca evidencia de una emision real.
    """
    from hashlib import sha256
    from pathlib import Path
    from services.cfdi_facturama_adapter import FacturamaAdapter
    from services.cfdi_facturama_ensayo import (
        Expediente, TransporteSimulado, guardar_nuevo, codificar)
    from services.cfdi_facturama_json import json_desde_xml
    from services.cfdi_pac_service import ErrorPAC
    if type(transporte) is not TransporteSimulado:
        raise ErrorPAC('RED_REAL_NO_HABILITADA_3O1')
    empresa, venta = plan['empresa_id'], plan['venta_id']
    if (any(type(v) is not int or v <= 0 for v in (empresa, venta))
            or plan['timbrado_habilitado'] is not False
            or plan['clave'] != f'caja_sys:{empresa}:{venta}'):
        raise ErrorPAC('PLAN_INVALIDO')
    xml = plan['xml_original']
    cuerpo = json_desde_xml(xml, folio=plan['clave'])
    if cuerpo != plan['solicitud']:
        raise ErrorPAC('SOLICITUD_ALTERADA')
    almacen = Expediente(Path(expediente) / f'caja_sys-{empresa}-{venta}')
    reservar = almacen.reservar

    def reserva(*args):
        r = reservar(*args)
        guardar_nuevo(almacen.ruta / 'vinculo.json', codificar(dict(
            empresa_id=empresa, venta_id=venta, documento_simulado_id=venta,
            receptor=cuerpo['Receiver'], sha256_xml=sha256(xml).hexdigest(),
            simulacion=True)))
        guardar_nuevo(almacen.ruta / 'original.xml', xml)
        return r

    almacen.reservar = reserva
    pac = FacturamaAdapter(usuario='SIMULACION', password='SIN-SECRETO',
        preparar_emision=lambda original: json_desde_xml(original, folio=plan['clave']),
        resolver_id=lambda _: None, almacen=almacen, transporte=transporte)
    respuesta = pac.timbrar(xml, clave=plan['clave'], timeout=10,
                          empresa_id=empresa, documento_id=venta)
    return dict(estado='simulada_sin_emision', simulacion=True,
                empresa_id=empresa, venta_id=venta, documento_simulado_id=venta,
                receptor=cuerpo['Receiver'], uuid_fixture=respuesta.uuid,
                xml_timbrado_fixture=respuesta.xml_timbrado)


@dataclass(frozen=True)
class PlanEvidencia:
    """Parametros inmutables de fiscal_caja_evidencia; JSON original exacto."""

    empresa_id: int
    origen: str
    venta_id: int
    evidencia_json: str
    huella_sha256: str
    version_contrato: int
    estado_validacion: str
    errores: str
    fecha_captura: datetime
    actor: str
    correlacion: str

    @property
    def clave(self):
        return self.empresa_id, self.origen, self.venta_id

    def parametros(self):
        return dict(vars(self))


class TransaccionEvidencia(Protocol):
    def registrar_si_ausente(self, plan: PlanEvidencia) -> PlanEvidencia | None:
        """Operacion atomica en transaccion ya abierta por el llamador.

        Devuelve None si incorporo el plan, o el registro existente completo
        si la clave ya existe. Nunca reemplaza ni actualiza evidencia.
        Toda consulta filtra la clave completa, incluida empresa autenticada.
        Debe resolver carreras por la restriccion unica, sin check-then-insert.
        Ante excepcion restaura su savepoint; nunca hace commit ni rollback
        global. El llamador conserva la propiedad de la transaccion.
        """
        ...


def _resultado(estado, errores=(), plan=None, captura=None):
    return dict(ok=not errores, estado=estado, errores=list(errores),
                plan=plan, captura=captura)


def _error(campo, codigo):
    return dict(campo=campo, codigo=codigo)


def preparar_integracion_fiscal(empresa_id, venta_id, encabezado,
                               carrito_original, partidas, datos_pago, *,
                               flujo, fecha_captura, actor, correlacion):
    """No persiste. ok significa plan utilizable, no validez fiscal del ticket.

    Empresa proviene exclusivamente del contexto autenticado. Actor, fecha
    UTC y correlacion deben aportarse explicitamente, sin defaults inventados.
    Incompleta = solo errores por ausencia; cualquier otro error = invalida.
    Los errores fiscales originales permanecen en captura y plan.errores.
    """
    errores = []
    for campo, valor in (('empresa_id', empresa_id), ('venta_id', venta_id)):
        if type(valor) is not int or not 0 < valor <= 2147483647:
            errores.append(_error(campo, 'IDENTIDAD_INVALIDA'))
    if isinstance(encabezado, Mapping) and (
            type(encabezado.get('id')) is not int or encabezado['id'] != venta_id):
        errores.append(_error('encabezado.id', 'VENTA_DISTINTA'))
    try:
        if not isinstance(fecha_captura, datetime) or fecha_captura.utcoffset() is None:
            raise ValueError
        fecha_utc = fecha_captura.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, TypeError, OverflowError):
        errores.append(_error('fecha_captura', 'FECHA_CAPTURA_INVALIDA'))
    try:
        if not isinstance(actor, dict) or not actor or any(type(k) is not str for k in actor):
            raise ValueError
        actor_json = json.dumps(actor, ensure_ascii=False, sort_keys=True,
                                separators=(',', ':'), allow_nan=False)
        actor_json.encode('utf-8')
    except (ValueError, TypeError, UnicodeError, RecursionError):
        errores.append(_error('actor', 'ACTOR_INVALIDO'))
    if (not isinstance(correlacion, str) or not correlacion.strip()
            or len(correlacion) > 128 or not correlacion.isascii()):
        errores.append(_error('correlacion', 'CORRELACION_INVALIDA'))
    if errores:
        return _resultado('bloqueada', errores)
    try:
        captura = capturar_evidencia_fiscal(empresa_id, encabezado,
            carrito_original, partidas, datos_pago, flujo=flujo)
    except Exception:
        # No propagar errores fiscales al resultado operativo del cobro.
        return _resultado('bloqueada', [_error('captura', 'ERROR_CAPTURA')])
    bloqueantes = {'EMPRESA_DISTINTA', 'EMPRESA_AUTENTICADA_INVALIDA',
                   'IDENTIDAD_INVALIDA', 'TICKET_DISTINTO', 'FLUJO_NO_ADMITIDO',
                   'ENCABEZADO_INVALIDO'}
    errores = [e for e in captura['errores'] if e['codigo'] in bloqueantes
               or e['campo'] in ('encabezado.id', 'encabezado.empresa_id')
               or (e['campo'].startswith('partidas[')
                   and e['campo'].endswith(('.empresa_id', '.venta_id')))]
    if captura['evidencia_json'] is None:
        errores.append(_error('evidencia_original', 'EVIDENCIA_NO_SERIALIZABLE'))
    if errores:
        return _resultado('bloqueada', errores, captura=captura)
    faltantes = {'DATO_FALTANTE', 'FISCAL_HISTORICO_REQUERIDO',
                 'CLASIFICACION_SAT_NO_VERIFICADA'}
    estado = ('valida' if captura['ok'] else 'incompleta'
              if all(e['codigo'] in faltantes for e in captura['errores']) else 'invalida')
    plan = PlanEvidencia(empresa_id, 'caja_sys', venta_id,
        captura['evidencia_json'], captura['huella_sha256'], 1, estado,
        json.dumps(captura['errores'], ensure_ascii=False, sort_keys=True,
                   separators=(',', ':')), fecha_utc, actor_json, correlacion)
    return _resultado('preparada', plan=plan, captura=captura)


def preparar_en_transaccion(plan: PlanEvidencia, transaccion: TransaccionEvidencia):
    """Puerto para futura integracion; en fase 2G se usa solo con dobles.

    No recibe ni modifica resultado del cobro. El registro existente manda;
    reintentos comparan contenido y metadatos salvo fecha del nuevo intento.
    """
    try:
        existente = transaccion.registrar_si_ausente(plan)
        if existente is None:
            return _resultado('preparada_en_transaccion', plan=plan)
        actual, previo = plan.parametros(), existente.parametros()
        actual.pop('fecha_captura')
        previo.pop('fecha_captura')
        if actual == previo:
            return _resultado('duplicada', plan=existente)
        return _resultado('bloqueada', [_error('persistencia', 'CONFLICTO_EVIDENCIA')])
    except Exception:
        return _resultado('bloqueada', [_error('persistencia', 'ERROR_PERSISTENCIA')])
