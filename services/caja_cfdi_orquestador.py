"""3O.8: orquestacion offline. Sin SQL, endpoints, credenciales ni envio real.

Los puertos de lectura/autorizacion son internos del servidor. El diario local
es exclusivamente de ensayo: no sustituye RepositorioPAC en una futura emision.
"""
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
import json
import xml.etree.ElementTree as ET

from services.caja_cfdi_preparacion import preparar_reserva
from services.cfdi_csd_service import validar_csd
from services.cfdi_facturama_adapter import FacturamaAdapter
from services.cfdi_facturama_ensayo import guardar_nuevo, codificar
from services.cfdi_facturama_json import json_desde_xml
from services.cfdi_pac_service import (
    ErrorPAC, emitir_con_reserva, datos_respuesta_pac, reconstruir_respuesta_pac,
)

ESTADOS = ('reservado', 'preparado', 'enviado', 'timbrado', 'rechazado', 'incierto')


class TransporteBloqueado:
    def request(self, *args, **kwargs):
        raise ErrorPAC('TRANSPORTE_REAL_DESHABILITADO_3O8')


class DiarioEnsayo:
    """Reserva exclusiva/fsync; fallos, rechazos y caidas nunca liberan clave.

    Solo archivos nuevos bajo un directorio de ensayo ya existente. La reserva
    se comparte por empresa/documento entre instancias y reinicios.
    """
    def __init__(self, ruta):
        self.ruta = Path(ruta)

    def reservar(self, empresa, documento, identidad, huella):
        ruta = self.ruta / f'{empresa}-{documento}'
        try:
            ruta.mkdir()
        except FileExistsError:
            try:
                previo = json.loads((ruta / 'reserva.json').read_bytes())
            except Exception:
                raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION') from None
            if previo != dict(identidad=identidad, huella=huella):
                raise ErrorPAC('CLAVE_IDEMPOTENCIA_CONFLICTO')
            resultado = ruta / 'resultado.json'
            respuesta = (reconstruir_respuesta_pac(json.loads(resultado.read_bytes()))
                         if resultado.exists() else None)
            return dict(id=documento, nueva=False, respuesta=respuesta)
        guardar_nuevo(ruta / 'reserva.json', codificar(dict(
            identidad=identidad, huella=huella)))
        return dict(id=documento, nueva=True, respuesta=None)

    def marcar_incierto(self, empresa, ident, codigo):
        guardar_nuevo(self.ruta / f'{empresa}-{ident}' / 'incierto.json',
                      codificar(dict(accion='CONSULTAR_SIN_REENVIAR')))

    def confirmar(self, empresa, ident, respuesta):
        guardar_nuevo(self.ruta / f'{empresa}-{ident}' / 'resultado.json',
                      codificar(datos_respuesta_pac(respuesta)))


class DoblePAC:
    """Resultado local declarado; no callbacks ni transportes inyectables."""
    def __init__(self, respuesta=None, *, resultado='exito'):
        self.respuesta, self.resultado, self.llamadas = respuesta, resultado, 0

    def ejecutar(self):
        self.llamadas += 1
        if self.resultado == 'rechazo':
            raise ErrorPAC('RECHAZO_DEFINITIVO_DOBLE')
        if self.resultado == 'comunicacion':
            raise ConnectionError
        if self.resultado != 'exito':
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
        datos_respuesta_pac(self.respuesta)
        if self.respuesta.simulado is not True:
            raise ErrorPAC('SOLO_RESPUESTA_SIMULADA')
        return self.respuesta


