"""Autenticación aislada de referencia. Sin HTTP, BD, PAC ni transporte real.

Solo servidor puede provisionar vínculos y callbacks. Memoria de un proceso:
no publicar ni usar como backend comercial. Nunca acepta identidad administrativa.
"""
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_urlsafe
from threading import RLock
from time import monotonic
import hmac
import re

from services.autofacturacion_integracion import identidad
from services.autofacturacion_etapa9 import EntregaAutenticada


@dataclass(frozen=True)
class VinculoComprador:
    empresa: int
    folio: str
    comprador: str
    canal: str  # Referencia interna opaca; nunca dirección recibida del navegador.
    solicitud: str | None = None


def _huella(valor):
    # Acotar entradas antes de hash/comparación. No guardar secretos en claro.
    if type(valor) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{43}', valor):
        valor = ''
    return sha256(valor.encode()).hexdigest()


class AccesoCompradorLaboratorio:
    """Factor aleatorio de venta de 256 bits entregado por canal verificado.

    verificar_canal(vinculo) acredita, en servidor, que el destino pertenece al
    comprador de ESA venta. enviar(vinculo, secreto) es un transporte privado.
    Ambos deben confirmar True exacto. No se deduce titularidad de RFC/importe.
    Las acciones son callbacks internos: reciben el vínculo, nunca un comprador
    ni ticket seleccionados por el cliente. La evidencia fiscal sigue en 7/9.
    """
    def __init__(self, empresa, *, verificar_canal, enviar, acciones=None,
                 reloj=monotonic):
        identidad(empresa, 'laboratorio')
        self.empresa = empresa
        self._verificar, self._enviar = verificar_canal, enviar
        self._acciones = dict(acciones or {})
        if set(self._acciones) - {'consultar', 'facturar'}:
            raise ValueError('Accion no permitida')
        self._reloj, self._lock = reloj, RLock()
        self._vinculos, self._factores, self._sesiones = {}, {}, {}
        self._inicio, self._total, self._intentos = reloj(), 0, {}

    @staticmethod
    def _denegado():
        return dict(ok=False, codigo='VALIDACION_NO_DISPONIBLE',
                    timbrado_habilitado=False)

    def _limite(self, folio):
        ahora = self._reloj()
        if ahora - self._inicio >= 60:
            self._inicio, self._total, self._intentos = ahora, 0, {}
        self._total += 1
        if self._total > 100:
            return False
        clave = folio if type(folio) is str and len(folio) <= 100 else ''
        self._intentos[clave] = self._intentos.get(clave, 0) + 1
        return self._intentos[clave] <= 5

    def _entregar_factor(self, vinculo):
        if self._verificar(vinculo) is not True:
            raise ValueError('Canal no verificado')
        folio = vinculo.folio
        # Revocar ANTES del transporte: resultado incierto nunca permite reuso.
        self._factores.pop(folio, None)
        self._sesiones = {k: v for k, v in self._sesiones.items()
                          if v[0].folio != folio and v[1] > self._reloj()}
        secreto = token_urlsafe(32)
        if self._enviar(vinculo, secreto) is not True:
            raise ValueError('Entrega no confirmada')
        self._factores[folio] = (_huella(secreto), self._reloj() + 300)

    def _canal_vigente(self, vinculo):
        try:
            return self._verificar(vinculo) is True
        except Exception:
            return False

    def provisionar_privado(self, vinculo):
        """Puerto de servidor para cobro acreditado; jamás endpoint público.

        No crea ni modifica venta, contabilidad o evidencia fiscal. No admite
        reasignar un folio. Requiere origen confiable del vínculo de titularidad.
        """
        if type(vinculo) is not VinculoComprador:
            raise ValueError('Vinculo requerido')
        identidad(vinculo.empresa, vinculo.folio)
        if (vinculo.empresa != self.empresa
                or any(type(x) is not str or not 1 <= len(x) <= 100
                       for x in (vinculo.comprador, vinculo.canal))
                or (vinculo.solicitud is not None and
                    not re.fullmatch(r'[A-Za-z0-9_-]{43}', vinculo.solicitud))):
            raise ValueError('Vinculo invalido')
        with self._lock:
            if vinculo.folio in self._vinculos or len(self._vinculos) >= 1000:
                raise ValueError('Vinculo no disponible')
            self._entregar_factor(vinculo)
            self._vinculos[vinculo.folio] = vinculo

    def recuperar_acceso(self, folio):
        """Respuesta uniforme incluso ante ausencia, límite o fallo de entrega.

        Solo reenvía al canal previamente acreditado; no permite cambiarlo.
        HTTP futuro debe desacoplar entrega y normalizar tiempos/errores.
        """
        with self._lock:
            if self._limite(folio):
                vinculo = self._vinculos.get(folio) if type(folio) is str else None
                if vinculo is not None:
                    try:
                        self._entregar_factor(vinculo)
                    except Exception:
                        pass
        return dict(codigo='SI_PROCEDE_SE_ENVIARA_AL_CANAL_VERIFICADO',
                    timbrado_habilitado=False)

    def autenticar(self, folio, factor):
        with self._lock:
            if not self._limite(folio):
                return self._denegado()
            registro = self._factores.get(folio) if type(folio) is str else None
            esperada, vence = registro or ('0' * 64, 0)
            coincide = hmac.compare_digest(esperada, _huella(factor))
            if not coincide or vence <= self._reloj():
                return self._denegado()
            del self._factores[folio]
            if not self._canal_vigente(self._vinculos[folio]):
                return self._denegado()
            sesion = token_urlsafe(32)
            self._sesiones[_huella(sesion)] = (self._vinculos[folio], self._reloj() + 300)
            return dict(ok=True, sesion_comprador=sesion, timbrado_habilitado=False)

    def _consumir(self, folio, sesion):
        if not self._limite(folio):
            return None
        huella = _huella(sesion)
        r = self._sesiones.get(huella)
        if r is None or r[0].folio != folio or r[1] <= self._reloj():
            return None
        del self._sesiones[huella]
        return r[0]

    def ejecutar(self, folio, sesion, accion):
        """Una sola operación por sesión, incluso si falla el callback.

        El callback fiscal conserva validaciones/reservas/idempotencia previas.
        No se restaura una sesión ante resultado incierto.
        """
        with self._lock:
            vinculo = self._consumir(folio, sesion)
            if (vinculo is None or not self._canal_vigente(vinculo)
                    or type(accion) is not str or accion not in self._acciones):
                return self._denegado()
            try:
                resultado = self._acciones[accion](vinculo)
                return dict(ok=True, resultado=resultado, timbrado_habilitado=False)
            except Exception:
                return self._denegado()

    def entregar_etapa9(self, folio, sesion, conexion, *, recuperacion=False):
        """Puente privado: conexión exclusivamente de servidor, sin secretos HTTP.

        Conserva validación y autorizador de recuperación de etapa 7. La clave
        de solicitud procede del vínculo servidor, nunca de un POST.
        """
        with self._lock:
            v = self._consumir(folio, sesion)
            if (v is None or conexion.empresa != self.empresa
                    or (recuperacion and v.solicitud is None)):
                return self._denegado()
            clave = v.solicitud if recuperacion else None
            def autenticar(contexto, empresa, ticket, solicitud):
                return (contexto is v and empresa == v.empresa
                        and ticket == v.folio and solicitud == clave
                        and self._verificar(v) is True)
            def enviar(contexto, empresa, ticket, solicitud, secreto):
                return self._enviar(v, secreto)
            try:
                return EntregaAutenticada(conexion, autenticar, enviar).enviar(
                    v, folio, clave=clave)
            except Exception:
                return self._denegado()
