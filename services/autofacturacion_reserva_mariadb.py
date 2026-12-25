"""TransaccionPortal para laboratorio sintético; sin wiring HTTP ni PAC.

El lector y los verificadores son dependencias de servidor. Este adaptador
deliberadamente exige identidad de laboratorio y no habilita producción.
"""
from contextlib import contextmanager
from copy import deepcopy
import json
import re

from services.autofacturacion_integracion import identidad
from services.autofacturacion_tokens_mariadb import AlmacenMariaDB
from services.caja_fiscal_integracion import preparar_factura_venta
from services.caja_fiscal_repository import FacturaVentaRepository


class TransaccionPortalMariaDB:
    def __init__(self, conectar, laboratorio, *, autorizar, leer, verificar_sat,
                 verificar_fiscal, usuario=7):
        self.almacen = AlmacenMariaDB(conectar, laboratorio)
        self.autorizar, self.leer = autorizar, leer
        self.verificar_sat, self.verificar_fiscal = verificar_sat, verificar_fiscal
        self.usuario = usuario

    @contextmanager
    def transaccion(self):
        with self.almacen._transaccion() as cursor:
            yield _Transaccion(self, cursor)


class _Transaccion:
    def __init__(self, owner, cursor):
        self.owner, self.cursor = owner, cursor
        self.identidad = self.clave = self.ticket = self.reserva = None

    def bloquear(self, empresa, folio):
        identidad(empresa, folio)
        if self.identidad is not None or self.owner.autorizar(empresa) is not True:
            raise ValueError('Contexto no autorizado')
        c = self.cursor
        # Mutex por empresa: serializa también claves ausentes entre tickets.
        c.execute('INSERT INTO af_portal_empresa VALUES (%s) '
                  'ON DUPLICATE KEY UPDATE empresa=VALUES(empresa)', (empresa,))
        c.execute('SELECT empresa FROM af_portal_empresa WHERE empresa=%s FOR UPDATE', (empresa,))
        c.fetchone()
        c.execute('INSERT INTO af_portal_ticket VALUES (%s,%s) '
                  'ON DUPLICATE KEY UPDATE folio=VALUES(folio)', (empresa, folio))
        c.execute('SELECT folio FROM af_portal_ticket WHERE empresa=%s AND folio=%s FOR UPDATE',
                  (empresa, folio))
        c.fetchone()
        self.identidad = empresa, folio

    def _exigir(self, empresa):
        if self.identidad is None or self.identidad[0] != empresa:
            raise ValueError('Bloqueo requerido')

    def recuperar(self, empresa, clave):
        self._exigir(empresa)
        if self.clave is not None or not isinstance(clave, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', clave):
            raise ValueError('Clave invalida')
        self.clave = clave
        self.cursor.execute('SELECT huella,folio FROM af_portal_solicitud '
                            'WHERE empresa=%s AND clave=%s FOR UPDATE', (empresa, clave))
        fila = self.cursor.fetchone()
        if fila is None:
            return None
        if bytes(fila[1]).decode('ascii') != self.identidad[1]:
            raise ValueError('Conflicto de ticket')
        return dict(huella=fila[0])

    def leer_ticket_bloqueado(self, empresa, folio):
        self._exigir(empresa)
        if (empresa, folio) != self.identidad:
            raise ValueError('Ticket distinto')
        # El callback debe bloquear estado/pago/evidencia en ESTE cursor.
        self.ticket = deepcopy(self.owner.leer(self.cursor, empresa, folio))
        return deepcopy(self.ticket)

    def reservar(self, empresa, ticket, receptor):
        self._exigir(empresa)
        if self.clave is None or self.reserva is not None or ticket != self.ticket:
            raise ValueError('Revalidacion requerida')
        datos = deepcopy(ticket['datos_fiscales'])
        datos['receptor'] = deepcopy(receptor)
        venta = ticket['venta_id']
        preparado = preparar_factura_venta(empresa, self.owner.usuario, venta,
            dict(id=venta, empresa_id=empresa, estado='pagada', cancelada=False),
            ticket['evidencia'], datos, autorizar=lambda *a: self.owner.autorizar(empresa),
            verificar_clasificacion_sat=self.owner.verificar_sat(self.cursor, ticket),
            verificar_datos_fiscales=self.owner.verificar_fiscal(self.cursor, ticket))
        if not preparado['ok']:
            raise ValueError('Preparacion fiscal rechazada')
        plan = preparado['plan']
        if plan['timbrado_habilitado'] or plan['uuid'] is not None:
            raise ValueError('Solo solicitud sintetica')
        self.reserva = FacturaVentaRepository(self.cursor).reservar_documento(plan, datos['emisor'])
        self.solicitud = json.dumps(plan['solicitud'], ensure_ascii=False)

    def recordar(self, empresa, clave, huella):
        self._exigir(empresa)
        if self.reserva is None or clave != self.clave or not re.fullmatch('[0-9a-f]{64}', huella):
            raise ValueError('Reserva requerida')
        self.cursor.execute('INSERT INTO af_portal_solicitud '
            '(empresa,folio,clave,huella,documento_id,solicitud,sintetica,resultado) '
            "VALUES (%s,%s,%s,%s,%s,%s,1,'RESERVADA_SIN_EMISION')",
            (empresa, self.identidad[1], clave, huella, self.reserva['documento_id'], self.solicitud))
