"""Cadena original offline del borrador CFDI 4.0, sin firma ni certificado.

El resultado corresponde al borrador sin NoCertificado: no es una cadena lista
para firmar. No se agregan atributos ni se altera el XML de entrada.
"""
import json

from lxml import etree

from services.cfdi_xml_service import generar_xml_cfdi, NS
from xslt_sat.manage_sat_xslt import MANIFEST, compile_local


def generar_cadena_original(xml_borrador, *, certificado_preparado=False):
    """Transforma bytes UTF-8 con el paquete local verificado en cada llamada.

    Rechaza DTD y entidades; el compilador solo resuelve recursos del manifiesto
    y deniega lectura/escritura de archivos y red durante la transformacion.
    Los errores se propagan al llamador; nunca devuelve cadenas parciales.
    """
    parser = etree.XMLParser(no_network=True, resolve_entities=False, load_dtd=False)
    doc = etree.fromstring(xml_borrador, parser)
    if doc.getroottree().docinfo.doctype or any(
            isinstance(node, etree._Entity) for node in doc.iter()):
        raise ValueError('DTD_ENTIDADES_NO_PERMITIDOS')
    if doc.tag != '{' + NS + '}Comprobante' or doc.get('Version') != '4.0':
        raise ValueError('BORRADOR_CFDI_40_REQUERIDO')
    if certificado_preparado:
        if (doc.get('Sello') is not None or not doc.get('Certificado')
                or not doc.get('NoCertificado')):
            raise ValueError('CERTIFICADO_NO_PREPARADO_O_SELLO_PRESENTE')
    elif any(key in doc.attrib for key in ('Sello', 'Certificado', 'NoCertificado')):
        raise ValueError('BORRADOR_CON_ATRIBUTOS_DE_FIRMA')
    manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    transform = compile_local(manifest)
    cadena = str(transform(doc))
    if not cadena.startswith('||4.0|') or not cadena.endswith('||'):
        raise ValueError('CADENA_ORIGINAL_INVALIDA')
    return cadena


def preparar_cadena_original(evidencia, empresa_id, datos_fiscales, *,
                            verificar_datos_fiscales=None):
    """Genera XML borrador y cadena separados; conserva el XML ante error XSLT."""
    resultado = generar_xml_cfdi(
        evidencia, empresa_id, datos_fiscales,
        verificar_datos_fiscales=verificar_datos_fiscales)
    salida = dict(ok=False, errores=resultado['errores'],
                  xml_borrador=resultado['xml'], xml_firmado=None,
                  cadena_original=None, dependencias_pendientes=[])
    if not resultado['ok']:
        return salida
    try:
        salida['cadena_original'] = generar_cadena_original(resultado['xml'])
    except (OSError, ValueError, TypeError, KeyError, etree.LxmlError):
        salida['errores'] = [dict(campo='cadena_original',
            codigo='XSLT_OFICIAL_NO_DISPONIBLE_O_NO_VERIFICADA_O_TRANSFORMACION_INVALIDA')]
        return salida
    salida['ok'] = True
    return salida
