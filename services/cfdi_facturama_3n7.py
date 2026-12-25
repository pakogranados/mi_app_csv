"""Preparación 3N.7 exclusivamente offline. Sin transporte operativo."""
from hashlib import sha256
from pathlib import Path

from services.cfdi_facturama_ensayo import (
    AUTORIZACION as AUTORIZACION_3N5, TransporteSimulado, codificar,
    ejecutar_una, preparar, guardar_nuevo,
)
from services.cfdi_pac_service import ErrorPAC

BASE = Path(__file__).resolve().parents[1]
ARCHIVOS = BASE / 'docs' / '3n7'
EXPEDIENTE = BASE / 'private_cfdi_3n7' / 'unica-emision'
FOLIO = 'CAJA-3N7-0001'
AUTORIZACION = 'AUTORIZO UN POST CFDI EKU9003173C9 FACTURAMA SANDBOX 3N.7'


def validar_paquete():
    """Comprueba bytes revisables y datos fiscales; no consulta al proveedor."""
    xml = (ARCHIVOS / 'original.xml').read_bytes()
    cuerpo = preparar(xml, FOLIO)
    # Lista cerrada: ningún concepto, importe o dato adicional es autorizable.
    esperado = dict(ProductCode='01010101', UnitCode='H87',
        Description='PRUEBA SINTETICA CAJA SYS 3N.7', TaxObject='02',
        Quantity=1.0, UnitPrice=100.0, Subtotal=100.0, Total=116.0,
        Taxes=[dict(Name='IVA', Base=100.0, Rate=0.16, Total=16.0,
                    IsRetention=False)])
    if (cuerpo['Items'] != [esperado] or cuerpo['PaymentForm'] != '01'
            or cuerpo['Date'] != '2026-10-31T12:00:00'
            or set(cuerpo) != {'Folio', 'Date', 'Currency', 'CfdiType',
                'PaymentForm', 'PaymentMethod', 'ExpeditionPlace', 'Exportation',
                'Issuer', 'Receiver', 'Items'}):
        raise ErrorPAC('PAQUETE_FISCAL_NO_AUTORIZABLE')
    solicitud = codificar(cuerpo)
    if (ARCHIVOS / 'solicitud.json').read_bytes() != solicitud:
        raise ErrorPAC('JSON_NO_COINCIDE_CON_XML')
    manifiesto = dict(fase='3N.7', ambiente='sandbox',
        url='https://apisandbox.facturama.mx/api-lite/4/cfdis', metodo='POST',
        max_post=1, reintentos=0, folio=FOLIO,
        sha256_xml=sha256(xml).hexdigest(), sha256_json=sha256(solicitud).hexdigest(),
        expediente=str(EXPEDIENTE), red_habilitada=False)
    if (ARCHIVOS / 'manifiesto.json').read_bytes() != codificar(manifiesto):
        raise ErrorPAC('MANIFIESTO_NO_COINCIDE')
    return xml, manifiesto


def simular_una(*, autorizacion, huella_paquete, transporte):
    if type(transporte) is not TransporteSimulado:
        raise ErrorPAC('RED_REAL_NO_HABILITADA_3N7')
    xml, manifiesto = validar_paquete()
    if (autorizacion != AUTORIZACION
            or huella_paquete != sha256(codificar(manifiesto)).hexdigest()):
        raise ErrorPAC('AUTORIZACION_EXPLICITA_REQUERIDA')
    # El expediente es fijo: no hay argumento para cambiar carpeta y reenviar.
    EXPEDIENTE.parent.mkdir(exist_ok=True)
    respuesta = ejecutar_una(xml=xml, folio=FOLIO, expediente=EXPEDIENTE,
        autorizacion=AUTORIZACION_3N5, huella_autorizada=sha256(xml).hexdigest(),
        transporte=transporte)
    # resultado.json de 3N.5 ya conserva UUID, Id y XML base64 validados.
    # Fallar aquí conserva la reserva y exige conciliación, nunca reenvío.
    guardar_nuevo(EXPEDIENTE / 'timbrado.xml', respuesta.xml_timbrado)
    guardar_nuevo(EXPEDIENTE / 'paquete.json', codificar(manifiesto))
    return respuesta


if __name__ == '__main__':
    raise SystemExit('3N.7: emisión bloqueada; solo pruebas simuladas.')
