"""Validación offline de CFDI recuperado; no verifica criptografía SAT."""
import base64
from datetime import datetime
import re
from lxml import etree

from services.cfdi_pac_service import ErrorPAC

CFDI = 'http://www.sat.gob.mx/cfd/4'
TFD = 'http://www.sat.gob.mx/TimbreFiscalDigital'
MAX_XML = 2 * 1024 * 1024


def decodificar_xml(valor):
    codigo = 'XML_TIMBRADO_INVALIDO'
    try:
        if type(valor) is not str or not 1 <= len(valor) <= MAX_XML * 4 // 3 + 4:
            raise ValueError
        xml = base64.b64decode(valor, validate=True)
        if not 1 <= len(xml) <= MAX_XML:
            raise ValueError
        return xml
    except Exception:
        pass
    raise ErrorPAC(codigo)


def validar_xml_timbrado(xml, uuid, *, cuerpo=None):
    # Importaciones diferidas: el contrato PAC también usa este validador.
    from services.cfdi_pac_service import validar_uuid, _VALIDACION_LOCK
    from services.cfdi_firma_service import validar_xml_firmado
    from services.cfdi_facturama_json import json_desde_xml
    try:
        validar_uuid(uuid)
        if type(xml) is not bytes or not 1 <= len(xml) <= MAX_XML:
            raise ValueError
        raiz = etree.fromstring(xml, etree.XMLParser(
            no_network=True, resolve_entities=False, load_dtd=False))
        if (raiz.getroottree().docinfo.doctype
                or any(isinstance(n, etree._Entity) for n in raiz.iter())
                or raiz.tag != '{%s}Comprobante' % CFDI
                or raiz.get('Version') != '4.0'):
            raise ValueError
        complementos = raiz.findall('{%s}Complemento' % CFDI)
        timbres = raiz.findall('.//{%s}TimbreFiscalDigital' % TFD)
        if (len(complementos) != 1 or len(timbres) != 1
                or list(complementos[0]) != timbres):
            raise ValueError
        t = timbres[0]
        if (t.get('Version') != '1.1' or t.get('UUID', '').upper() != uuid
                or len(t) or t.get('SelloCFD') != raiz.get('Sello')):
            raise ValueError
        for nombre in ('FechaTimbrado', 'RfcProvCertif', 'NoCertificadoSAT',
                       'SelloCFD', 'SelloSAT'):
            if not t.get(nombre, '').strip():
                raise ValueError
        if (not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}', t.get('FechaTimbrado'))
                or not re.fullmatch(r'[A-Z&Ñ]{3}[0-9]{6}[A-Z0-9]{3}', t.get('RfcProvCertif'))):
            raise ValueError
        datetime.fromisoformat(t.get('FechaTimbrado'))
        if len(t.get('NoCertificadoSAT')) != 20 or not t.get('NoCertificadoSAT').isdigit():
            raise ValueError
        for nombre in ('SelloCFD', 'SelloSAT'):
            if not base64.b64decode(t.get(nombre), validate=True):
                raise ValueError
        # CFDI completo contra XSD SAT local; el TFD se verifica arriba,
        # porque su esquema no está instalado en el catálogo local.
        raiz.remove(complementos[0])
        sin_timbre = etree.tostring(raiz)
        with _VALIDACION_LOCK:
            validar_xml_firmado(sin_timbre)
        if cuerpo is not None:
            if json_desde_xml(sin_timbre, folio=cuerpo['Folio']) != cuerpo:
                raise ValueError
        return xml
    except Exception:
        pass
    raise ErrorPAC('XML_TIMBRADO_INVALIDO')
