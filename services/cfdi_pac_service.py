"""Preparación PAC offline. Sin transporte ni credenciales.

El almacén de memoria es solo local. El repositorio durable requiere DDL y
autorización separados. Producción y proveedores reales siguen deshabilitados.
"""
from dataclasses import dataclass, field
import base64
from enum import Enum
from hashlib import sha256
from threading import RLock
from time import monotonic
from typing import Protocol
from uuid import UUID, uuid5, NAMESPACE_URL
import math

from services.cfdi_xml_service import generar_xml_cfdi
from services.cfdi_firma_service import firmar_cfdi, validar_xml_firmado


_VALIDACION_LOCK = RLock()

class Ambiente(str, Enum):
    PRUEBAS = 'pruebas'
    PRODUCCION = 'produccion'


class ErrorPAC(Exception):
    """Solo códigos locales; nunca mensajes crudos del proveedor."""


@dataclass(frozen=True)
class RespuestaPAC:
    uuid: str
    estado: str
    ambiente: Ambiente = Ambiente.PRUEBAS
    simulado: bool = True
    proveedor: str | None = None
    id_proveedor: str | None = None
    xml_timbrado: bytes | None = field(default=None, repr=False)


def datos_respuesta_pac(respuesta):
    """Representación mínima durable; no incluye respuestas crudas ni secretos."""
    if (type(respuesta) is not RespuestaPAC
            or respuesta.ambiente is not Ambiente.PRUEBAS
            or type(respuesta.simulado) is not bool
            or respuesta.estado != 'vigente'):
        raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
    validar_uuid(respuesta.uuid)
    if respuesta.proveedor is None and respuesta.id_proveedor is None:
        if not respuesta.simulado:
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
    elif (respuesta.proveedor != 'facturama'
          or type(respuesta.id_proveedor) is not str
          or not 1 <= len(respuesta.id_proveedor) <= 256
          or respuesta.id_proveedor != respuesta.id_proveedor.strip()
          or any(ord(c) < 32 for c in respuesta.id_proveedor)):
        raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
    datos = dict(uuid=respuesta.uuid, estado=respuesta.estado,
                ambiente=respuesta.ambiente.value, simulado=respuesta.simulado,
                proveedor=respuesta.proveedor, id_proveedor=respuesta.id_proveedor)
    if respuesta.xml_timbrado is not None:
        from services.cfdi_xml_timbrado import validar_xml_timbrado
        if respuesta.simulado or respuesta.proveedor != 'facturama':
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
        validar_xml_timbrado(respuesta.xml_timbrado, respuesta.uuid)
        datos['xml_base64'] = base64.b64encode(respuesta.xml_timbrado).decode('ascii')
    return datos


def reconstruir_respuesta_pac(datos):
    from services.cfdi_xml_timbrado import decodificar_xml
    # Compatibilidad con respuestas históricas exclusivamente simuladas.
    r = RespuestaPAC(datos['uuid'], datos['estado'],
                     Ambiente(datos.get('ambiente', 'pruebas')),
                     datos.get('simulado', True), datos.get('proveedor'),
                     datos.get('id_proveedor'),
                     decodificar_xml(datos['xml_base64']) if 'xml_base64' in datos else None)
    datos_respuesta_pac(r)
    return r


class ProveedorPAC(Protocol):
    ambiente: Ambiente
    simulado: bool

    def timbrar(self, xml: bytes, *, clave: str, timeout: float) -> RespuestaPAC: ...
    def consultar(self, uuid: str, *, timeout: float) -> RespuestaPAC: ...
    def cancelar(self, uuid: str, *, motivo: str, timeout: float) -> RespuestaPAC: ...


def validar_uuid(valor):
    try:
        if type(valor) is not str or str(UUID(valor)).upper() != valor:
            raise ValueError
        if UUID(valor).int == 0:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ErrorPAC('UUID_INVALIDO') from None
    return valor


