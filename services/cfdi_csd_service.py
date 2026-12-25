"""Contrato para un futuro adaptador CSD confiable; sin firma ni llaves reales.

El adaptador será código interno, nunca datos ni flags enviados por el cliente.
Deberá analizar X.509, verificar cadena SAT, uso CSD (no FIEL), RFC y revocación,
y obtener la clave pública del proveedor de llaves autorizado. Esta fase no
implementa ese adaptador ni interpreta certificados reales.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol


@dataclass(frozen=True)
class InspeccionCSD:
    numero_serie: int
    vigente_desde: datetime
    vigente_hasta: datetime
    rfc: str
    algoritmo: str
    clave_publica_certificado: bytes  # DER SubjectPublicKeyInfo
    clave_publica_proveedor: bytes  # misma codificación; jamás la llave privada


class ProveedorCSD(Protocol):
    def inspeccionar(self, certificado_der: bytes) -> InspeccionCSD:
        """Analiza el certificado y consulta solo la parte pública de la llave."""
        ...

    def verificar_autorizacion(self, certificado_der: bytes, rfc: str,
                              instante: datetime) -> bool:
        """Valida confianza SAT, propósito CSD, titular y revocación offline.

        Debe rechazar evidencia ausente o desactualizada. Sin red ni escrituras.
        """
        ...


def _numero_certificado(serial):
    if type(serial) is not int or serial <= 0 or serial.bit_length() > 160:
        raise ValueError('NUMERO_CERTIFICADO_INVALIDO')
    raw = serial.to_bytes((serial.bit_length() + 7) // 8, 'big')
    if len(raw) != 20 or any(c < 48 or c > 57 for c in raw):
        raise ValueError('NUMERO_CERTIFICADO_INVALIDO')
    return raw.decode('ascii')


def validar_csd(certificado_der, rfc_emisor, instante, *, proveedor=None):
    """Prevalidación con adaptador explícito; no habilita firma ni emite XML.

    El proveedor vincula la inspección al DER recibido. Sus fallos operativos
    se propagan. No se reciben contraseñas, rutas ni bytes de llaves privadas.
    La fecha de comprobante debe suministrarse con zona horaria explícita.
    """
    def rechazo(codigo):
        return dict(ok=False, errores=[codigo], no_certificado=None)

    if type(certificado_der) is not bytes or not certificado_der:
        return rechazo('CERTIFICADO_REQUERIDO')
    if (not isinstance(instante, datetime) or instante.utcoffset() is None
            or type(rfc_emisor) is not str or not rfc_emisor):
        return rechazo('CONTEXTO_CSD_INVALIDO')
    if proveedor is None:
        return rechazo('ADAPTADOR_CSD_NO_DISPONIBLE')
    info = proveedor.inspeccionar(certificado_der)
    if not isinstance(info, InspeccionCSD):
        return rechazo('CERTIFICADO_INVALIDO')
    try:
        numero = _numero_certificado(info.numero_serie)
    except ValueError as exc:
        return rechazo(str(exc))
    if (not isinstance(info.vigente_desde, datetime)
            or not isinstance(info.vigente_hasta, datetime)
            or info.vigente_desde.utcoffset() is None
            or info.vigente_hasta.utcoffset() is None):
        return rechazo('VIGENCIA_INVALIDA')
    if not info.vigente_desde <= instante.astimezone(timezone.utc) <= info.vigente_hasta:
        return rechazo('CERTIFICADO_FUERA_DE_VIGENCIA')
    if info.rfc != rfc_emisor:
        return rechazo('RFC_CERTIFICADO_NO_CORRESPONDE')
    if info.algoritmo != 'RSA':
        return rechazo('ALGORITMO_CSD_NO_ADMITIDO')
    if (type(info.clave_publica_certificado) is not bytes
            or not info.clave_publica_certificado
            or type(info.clave_publica_proveedor) is not bytes
            or info.clave_publica_certificado != info.clave_publica_proveedor):
        return rechazo('LLAVE_PRIVADA_NO_CORRESPONDE')
    if proveedor.verificar_autorizacion(certificado_der, rfc_emisor, instante) is not True:
        return rechazo('CSD_NO_AUTORIZADO_O_NO_VERIFICADO')
    return dict(ok=True, errores=[], no_certificado=numero)
