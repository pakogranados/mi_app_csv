"""Composición inerte del portal. Sin SQL, rutas, conexiones ni transporte PAC."""
from copy import deepcopy
from hashlib import sha256
import json
import re
from typing import Protocol

from services.autofacturacion_integracion import (
    AdaptadorTickets, PortalIntegracion, identidad, revalidar_antes_de_reserva,
)
from services.autofacturacion_portal import CAMPOS_RECEPTOR, PortalOffline
from services.autofacturacion_tokens_mariadb import AlmacenMariaDB


class LectorTicketsAutorizado:
    """Callbacks de servidor; consulta solo tras permiso explícito por empresa.

    buscar recibe empresa/folio y devuelve candidatos del contrato de etapa 3.
    Debe resolver folio visible y sucursal sin asumir que folio es venta_id.
    No se exponen candidatos ni datos fiscales en respuestas públicas.
    """
    def __init__(self, *, autorizar, buscar):
        self.autorizar, self.buscar = autorizar, buscar

    def consultar(self, empresa, folio):
        identidad(empresa, folio)
        if self.autorizar(empresa) is not True:
            raise ValueError('Validacion no disponible')
        filas = list(self.buscar(empresa, folio))
        if len(filas) != 1:
            raise ValueError('Validacion no disponible')
        return deepcopy(filas[0])


class TransaccionPortal(Protocol):
    """Implementación ERP pendiente, nunca aceptar una implementación del POST.

    bloquear revalida permisos del contexto servidor, también para reintentos.
    Bloquear empresa/folio antes de buscar idempotencia, incluso si no existe.
    Mantener bloqueos de venta/pago/evidencia/ocupación hasta commit.
    recuperar bloquea además (empresa, clave), incluso si está ausente.
    Clave única (empresa, clave); guardar huella y resultado junto a reserva.
    reservar usa preparar_factura_venta + FacturaVentaRepository con el MISMO
    cursor, permisos y verificadores SAT de servidor. No commit interno/PAC.
    El context manager revierte todo ante excepción y confirma al salir.
    """
    def bloquear(self, empresa: int, folio: str) -> None: ...
    def recuperar(self, empresa: int, clave: str) -> dict | None: ...
    def leer_ticket_bloqueado(self, empresa: int, folio: str) -> dict: ...
    def reservar(self, empresa: int, ticket: dict, receptor: dict) -> None: ...
    def recordar(self, empresa: int, clave: str, huella: str) -> None: ...


class PortalReservaPreparada:
    def __init__(self, empresa, tickets, almacen, transaccion):
        self.revision = PortalIntegracion(empresa, tickets, almacen)
        self.transaccion = transaccion

    def solicitar(self, entrada, clave):
        """Consume token aun ante fallo. Reintento exige credencial nueva.

        Misma clave/cuerpo devuelve éxito previo sin nueva reserva. No devuelve
        IDs, XML ni receptor. Commit incierto: conciliar, nunca renovar secreto
        automáticamente. No se restaura el token por rollback del ERP.
        """
        cerrado = dict(ok=False, codigo='VALIDACION_NO_DISPONIBLE',
                       solicitud_registrada=False, timbrado_habilitado=False)
        try:
            if type(clave) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{43}', clave):
                return cerrado
            entrada = deepcopy(entrada)
            if type(entrada) is not dict:
                return cerrado
            empresa, folio = self.revision.empresa, entrada['folio']
            identidad(empresa, folio)
            token = entrada.get('token_posesion', '')
            if type(token) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
                token = ''
            if not self.revision.almacen.autorizar(sha256(token.encode()).hexdigest(), empresa, folio):
                return cerrado
            if (set(entrada) != {'folio', 'token_posesion', *CAMPOS_RECEPTOR}
                    or any(type(v) is not str or not 0 < len(v) <= 254
                           or v != v.strip() for v in entrada.values())):
                return cerrado
            receptor = {k: entrada[k] for k in CAMPOS_RECEPTOR}
            huella = sha256(json.dumps([empresa, folio, receptor], sort_keys=True,
                                      ensure_ascii=False).encode()).hexdigest()
            with self.transaccion() as tx:
                tx.bloquear(empresa, folio)
                previo = tx.recuperar(empresa, clave)
                if previo is not None:
                    if previo != dict(huella=huella):
                        raise ValueError('Conflicto')
                else:
                    actual = self.revision.tickets.consultar(empresa, folio)
                    ticket = revalidar_antes_de_reserva(tx, empresa, folio, actual['revision'])
                    motor = PortalOffline(empresa, {folio: ticket})
                    datos = dict(entrada, token_posesion=motor.emitir_token_posesion(folio))
                    if not motor.revisar(datos)['ok']:
                        raise ValueError('Validacion no disponible')
                    tx.reservar(empresa, ticket, receptor)
                    tx.recordar(empresa, clave, huella)
            return dict(ok=True, codigo='RESERVADA_SIN_EMISION',
                        solicitud_registrada=True, timbrado_habilitado=False)
        except Exception:
            return cerrado


def preparar_portal_laboratorio(*, empresa, lector, conectar_tokens, laboratorio,
                               transaccion):
    """Solo inyección: no abre conexión. Conserva barrera de laboratorio 4B."""
    return PortalReservaPreparada(empresa, AdaptadorTickets(lector),
                                 AlmacenMariaDB(conectar_tokens, laboratorio), transaccion)