class PACSimulado:
    """Recibos sintéticos: no genera XML timbrado ni sellos SAT."""
    ambiente = Ambiente.PRUEBAS
    simulado = True

    def __init__(self):
        self._estados = {}
        self._lock = RLock()

    def timbrar(self, xml, *, clave, timeout):
        identificador = str(uuid5(NAMESPACE_URL, 'CFDI-SIMULADO:' + clave)).upper()
        with self._lock:
            self._estados.setdefault(identificador, 'vigente')
            return self.consultar(identificador, timeout=timeout)

    def consultar(self, uuid, *, timeout):
        validar_uuid(uuid)
        with self._lock:
            return RespuestaPAC(uuid, self._estados.get(uuid, 'no_encontrado'))

    def cancelar(self, uuid, *, motivo, timeout):
        validar_uuid(uuid)
        if motivo not in ('02', '03', '04'):
            raise ErrorPAC('MOTIVO_NO_SOPORTADO')
        with self._lock:
            if uuid in self._estados:
                self._estados[uuid] = 'cancelado'
            return self.consultar(uuid, timeout=timeout)


@dataclass
class AlmacenIdempotenciaMemoria:
    # Guarda únicamente hashes y respuestas; no XML ni secretos.
    intentos: dict = field(default_factory=dict, repr=False)
    lock: object = field(default_factory=RLock, repr=False)


def emitir_con_reserva(almacen, empresa_id, documento_id, identidad, huella, emitir):
    """Reserva durable existente: ningún error concede derecho a reenviar."""
    if any(type(v) is not int or v <= 0 for v in (empresa_id, documento_id)):
        raise ErrorPAC('DOCUMENTO_INVALIDO')
    reserva = almacen.reservar(empresa_id, documento_id, identidad, huella)
    if not reserva['nueva']:
        if reserva['respuesta'] is None:
            raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
        return reserva['respuesta']
    codigo = None
    try:
        r = emitir()
    except Exception as error:
        codigo = str(error) if isinstance(error, ErrorPAC) else 'PAC_ERROR_RESULTADO_INCIERTO'
    if codigo:
        almacen.marcar_incierto(empresa_id, reserva['id'], codigo)
        raise ErrorPAC(codigo)
    almacen.confirmar(empresa_id, reserva['id'], r)
    return r


