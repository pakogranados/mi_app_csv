"""3O.7: inspeccion offline de una reserva existente. Sin transporte ni SQL.

Entradas exclusivamente de almacenamiento confiable del servidor. No es una
autorizacion de emision; no cambia fechas, estados, ventas ni reservas PAC.
"""
from copy import deepcopy
from hashlib import sha256
import json
import xml.etree.ElementTree as ET

from services.caja_fiscal_validator import FiscalValidator
from services.cfdi_facturama_json import json_desde_xml
from services.cfdi_pac_service import ErrorPAC
from services.cfdi_xml_service import _construir


ESTADOS = ('reservado', 'enviado_al_pac', 'timbrado', 'rechazado', 'incierto')


def preparar_reserva(documento, ticket, vinculo, ocupacion, *, empresa_id,
                     documento_id, venta_id, expediente_fiscal):
    """Devuelve un paquete revisable; jamas llama timbrar/reservar/confirmar.

Los mappings deben ser proyecciones con nombres de columnas, no datos HTTP.
La validacion de catalogos e impuestos usa el expediente fiscal existente.
La vigencia actual/CSD y la reserva durable se comprueban antes de una futura
emision, fuera de esta funcion. Un paquete valido no habilita su envio.
"""
    d, t = deepcopy(documento), deepcopy(ticket)
    if any(type(v) is not int or v <= 0 for v in
           (empresa_id, documento_id, venta_id)):
        raise ErrorPAC('IDENTIDAD_INVALIDA')
    if (d['empresa_id'] != empresa_id or d['id'] != documento_id
            or t['empresa_id'] != empresa_id or t['ticket_id'] != venta_id
            or t['origen'] != 'caja_sys' or d['modalidad'] != 'individual'
            or any(v['empresa_id'] != empresa_id or
                   v['documento_id'] != documento_id or
                   v['ticket_fiscal_id'] != t['id'] for v in (vinculo, ocupacion))):
        raise ErrorPAC('VINCULO_RESERVA_INVALIDO')
    if (d['estado_emision'] != 'borrador' or d['resultado_emision'] != 'sin_resultado'
            or d['uuid'] is not None):
        raise ErrorPAC('RESERVA_NO_PREPARABLE')
    xml = d['xml']
    if type(xml) is not bytes or sha256(xml).hexdigest() != d['hash_xml']:
        raise ErrorPAC('HASH_XML_INVALIDO')
    snapshot = t['snapshot']
    if (type(snapshot) is not str or
            sha256(snapshot.encode('utf-8')).hexdigest() != t['hash_snapshot']):
        raise ErrorPAC('HASH_SNAPSHOT_INVALIDO')
    s = json.loads(snapshot)
    if (s['empresa_id'] != empresa_id or s['ticket_id'] != venta_id
            or s['origen'] != 'caja_sys'):
        raise ErrorPAC('VINCULO_RESERVA_INVALIDO')
    folio = f'caja_sys:{empresa_id}:{venta_id}'
    cuerpo = json_desde_xml(xml, folio=folio)
    raiz = ET.fromstring(xml)
    datos = dict(emisor=d['emisor'], receptor=d['receptor'],
                 fecha=raiz.get('Fecha'), lugar_expedicion=raiz.get('LugarExpedicion'),
                 exportacion=raiz.get('Exportacion'))
    if not FiscalValidator(expediente_fiscal)(dict(snapshot=s, datos_fiscales=datos)):
        raise ErrorPAC('VALIDACION_FISCAL_PENDIENTE')
    # Reusa la construccion fiscal existente para cotejar conceptos y agregados,
    # no solo el total. Nunca sustituye el XML congelado por el reconstruido.
    esperado = ET.tostring(_construir(s, datos), encoding='unicode')
    if ET.canonicalize(xml) != ET.canonicalize(esperado):
        raise ErrorPAC('XML_SNAPSHOT_CONFLICTO')
    return dict(empresa_id=empresa_id, documento_id=documento_id, venta_id=venta_id,
                estado='reservado', clave=folio, hash_xml=d['hash_xml'],
                xml_original=xml, solicitud=cuerpo, timbrado_habilitado=False)
