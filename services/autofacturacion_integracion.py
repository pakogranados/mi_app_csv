"""Puertos aislados de etapa 3. No SQL, rutas, registro ni transporte externo."""
from copy import deepcopy
from hashlib import sha256
from secrets import token_urlsafe
from threading import Lock
from time import time
from typing import Protocol
import re

from services.autofacturacion_portal import PortalOffline


def identidad(empresa, folio):
    if (type(empresa) is not int or empresa <= 0 or type(folio) is not str
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', folio)):
        raise ValueError('Validacion no disponible')


def elegible(ticket, empresa, folio):
    return (type(ticket) is dict and ticket.get('empresa_id') == empresa
            and type(ticket.get('empresa_id')) is int
            and ticket.get('folio') == folio
            and all(ticket.get(k) is v for k, v in
                    (('pagada', True), ('cancelada', False), ('ocupada', False),
                     ('facturada', False), ('en_plazo', True))))


class LectorERP(Protocol):
    def consultar(self, empresa: int, folio: str) -> dict | None:
        """Lectura confiable inequívoca por empresa/folio; nunca por ID supuesto."""
        ...


class AdaptadorTickets:
    """Inyectar lector autorizado. No abre conexiones ni conoce el esquema ERP."""
    def __init__(self, lector: LectorERP):
        self.lector = lector

    def consultar(self, empresa, folio):
        identidad(empresa, folio)
        ticket = deepcopy(self.lector.consultar(empresa, folio))
        if not elegible(ticket, empresa, folio):
            raise ValueError('Validacion no disponible')
        return ticket


class AlmacenCompartido(Protocol):
    """Backend futuro: operaciones linealizables entre procesos y reloj propio.

    No eviction de registros vigentes. Errores deben propagarse, sin fallback.
    emitir impone capacidad por empresa y unicidad de huella sin sobrescritura.
    autorizar cuenta TODOS los intentos (100/empresa, 5/folio por 60 segundos)
    y consume solo coincidencia vigente, en una unica operacion atomica.
    El backend calcula expiracion y ventanas; ningun reloj cliente es confiable.
    """
    def emitir(self, huella: str, empresa: int, folio: str, vigencia: int) -> None: ...
    def autorizar(self, huella: str, empresa: int, folio: str) -> bool: ...


class AlmacenMemoriaReferencia:
    """Doble de contrato para pruebas; compartir objeto NO ofrece multiproceso."""
    def __init__(self, *, reloj=time):
        self.reloj = reloj
        self.lock = Lock()
        self.tokens = {}
        self.intentos = {}

    def emitir(self, huella, empresa, folio, vigencia):
        identidad(empresa, folio)
        if type(vigencia) is not int or not 1 <= vigencia <= 900:
            raise ValueError('Vigencia invalida')
        with self.lock:
            ahora = self.reloj()
            self.tokens = {k: v for k, v in self.tokens.items() if v[2] > ahora}
            if huella in self.tokens or sum(v[0] == empresa for v in self.tokens.values()) >= 1000:
                raise ValueError('Credencial no disponible')
            self.tokens[huella] = (empresa, folio, ahora + vigencia)

    def autorizar(self, huella, empresa, folio):
        identidad(empresa, folio)
        with self.lock:
            ahora = self.reloj()
            self.intentos = {k: v for k, v in self.intentos.items() if v[0] + 60 > ahora}
            inicio, total, folios = self.intentos.get(empresa, (ahora, 0, {}))
            total += 1
            # Acotar memoria aunque el atacante cambie continuamente el folio.
            if total <= 100:
                folios[folio] = folios.get(folio, 0) + 1
            self.intentos[empresa] = (inicio, total, folios)
            if total > 100 or folios.get(folio, 0) > 5:
                return False
            registro = self.tokens.get(huella)
            if not registro or registro[:2] != (empresa, folio):
                return False
            del self.tokens[huella]
            return registro[2] > ahora


class ReservaERP(Protocol):
    def leer_ticket_bloqueado(self, empresa: int, folio: str) -> dict:
        """Transaccion existente: bloquear venta/pago/ocupacion y mantener bloqueo
        hasta reservar con idempotencia y commit o rollback del llamador.
        Debe incluir estado, plazo, revision y evidencia fiscal vigente.
        """
        ...


def revalidar_antes_de_reserva(transaccion: ReservaERP, empresa, folio, revision):
    """Precondicion interna, nunca autorizacion reutilizable fuera de transaccion.

    No registra. El integrador futuro debe ejecutar aqui tambien la revision
    fiscal con el receptor validado y reservar bajo los mismos bloqueos.
    """
    identidad(empresa, folio)
    ticket = deepcopy(transaccion.leer_ticket_bloqueado(empresa, folio))
    if (not elegible(ticket, empresa, folio) or type(revision) is not str
            or not revision or ticket.get('revision') != revision):
        raise ValueError('Validacion no disponible')
    return ticket


class PortalIntegracion:
    def __init__(self, empresa, tickets: AdaptadorTickets, almacen: AlmacenCompartido):
        identidad(empresa, 'validacion')
        self.empresa, self.tickets, self.almacen = empresa, tickets, almacen

    def emitir_para_entrega_confiable(self, folio, *, vigencia=300):
        """Solo ERP autenticado al entregar ticket; devolver secreto al canal
        confidencial existente. Nunca publicar emision por conocimiento de folio.
        Fallo de entrega: no renovar automaticamente ni registrar el secreto.
        """
        identidad(self.empresa, folio)
        if type(vigencia) is not int or not 1 <= vigencia <= 900:
            raise ValueError('Vigencia invalida')
        self.tickets.consultar(self.empresa, folio)
        token = token_urlsafe(32)
        self.almacen.emitir(sha256(token.encode()).hexdigest(), self.empresa, folio, vigencia)
        return token

    def revisar(self, entrada):
        cerrado = dict(ok=False, codigo='VALIDACION_NO_DISPONIBLE',
                       solicitud_registrada=False, timbrado_habilitado=False)
        try:
            folio = entrada.get('folio', '') if type(entrada) is dict else ''
            # Entradas malformadas tambien cuentan en la misma ventana global.
            clave = folio if type(folio) is str and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', folio) else '_invalido'
            token = entrada.get('token_posesion', '') if type(entrada) is dict else ''
            token = token if type(token) is str and re.fullmatch(r'[A-Za-z0-9_-]{43}', token) else ''
            if not self.almacen.autorizar(sha256(token.encode()).hexdigest(), self.empresa, clave):
                return cerrado
            ticket = self.tickets.consultar(self.empresa, folio)
            # Instancia privada por intento: reutiliza integramente motor y esquema
            # de etapa 2 sin snapshots compartidos entre peticiones concurrentes.
            revision = PortalOffline(self.empresa, {folio: ticket})
            datos = dict(entrada)
            datos['token_posesion'] = revision.emitir_token_posesion(folio)
            return revision.revisar(datos)
        except Exception:
            # Sin fallback a snapshot, logs de secretos o detalle publico del ERP.
            return cerrado