class ServicioPAC:
    def __init__(self, proveedor: ProveedorPAC, almacen, *,
                 ambiente=Ambiente.PRUEBAS, timeout=10.0):
        if (ambiente is not Ambiente.PRUEBAS
                or proveedor.ambiente is not ambiente or proveedor.simulado is not True):
            raise ErrorPAC('PRODUCCION_O_PAC_REAL_DESHABILITADO')
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ErrorPAC('TIMEOUT_INVALIDO')
        self.proveedor, self.almacen, self.timeout = proveedor, almacen, timeout

    def _llamar(self, operacion, estados, esperado=None, **kwargs):
        codigo = None
        inicio = monotonic()
        try:
            r = operacion(timeout=self.timeout, **kwargs)
        except TimeoutError:
            codigo = 'PAC_TIMEOUT_RESULTADO_INCIERTO'
        except Exception:
            codigo = 'PAC_ERROR_RESULTADO_INCIERTO'
        # Fuera del except para no conservar mensajes sensibles como contexto.
        if codigo:
            raise ErrorPAC(codigo)
        if monotonic() - inicio > self.timeout:
            raise ErrorPAC('PAC_TIMEOUT_RESULTADO_INCIERTO')
        if (type(r) is not RespuestaPAC or r.ambiente is not Ambiente.PRUEBAS
                or r.simulado is not True or r.estado not in estados):
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
        validar_uuid(r.uuid)
        if esperado is not None and r.uuid != esperado:
            raise ErrorPAC('UUID_NO_CORRESPONDE')
        return r

    def timbrar(self, xml, *, empresa_id, clave, documento_id=None):
        if type(empresa_id) is not int or empresa_id <= 0 or type(clave) is not str or not 1 <= len(clave) <= 128:
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        if type(xml) is not bytes:
            raise ErrorPAC('XML_INVALIDO')
        codigo = None
        try:
            # El resolvedor XSD local existente requiere acceso serializado.
            with _VALIDACION_LOCK:
                validar_xml_firmado(xml)
        except Exception:
            codigo = 'XML_FIRMADO_INVALIDO'
        if codigo:
            raise ErrorPAC(codigo)
        huella = sha256(xml).hexdigest()
        identidad = sha256(f'{empresa_id}:{clave}'.encode()).hexdigest()
        # El índice por contenido impide duplicar el mismo XML con otra clave.
        contenido = (empresa_id, huella)
        if hasattr(self.almacen, 'reservar'):
            return self._timbrar_persistente(xml, empresa_id, documento_id, identidad, huella)
        with self.almacen.lock:
            previo = self.almacen.intentos.get(identidad)
            if previo is not None and previo[0] != contenido:
                raise ErrorPAC('CLAVE_IDEMPOTENCIA_CONFLICTO')
            registro = previo or self.almacen.intentos.get(contenido)
            if registro is not None:
                self.almacen.intentos[identidad] = registro
                if registro[1] is None:
                    raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
                return registro[1]
            registro = [contenido, None]
            self.almacen.intentos[identidad] = registro
            self.almacen.intentos[contenido] = registro
        r = self._llamar(self.proveedor.timbrar, {'vigente'}, xml=xml,
                         clave=sha256(f'{empresa_id}:{huella}'.encode()).hexdigest())
        with self.almacen.lock:
            registro[1] = r
        return r

    def _timbrar_persistente(self, xml, empresa_id, documento_id, identidad, huella):
        r = emitir_con_reserva(self.almacen, empresa_id, documento_id, identidad,
            huella, lambda: self._llamar(self.proveedor.timbrar, {'vigente'}, xml=xml,
                clave=sha256(f'{empresa_id}:{huella}'.encode()).hexdigest()))
        # También protege la lectura de reservas preparadas para otro proveedor.
        if (type(r) is not RespuestaPAC or r.simulado is not True
                or r.ambiente is not Ambiente.PRUEBAS):
            raise ErrorPAC('PRODUCCION_O_PAC_REAL_DESHABILITADO')
        return r

    def conciliar(self, *, empresa_id, solicitud_id, uuid):
        """Consulta explícita por UUID obtenido de evidencia externa confiable.

        Sin UUID no se inventa un resultado ni se vuelve a timbrar.
        El operador debe verificar su asociación con la solicitud antes de invocar.
        """
        if any(type(v) is not int or v <= 0 for v in (empresa_id, solicitud_id)):
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        self.almacen.verificar_conciliable(empresa_id, solicitud_id)
        r = self.consultar(uuid)
        if r.estado != 'vigente':
            raise ErrorPAC('CONCILIACION_SIN_CONFIRMACION')
        self.almacen.confirmar(empresa_id, solicitud_id, r)
        return r

    def consultar(self, uuid):
        validar_uuid(uuid)
        return self._llamar(self.proveedor.consultar,
                            {'vigente', 'cancelado', 'no_encontrado'}, uuid, uuid=uuid)

    def cancelar(self, uuid, *, motivo):
        validar_uuid(uuid)
        if motivo not in ('02', '03', '04'):
            raise ErrorPAC('MOTIVO_NO_SOPORTADO')
        return self._llamar(self.proveedor.cancelar, {'cancelado', 'no_encontrado'},
                            uuid, uuid=uuid, motivo=motivo)


def preparar_y_timbrar(servicio, evidencia, empresa_id, datos_fiscales, *,
                       verificar_datos_fiscales, certificado_der, instante,
                       proveedor_csd, adaptador, clave, documento_id=None):
    """Reutiliza XML y firma (que genera/verifica la cadena original existente)."""
    borrador = generar_xml_cfdi(evidencia, empresa_id, datos_fiscales,
        verificar_datos_fiscales=verificar_datos_fiscales)
    if not borrador['ok']:
        raise ErrorPAC('BORRADOR_INVALIDO')
    firmado = firmar_cfdi(borrador['xml'], certificado_der, instante,
                         proveedor_csd=proveedor_csd, adaptador=adaptador)
    return servicio.timbrar(firmado['xml_firmado'], empresa_id=empresa_id, clave=clave,
                           documento_id=documento_id)
