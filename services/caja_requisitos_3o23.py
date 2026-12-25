"""Preparación offline y evidencia PAC firmada por un testigo independiente.

No incluye firmante, credenciales, transporte, SQL ni configuración operativa.
La clave pública del testigo debe instalarse por un canal administrativo fiable;
una clave o un sobre aportados por el cliente HTTP no son una autoridad.
"""
import base64
import re
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from services.caja_envio_durable import IdentidadEnvio, canonico
from services.cfdi_facturama_json import json_desde_xml
from services.cfdi_pac_service import ErrorPAC, validar_uuid

SERVIDOR = 'https://apisandbox.facturama.mx'
RUTA = '/api-lite/4/cfdis'


@dataclass(frozen=True)
class Candidato23:
    xml: bytes
    hash_xml: str
    hash_json: str
    folio: str

    def comprobar(self, xml, identidad):
        if (identidad.documento in (4, 5, 6) or xml != self.xml
                or (identidad.hash_xml, identidad.hash_json, identidad.folio) !=
                (self.hash_xml, self.hash_json, self.folio)):
            raise ErrorPAC('CANDIDATO_INDEPENDIENTE_REQUERIDO')
        identidad.cuerpo(xml)
        # Una instancia construida manualmente tampoco amplía el paquete fiscal.
        from services.caja_integracion_3o22 import HASH_XML
        raiz = ET.fromstring(xml)
        if (not re.fullmatch(r'CAJA-3O23-[0-9a-f]{24}', self.folio)
                or raiz.get('Folio') != self.folio
                or raiz.find('.//{http://www.sat.gob.mx/cfd/4}Concepto').get(
                    'Descripcion') != 'PRUEBA SANDBOX CAJA SYS 3O.23 INDEPENDIENTE'):
            raise ErrorPAC('PLANTILLA_NO_ACREDITADA')
        raiz.set('Fecha', '2026-11-02T13:16:56')
        raiz.set('Folio', 'CAJA-3O19-CANDIDATO-0001')
        raiz.find('.//{http://www.sat.gob.mx/cfd/4}Concepto').set(
            'Descripcion', 'PRUEBA SANDBOX CAJA SYS 3O.19 INDEPENDIENTE')
        # El traductor registra el prefijo cfdi antes de serializar.
        if sha256(ET.tostring(raiz, encoding='utf-8')).hexdigest() != HASH_XML:
            raise ErrorPAC('PLANTILLA_NO_ACREDITADA')


def congelar_candidato(original, *, ahora):
    """Nuevo sucesor sin reserva. Invocar justo antes de revisar/autorizar emisión.

    Una congelación posterior produce otro folio y requiere hashes/autorización
    propios. Nunca se refresca un paquete reservado ni se cambia automáticamente
    la fecha dentro del envío. El original aprobado permanece intacto.
    """
    from services.caja_integracion_3o22 import HASH_XML
    if sha256(original).hexdigest() != HASH_XML:
        raise ErrorPAC('PLANTILLA_NO_ACREDITADA')
    if not isinstance(ahora, datetime) or ahora.utcoffset() is None:
        raise ErrorPAC('VIGENCIA_NO_ACREDITADA')
    raiz = ET.fromstring(original)
    folio = 'CAJA-3O23-' + uuid4().hex[:24]
    fecha = ahora.astimezone(timezone(timedelta(hours=-6))).replace(microsecond=0)
    raiz.set('Fecha', fecha.isoformat(timespec='seconds').split('-06:00')[0])
    raiz.set('Folio', folio)
    raiz.find('.//{http://www.sat.gob.mx/cfd/4}Concepto').set(
        'Descripcion', 'PRUEBA SANDBOX CAJA SYS 3O.23 INDEPENDIENTE')
    xml = ET.tostring(raiz, encoding='utf-8')
    cuerpo = json_desde_xml(xml, folio=folio)
    return Candidato23(xml, sha256(xml).hexdigest(),
                       sha256(canonico(cuerpo).encode()).hexdigest(), folio)


class FuenteEvidenciaPAC:
    """Verifica testimonio Ed25519 de captura PAC autenticada fuera del envío.

    El testigo debe observar TLS, cuenta Sandbox, solicitud, Id, UUID y XML
    originales. Esta clase verifica su testimonio, no sustituye esa captura
    ni los validadores fiscales. No firma ni fabrica evidencia del proveedor.
    `leer` es almacenamiento interno; `cuenta` es un identificador no secreto.
    """
    def __init__(self, *, clave_publica, cuenta, leer, reloj):
        self._clave = Ed25519PublicKey.from_public_bytes(clave_publica)
        if type(cuenta) is not str or not cuenta.strip():
            raise ValueError('CUENTA_TESTIGO_REQUERIDA')
        self._cuenta, self._leer, self._reloj = cuenta, leer, reloj

    def _obtener(self, solicitud):
        intento, identidad = solicitud
        if type(intento) is not int or intento <= 0:
            raise ValueError
        identidad.validar()
        sobre = self._leer(solicitud)
        # Canonicalizar y leer una copia evita mutaciones posteriores del almacén.
        import json
        datos = json.loads(canonico(sobre['datos']))
        self._clave.verify(base64.b64decode(sobre['firma'], validate=True),
                           canonico(datos).encode())
        ahora = self._reloj()
        capturada = datetime.fromisoformat(datos['capturada_utc'])
        vence = datetime.fromisoformat(datos['vence_utc'])
        if (any(d.utcoffset() is None for d in (ahora, capturada, vence))
                or not capturada <= ahora <= vence
                or not timedelta(0) < vence - capturada <= timedelta(hours=1)
                or datos['version'] != 1 or datos['servidor'] != SERVIDOR
                or datos['ruta_emision'] != RUTA or datos['cuenta'] != self._cuenta
                or datos['intento'] != intento or datos['identidad'] != asdict(identidad)
                or datos['proveedor'] != 'facturama' or datos['estado'] != 'vigente'):
            raise ValueError
        validar_uuid(datos['uuid'])
        remoto = datos['id_proveedor']
        if (type(remoto) is not str or not 1 <= len(remoto) <= 256
                or remoto.strip() != remoto or any(ord(c) < 32 for c in remoto)):
            raise ValueError
        huella = datos['sha256_xml_timbrado']
        if (type(huella) is not str or len(huella) != 64
                or any(c not in '0123456789abcdef' for c in huella)):
            raise ValueError
        return datos

    def resolver(self, solicitud):
        try:
            datos = self._obtener(solicitud)
            return datos['id_proveedor'], datos['uuid']
        except Exception:
            pass
        raise ErrorPAC('EVIDENCIA_PAC_NO_ACREDITADA')

    def __call__(self, solicitud, respuesta):
        try:
            datos = self._obtener(solicitud)
            return (respuesta.simulado is False and respuesta.proveedor == 'facturama'
                    and respuesta.estado == datos['estado']
                    and respuesta.uuid == datos['uuid']
                    and respuesta.id_proveedor == datos['id_proveedor']
                    and sha256(respuesta.xml_timbrado).hexdigest() ==
                    datos['sha256_xml_timbrado'])
        except Exception:
            return False