class OrquestadorFiscal:
    def __init__(self, *, leer_reserva, autorizar):
        self._leer, self._autorizar = leer_reserva, autorizar

    def preparar(self, *, empresa_id, documento_id, usuario_id, ahora, zona,
                 expediente_fiscal, certificado_der, proveedor_csd):
        if any(type(v) is not int or v <= 0 for v in
               (empresa_id, documento_id, usuario_id)):
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        if documento_id == 5:
            raise ErrorPAC('DOCUMENTO_5_SINTETICO_NO_EMITIBLE')
        if self._autorizar(empresa_id, usuario_id, documento_id) is not True:
            raise ErrorPAC('FACTURACION_NO_AUTORIZADA')
        reserva = deepcopy(self._leer(empresa_id, documento_id))
        paquete = preparar_reserva(**reserva, empresa_id=empresa_id,
            documento_id=documento_id, expediente_fiscal=expediente_fiscal)
        if not isinstance(ahora, datetime) or ahora.utcoffset() is None or zona is None:
            raise ErrorPAC('VIGENCIA_NO_ACREDITADA')
        fecha = datetime.fromisoformat(ET.fromstring(paquete['xml_original']).get('Fecha'))
        if fecha.tzinfo is not None:
            raise ErrorPAC('FECHA_XML_INVALIDA')
        fecha = fecha.replace(tzinfo=zona)
        if not timedelta(0) <= ahora - fecha <= timedelta(hours=72):
            raise ErrorPAC('FECHA_XML_FUERA_DE_VIGENCIA')
        rfc = reserva['documento']['emisor']['rfc']
        for instante in (fecha, ahora):
            if not validar_csd(certificado_der, rfc, instante, proveedor=proveedor_csd)['ok']:
                raise ErrorPAC('CSD_NO_ACREDITADO')
        # Contrato Facturama existente, sin invocar timbrar ni _request.
        adaptador = FacturamaAdapter(usuario='ENSAYO', password='SIN-SECRETO',
            preparar_emision=lambda xml: json_desde_xml(xml, folio=paquete['clave']),
            resolver_id=None, almacen=None, transporte=TransporteBloqueado())
        if adaptador._preparar(paquete['xml_original']) != paquete['solicitud']:
            raise ErrorPAC('TRADUCCION_FACTURAMA_INVALIDA')
        paquete['estado'] = 'preparado'
        return paquete

    def enviar_durable(self, *, adaptador, identidad, enviar, **contexto):
        """Ruta expl?cita; preparar/autorizaci?n antes de reserva y CAS."""
        paquete = self.preparar(**contexto)
        if ((paquete['empresa_id'], paquete['documento_id'], paquete['hash_xml']) !=
                (identidad.empresa, identidad.documento, identidad.hash_xml)
                or identidad.cuerpo(paquete['xml_original']) != paquete['solicitud']):
            raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
        reserva = adaptador.reservar_envio(identidad)
        return adaptador.enviar_durable((reserva['id'], identidad), enviar)

    def enviar_candidato_sandbox(self, *, adaptador, facturama, identidad, xml,
                                 usuario_id, timeout, **acreditacion):
        """3O.22: no se registra en rutas; requiere autorización externa del POST.

        Única adquisición en FacturamaAdapter, nunca enviar_durable anidado.
        """
        from services.caja_integracion_3o22 import preparar_candidato
        if (type(usuario_id) is not int or usuario_id <= 0
                or self._autorizar(identidad.empresa, usuario_id,
                                   identidad.documento) is not True):
            raise ErrorPAC('FACTURACION_NO_AUTORIZADA')
        preparar_candidato(xml, identidad, **acreditacion)
        if (type(facturama) is not FacturamaAdapter
                or facturama._almacen is not adaptador.repositorio
                or adaptador.repositorio._verificar_evidencia_pac is None):
            raise ErrorPAC('INTEGRACION_PAC_NO_ACREDITADA')
        facturama._timeout(timeout)
        if identidad.clave != sha256(
                f'{identidad.empresa}:{identidad.folio}'.encode()).hexdigest():
            raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
        if facturama._preparar(xml) != identidad.cuerpo(xml):
            raise ErrorPAC('TRADUCCION_FACTURAMA_INVALIDA')
        reserva = adaptador.reservar_envio(identidad)
        return facturama.timbrar(xml, clave=identidad.folio, timeout=timeout,
            empresa_id=identidad.empresa, documento_id=identidad.documento,
            solicitud_durable=(reserva['id'], identidad))

    def procesar(self, **contexto):
        paquete = self.preparar(**contexto)
        return dict(paquete=paquete, estado='preparado', enviado=False,
                    timbrado_habilitado=False)

    def simular(self, *, diario, doble, **contexto):
        if type(diario) is not DiarioEnsayo or type(doble) is not DoblePAC:
            raise ErrorPAC('SOLO_DOBLES_OFFLINE_3O8')
        paquete = self.preparar(**contexto)
        try:
            respuesta = emitir_con_reserva(diario, paquete['empresa_id'],
                paquete['documento_id'],
                sha256(f"{paquete['empresa_id']}:{paquete['clave']}".encode()).hexdigest(),
                paquete['hash_xml'], doble.ejecutar)
        except Exception as error:
            codigo = str(error) if isinstance(error, ErrorPAC) else 'RESULTADO_INCIERTO'
            estado = 'rechazado' if codigo == 'RECHAZO_DEFINITIVO_DOBLE' else 'incierto'
            return dict(estado=estado, simulacion=True, enviado=False,
                        reenviar=False, accion='CONSULTAR_RESULTADO_EXISTENTE',
                        codigo=codigo)
        return dict(estado='timbrado', simulacion=True, enviado=False,
                    reenviar=False, respuesta_fixture=respuesta)
