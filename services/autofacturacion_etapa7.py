"""Etapa 7 inerte: lector ERP y composición; sin rutas ni conexiones al importar."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
import re
from secrets import token_urlsafe

from services.autofacturacion_integracion import AdaptadorTickets, elegible, identidad
from services.autofacturacion_etapa5 import PortalReservaPreparada
from services.autofacturacion_reserva_mariadb import TransaccionPortalMariaDB
from services.caja_fiscal_integracion import PlanEvidencia
from services.caja_fiscal_repository import CAMPOS
from services.fiscal_ticket_service import preparar_ticket_desde_evidencia


class LectorTicketsERP:
    """Callbacks exclusivamente de servidor, nunca de una petición.

    resolver(cursor, empresa, folio) devuelve candidatos (venta_id, sucursal_id)
    y bloquea el mapeo inequívoco del folio visible. plazo(cursor, encabezado)
    evalúa vencimiento con reloj SQL y política aprobada. fiscales recibe
    cursor/empresa/sucursal y entrega datos fiscales confiables, sin receptor
    ajeno. No se abre conexión, confirma ni escribe desde este lector.
    """
    def __init__(self, *, autorizar, resolver, plazo, fiscales, expediente_fiscal=None):
        self.autorizar, self.resolver = autorizar, resolver
        self.plazo, self.fiscales = plazo, fiscales
        self.expediente_fiscal = expediente_fiscal

    def __call__(self, cursor, empresa, folio):
        identidad(empresa, folio)
        if self.autorizar(empresa) is not True:
            raise ValueError('Validacion no disponible')
        candidatos = list(self.resolver(cursor, empresa, folio))
        if len(candidatos) != 1:
            raise ValueError('Validacion no disponible')
        venta, sucursal = candidatos[0]
        if any(type(v) is not int or v <= 0 for v in (venta, sucursal)):
            raise ValueError('Identidad no verificable')
        cursor.execute('SELECT id,total,cancelada,fecha FROM caja_ventas '
                       'WHERE empresa_id=%s AND id=%s FOR UPDATE', (empresa, venta))
        cobro = cursor.fetchone()
        if cobro is None or cobro[0] != venta or cobro[2] != 0:
            raise ValueError('Validacion no disponible')
        cursor.execute('SELECT ' + ', '.join(CAMPOS) + ' FROM fiscal_caja_evidencia '
                       "WHERE empresa_id=%s AND origen='caja_sys' AND venta_id=%s FOR UPDATE",
                       (empresa, venta))
        fila = cursor.fetchone()
        if fila is None:
            raise ValueError('Validacion no disponible')
        evidencia = PlanEvidencia(*fila)
        if evidencia.clave != (empresa, 'caja_sys', venta):
            raise ValueError('Identidad fiscal distinta')
        preparado = preparar_ticket_desde_evidencia(evidencia, empresa)
        if not preparado['ok']:
            raise ValueError('Evidencia invalida')
        h = preparado['plan']['encabezado']
        if (h['ticket_id'] != venta or h['sucursal_id'] != sucursal
                or h['total'] != Decimal(str(cobro[1])) or h['fecha_operacion'] != cobro[3]
                or self.plazo(cursor, deepcopy(h)) is not True):
            raise ValueError('Validacion no disponible')
        cursor.execute("SELECT id FROM fiscal_ticket WHERE empresa_id=%s AND origen='caja_sys' "
                       'AND ticket_id=%s FOR UPDATE', (empresa, venta))
        ticket = cursor.fetchone()
        if ticket is not None:
            for tabla in ('fiscal_ticket_ocupacion', 'fiscal_documento_ticket'):
                cursor.execute('SELECT documento_id FROM ' + tabla +
                               ' WHERE empresa_id=%s AND ticket_fiscal_id=%s FOR UPDATE',
                               (empresa, ticket[0]))
                if cursor.fetchone() is not None:
                    raise ValueError('Validacion no disponible')
        datos = deepcopy(self.fiscales(cursor, empresa, sucursal))
        ticket = dict(empresa_id=empresa, folio=folio, venta_id=venta, pagada=True,
                    cancelada=False, ocupada=False, facturada=False, en_plazo=True,
                    revision=sha256(json.dumps([empresa, folio, venta, sucursal,
                        evidencia.huella_sha256], separators=(',', ':')).encode()).hexdigest(),
                    evidencia=evidencia, datos_fiscales=datos)
        if self.expediente_fiscal is not None:
            ticket['expediente_fiscal'] = deepcopy(self.expediente_fiscal(cursor, empresa, sucursal))
        return ticket


class ConexionPortalEtapa7:
    """Reutiliza 5/6B sin modificarlas; conserva barrera exclusiva de laboratorio.

    Consultas de emisión y ambas lecturas de solicitar usan transacciones del
    adaptador 6B. Dentro de solicitar comparten exactamente cursor y bloqueos.
    La fábrica de conexión debe seguir acreditando un laboratorio NUEVO.
    """
    def __init__(self, *, empresa, conectar, laboratorio, lector, almacen,
                 verificar_sat, verificar_fiscal, autorizar_recuperacion):
        identidad(empresa, 'contexto')
        self.empresa, self.almacen = empresa, almacen
        self.autorizar_recuperacion = autorizar_recuperacion
        self.erp = TransaccionPortalMariaDB(conectar, laboratorio,
            autorizar=lector.autorizar, leer=lector,
            verificar_sat=verificar_sat, verificar_fiscal=verificar_fiscal)
        self.actual = ContextVar('transaccion_portal_etapa7', default=None)
        self.portal = PortalReservaPreparada(empresa, AdaptadorTickets(self),
                                             almacen, self.transaccion)

    @contextmanager
    def transaccion(self):
        with self.erp.transaccion() as tx:
            token = self.actual.set(tx)
            try:
                yield tx
            finally:
                self.actual.reset(token)

    def consultar(self, empresa, folio):
        identidad(empresa, folio)
        if empresa != self.empresa:
            raise ValueError('Contexto distinto')
        tx = self.actual.get()
        if tx is not None:
            return tx.leer_ticket_bloqueado(empresa, folio)
        with self.transaccion() as tx:
            tx.bloquear(empresa, folio)
            return tx.leer_ticket_bloqueado(empresa, folio)

    @staticmethod
    def _ambito(folio, clave):
        if type(clave) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{43}', clave):
            raise ValueError('Credencial invalida')
        return 'rec_' + sha256(json.dumps([folio, clave]).encode()).hexdigest()

    def emitir_recuperacion_confiable(self, folio, clave):
        """Solo canal autenticado: callback verifica dueño, empresa y solicitud.

        Nunca exponer como emisión pública por conocimiento de folio/clave.
        Secreto aleatorio entregado confidencialmente; solo se persiste huella.
        """
        identidad(self.empresa, folio)
        ambito = self._ambito(folio, clave)
        if self.autorizar_recuperacion(self.empresa, folio, clave) is not True:
            raise ValueError('Validacion no disponible')
        with self.transaccion() as tx:
            tx.bloquear(self.empresa, folio)
            if tx.recuperar(self.empresa, clave) is None:
                raise ValueError('Validacion no disponible')
        secreto = token_urlsafe(32)
        self.almacen.emitir(sha256(secreto.encode()).hexdigest(), self.empresa, ambito, 300)
        return secreto

    def recuperar(self, folio, clave, credencial):
        cerrado = dict(ok=False, codigo='VALIDACION_NO_DISPONIBLE',
                       solicitud_registrada=False, timbrado_habilitado=False)
        try:
            identidad(self.empresa, folio)
            ambito = self._ambito(folio, clave)
            if type(credencial) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{43}', credencial):
                credencial = ''
            if not self.almacen.autorizar(sha256(credencial.encode()).hexdigest(),
                                        self.empresa, ambito):
                return cerrado
            with self.transaccion() as tx:
                tx.bloquear(self.empresa, folio)
                if tx.recuperar(self.empresa, clave) is None:
                    return cerrado
            return dict(ok=True, codigo='RESERVADA_SIN_EMISION',
                        solicitud_registrada=True, timbrado_habilitado=False)
        except Exception:
            return cerrado
