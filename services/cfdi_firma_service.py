"""Motor offline y explícito; no registra rutas ni habilita emisión o timbrado."""
import base64
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from lxml import etree

from services.cfdi_cadena_original_service import generar_cadena_original
from services.cfdi_csd_service import validar_csd
from services.cfdi_xml_service import NS


XSD_DIR = Path(__file__).resolve().parents[1] / 'xsd_sat'


class _ResolverXSD(etree.Resolver):
    def resolve(self, url, public_id, context):
        recursos = {
            'http://www.sat.gob.mx/sitio_internet/cfd/catalogos/catCFDI.xsd': 'catCFDI.xsd',
            'http://www.sat.gob.mx/sitio_internet/cfd/tipoDatos/tdCFDI/tdCFDI.xsd': 'tdCFDI.xsd',
        }
        if url not in recursos:
            raise OSError('RECURSO_XSD_NO_AUTORIZADO')
        return self.resolve_string((XSD_DIR / recursos[url]).read_bytes(), context)


def validar_xml_firmado(xml):
    parser = etree.XMLParser(no_network=True, resolve_entities=False, load_dtd=False)
    parser.resolvers.add(_ResolverXSD())
    schema = etree.XMLSchema(etree.fromstring(
        (XSD_DIR / 'cfdv40.xsd').read_bytes(), parser))
    doc = etree.fromstring(xml, parser)
    if doc.getroottree().docinfo.doctype or any(isinstance(n, etree._Entity) for n in doc.iter()):
        raise ValueError('DTD_ENTIDADES_NO_PERMITIDOS')
    schema.assertValid(doc)


def firmar_cfdi(xml_borrador, certificado_der, instante, *, proveedor_csd, adaptador):
    """Devuelve artefactos solo tras verificar RSA y XSD; libera incluso ante error.

    Los proveedores son dependencias internas confiables, nunca flags de cliente.
    La autorización SAT sigue requiriendo un proveedor CSD real, fuera de esta fase.
    No retiene excepciones ni material privado en un resultado de error.
    """
    try:
        # Reutiliza la validación segura del borrador antes de preparar atributos.
        generar_cadena_original(xml_borrador)
        doc = etree.fromstring(xml_borrador, etree.XMLParser(
            no_network=True, resolve_entities=False, load_dtd=False))
        emisor = doc.find('{' + NS + '}Emisor')
        if emisor is None:
            raise ValueError('EMISOR_REQUERIDO')
        if instante.replace(tzinfo=None).isoformat(timespec='seconds') != doc.get('Fecha'):
            raise ValueError('FECHA_CSD_NO_CORRESPONDE')
        csd = validar_csd(certificado_der, emisor.get('Rfc'), instante, proveedor=proveedor_csd)
        if not csd['ok']:
            raise ValueError(','.join(csd['errores']))
        certificado = x509.load_der_x509_certificate(certificado_der)
        # Vincula matemáticamente el DER con la serie declarada por el proveedor.
        from services.cfdi_csd_service import _numero_certificado
        if _numero_certificado(certificado.serial_number) != csd['no_certificado']:
            raise ValueError('SERIE_CERTIFICADO_NO_CORRESPONDE')
        publica = certificado.public_key()
        if not isinstance(publica, rsa.RSAPublicKey) or publica.key_size < 2048:
            raise ValueError('LLAVE_RSA_INVALIDA')
        doc.set('NoCertificado', csd['no_certificado'])
        doc.set('Certificado', base64.b64encode(certificado_der).decode('ascii'))
        cadena = generar_cadena_original(etree.tostring(doc), certificado_preparado=True)
        contenido = cadena.encode('utf-8')
        firma = adaptador.firmar(contenido)
        publica.verify(firma, contenido, padding.PKCS1v15(), hashes.SHA256())
        doc.set('Sello', base64.b64encode(firma).decode('ascii'))
        xml = etree.tostring(doc, encoding='utf-8', xml_declaration=True)
        validar_xml_firmado(xml)
        return dict(ok=True, xml_borrador=xml_borrador, xml_firmado=xml,
                    cadena_original=cadena, rsa_sha256_valido=True, xsd_valido=True)
    finally:
        adaptador.liberar()
