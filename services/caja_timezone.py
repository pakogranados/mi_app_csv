"""Configuracion explicita por empresa; sin SQL ni zona global implicita."""
from collections.abc import Mapping
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def resolver_zona_caja(config, empresa_id):
    """Solo acredita entradas administrativas con ubicacion confirmada.

    Una empresa puede representar una sucursal. No hereda de otra empresa.
    """
    entradas = config.get('CAJA_ZONAS_POR_EMPRESA', {})
    if type(empresa_id) is not int or not isinstance(entradas, Mapping):
        return None
    entrada = entradas.get(empresa_id)
    if not isinstance(entrada, Mapping) or entrada.get('ubicacion_confirmada') is not True:
        return None
    nombre = entrada.get('zona_iana')
    if not isinstance(nombre, str) or '/' not in nombre:
        return None
    try:
        ZoneInfo(nombre)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return nombre


def fecha_caja_nueva(config, empresa_id, *, instante=None):
    """Hora local para DATETIME; sin configuracion conserva el NOW comercial.

    Se elimina el offset solo para guardar; la captura relee esa misma fecha
    y acredita su offset con la zona configurada. Horas ambiguas quedan sin
    fecha fiscal acreditada en completar_fecha_y_pago.
    """
    nombre = resolver_zona_caja(config, empresa_id)
    if nombre is None:
        return None
    instante = datetime.now(timezone.utc) if instante is None else instante
    if instante.utcoffset() is None:
        raise ValueError('Se requiere un instante con offset')
    return instante.astimezone(ZoneInfo(nombre)).replace(tzinfo=None, microsecond=0)
