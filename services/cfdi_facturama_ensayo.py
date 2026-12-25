"""3N.5: ejecutor aislado. Entrega cerrada a red; sin Flask, SQL ni .env.

El expediente es de un solo uso, incluso si falla antes del POST. No borrar
para repetir. La activación del transporte real requiere otra revisión.
"""
import json
import os
from hashlib import sha256
from pathlib import Path

from services.cfdi_facturama_adapter import FacturamaAdapter
from services.cfdi_facturama_json import json_desde_xml
from services.cfdi_pac_service import ErrorPAC, datos_respuesta_pac
from services.cfdi_xml_timbrado import validar_xml_timbrado

SERVIDOR = 'https://apisandbox.facturama.mx'
AUTORIZACION = 'AUTORIZO UNA EMISION CFDI 4.0 FACTURAMA SANDBOX 3N.5'


def guardar_nuevo(ruta, contenido):
    # Exclusión entre procesos, sin sobrescritura; fsync antes de continuar.
    with open(ruta, 'xb') as archivo:
        archivo.write(contenido)
        archivo.flush()
        os.fsync(archivo.fileno())


def codificar(datos):
    return json.dumps(datos, sort_keys=True, ensure_ascii=True).encode('ascii')


def preparar(xml, folio):
    cuerpo = json_desde_xml(xml, folio=folio)
    if (cuerpo['Issuer'] != dict(Rfc='EKU9003173C9',
            Name='ESCUELA KEMPER URGATE', FiscalRegime='601')
            or cuerpo['ExpeditionPlace'] != '42501'
            or cuerpo['Receiver'] != dict(Rfc='URE180429TM6',
                Name='UNIVERSIDAD ROBOTICA ESPAÑOLA', FiscalRegime='601',
                TaxZipCode='86991', CfdiUse='G03')):
        raise ErrorPAC('SOLO_IDENTIDADES_PUBLICAS_DE_PRUEBA')
    # No aceptar certificados, llaves o firmas locales, ni siquiera de pruebas.
    from lxml import etree
    raiz = etree.fromstring(xml)
    if any(raiz.get(k) for k in ('Sello', 'Certificado', 'NoCertificado')):
        raise ErrorPAC('MATERIAL_CRIPTOGRAFICO_LOCAL_PROHIBIDO')
    return cuerpo


class TransporteSimulado:
    """Única clase admitida en esta entrega. Nunca utiliza sockets."""
    def __init__(self, respuesta=None, error=None):
        self.respuesta, self.error = respuesta, error
        self.llamadas = []

    def request(self, metodo, url, **kwargs):
        if (metodo != 'POST' or url != SERVIDOR + '/api-lite/4/cfdis'
                or self.llamadas or kwargs.get('allow_redirects') is not False):
            raise ErrorPAC('OPERACION_PROHIBIDA')
        self.llamadas.append((metodo, url))
        if self.error is not None:
            raise self.error
        return self.respuesta


class Expediente:
    def __init__(self, ruta):
        self.ruta = Path(ruta)

    def reservar(self, empresa, documento, clave, huella):
        # Directorio exclusivo: otro proceso/reinicio no podrá reservar de nuevo.
        try:
            self.ruta.mkdir(exist_ok=False)
        except FileExistsError:
            raise ErrorPAC('EXPEDIENTE_EXISTENTE_NO_REENVIAR') from None
        guardar_nuevo(self.ruta / 'reserva.json', codificar(dict(
            empresa=empresa, documento=documento, clave=clave, sha256=huella,
            estado='en_proceso', ambiente='sandbox', servidor=SERVIDOR)))
        return dict(id=1, nueva=True, respuesta=None)

    def marcar_incierto(self, empresa, intento, codigo):
        guardar_nuevo(self.ruta / 'incierto.json', codificar(dict(
            estado='resultado_desconocido', accion='CONCILIAR_SIN_POST')))

    def confirmar(self, empresa, intento, respuesta):
        guardar_nuevo(self.ruta / 'resultado.json', codificar(datos_respuesta_pac(respuesta)))


def ejecutar_una(*, xml, folio, expediente, autorizacion, huella_autorizada,
                 transporte):
    """Simulación del flujo completo; no admite credenciales del usuario.

    La autorización liga bytes exactos, folio y expediente en la revisión humana.
    El hash no constituye autorización ni acredita procedencia de la cuenta/CSD.
    """
    if autorizacion != AUTORIZACION or sha256(xml).hexdigest() != huella_autorizada:
        raise ErrorPAC('AUTORIZACION_EXPLICITA_REQUERIDA')
    if type(transporte) is not TransporteSimulado:
        raise ErrorPAC('RED_REAL_NO_HABILITADA_3N5')
    cuerpo = preparar(xml, folio)
    almacen = Expediente(expediente)
    pac = FacturamaAdapter(usuario='SIMULACION-SIN-CUENTA', password='SIN-SECRETO',
        preparar_emision=lambda original: preparar(original, folio),
        resolver_id=lambda _: None, almacen=almacen, transporte=transporte)
    # Conservación exacta antes de la reserva/red; no cambia XML, fecha o folio.
    # reservar crea el expediente; envolver para guardar originales antes del POST.
    reservar = almacen.reservar

    def reserva_con_original(*args):
        reserva = reservar(*args)
        guardar_nuevo(almacen.ruta / 'original.xml', xml)
        guardar_nuevo(almacen.ruta / 'solicitud.json', codificar(cuerpo))
        return reserva

    almacen.reservar = reserva_con_original
    return pac.timbrar(xml, clave='3N5:' + folio, timeout=10,
                      empresa_id=930305, documento_id=93030501)


def conciliar_evidencia(*, expediente, xml_timbrado, uuid, id_proveedor, folio):
    """Offline: coteja evidencia obtenida por operador; nunca libera reserva.

    No prueba pertenencia del Id a la cuenta: requiere evidencia del proveedor
    revisada por el responsable. No marca resultado como emisión confirmada.
    """
    ruta = Path(expediente)
    reserva = json.loads((ruta / 'reserva.json').read_bytes())
    original = (ruta / 'original.xml').read_bytes()
    if sha256(original).hexdigest() != reserva['sha256']:
        raise ErrorPAC('ORIGINAL_ALTERADO')
    cuerpo = preparar(original, folio)
    if (ruta / 'solicitud.json').read_bytes() != codificar(cuerpo):
        raise ErrorPAC('SOLICITUD_ALTERADA')
    if (type(id_proveedor) is not str or not id_proveedor.strip()
            or len(id_proveedor) > 256 or any(ord(c) < 32 for c in id_proveedor)):
        raise ErrorPAC('FACTURAMA_ID_NO_DISPONIBLE')
    xml = validar_xml_timbrado(xml_timbrado, uuid, cuerpo=cuerpo)
    guardar_nuevo(ruta / 'evidencia_conciliacion.json', codificar(dict(
        uuid=uuid, id_proveedor=id_proveedor, sha256_xml=sha256(xml).hexdigest(),
        estado='COTEJADO_OFFLINE_PENDIENTE_REVISION_PROVEEDOR')))
    guardar_nuevo(ruta / 'evidencia_conciliacion.xml', xml)


if __name__ == '__main__':
    raise SystemExit('3N.5: red bloqueada. Ejecutar únicamente la suite simulada.')
