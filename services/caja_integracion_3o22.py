"""Preparación pura del candidato congelado. No abre archivos, SQL ni red.

Los proveedores de CSD y registro Sandbox son puertos internos de confianza;
su implementación y evidencia actual siguen siendo requisitos de activación.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from services.caja_envio_durable import canonico
from services.cfdi_csd_service import validar_csd
from services.cfdi_pac_service import ErrorPAC

HASH_XML = '8b270989d462bd3b86788b66eb6bb7caefd361b668129f47e38b20d78bf3b51f'
HASH_JSON = '617cb7c5b6f47bb2167f82578ce7aa3bb3dbe32fd9579125776f5163e7ec9e05'
HASH_JSON_CANONICO = 'd73a0d36f0185fc12007d675de68f70158709c84bc10af3c1fdb7d54fb5beac8'


def preparar_candidato(xml, identidad, *, ahora, certificado_der, proveedor_csd,
                       acreditar_registro_sandbox, candidato_aprobado=None):
    cuerpo = identidad.cuerpo(xml)
    if candidato_aprobado is not None:
        from services.caja_requisitos_3o23 import Candidato23
        if type(candidato_aprobado) is not Candidato23:
            raise ErrorPAC('CANDIDATO_INDEPENDIENTE_REQUERIDO')
        candidato_aprobado.comprobar(xml, identidad)
    elif (identidad.documento in (4, 5, 6) or identidad.hash_xml != HASH_XML
            or identidad.hash_json != HASH_JSON_CANONICO
            or sha256(canonico(cuerpo).encode()).hexdigest() != HASH_JSON_CANONICO):
        raise ErrorPAC('CANDIDATO_INDEPENDIENTE_REQUERIDO')
    # La igualdad de hashes conserva RFC, regímenes, receptor, impuestos y formato
    # del candidato aprobado, sin regenerarlo ni sustituir su folio.
    if not isinstance(ahora, datetime) or ahora.utcoffset() is None:
        raise ErrorPAC('VIGENCIA_NO_ACREDITADA')
    fecha = datetime.fromisoformat(cuerpo['Date']).replace(
        tzinfo=timezone(timedelta(hours=-6)))  # CP 42501, zona acreditada 3O.19
    if not timedelta(0) <= ahora - fecha <= timedelta(hours=1):
        raise ErrorPAC('FECHA_XML_FUERA_DE_VIGENCIA')
    for instante in (fecha, ahora):
        if not validar_csd(certificado_der, cuerpo['Issuer']['Rfc'], instante,
                           proveedor=proveedor_csd)['ok']:
            raise ErrorPAC('CSD_NO_ACREDITADO')
    if (acreditar_registro_sandbox is None or acreditar_registro_sandbox(
            certificado_der, cuerpo['Issuer']['Rfc'], ahora) is not True):
        raise ErrorPAC('REGISTRO_CSD_SANDBOX_NO_ACREDITADO')
    return cuerpo
