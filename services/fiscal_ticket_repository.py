"""Persistencia DB-API sobre una transacción externa abierta, sin commit.

Requiere autocommit desactivado y uq_ft_identidad del contrato 001.
El savepoint revierte TODO el intento (encabezado y partidas), sin deshacer
trabajo previo del llamador. Este conserva conexión, cursor y commit/rollback.
"""
from collections.abc import Mapping
from uuid import uuid4

from services.caja_fiscal_repository import ErrorRecuperacionFiscal, _es_duplicado


ENCABEZADO = tuple('empresa_id origen ticket_id sucursal_id fecha_operacion zona_horaria moneda subtotal descuento impuestos total forma_pago metodo_pago revision snapshot huella_snapshot'.split())
PARTIDA = tuple('empresa_id ticket_fiscal_id renglon detalle_origen_id producto descripcion claves_fiscales cantidad precio descuento base impuestos'.split())


class ConflictoTicketFiscal(ValueError):
    """La venta ya tiene un snapshot fiscal distinto; no sobrescribir."""


class FiscalTicketRepository:
    def __init__(self, transaccion, *, marcador='%s'):
        if marcador not in ('%s', '?'):
            raise ValueError('Marcador DB-API no admitido')
        self.cursor = (transaccion if callable(getattr(transaccion, 'execute', None))
                       else transaccion.cursor())
        self.marcador = marcador

    def _insertar(self, tabla, campos, fila):
        self.cursor.execute(
            'INSERT INTO ' + tabla + ' (' + ', '.join(campos) + ') VALUES (' +
            ', '.join([self.marcador] * len(campos)) + ')',
            tuple(fila[c] for c in campos))

    def registrar_si_ausente(self, plan):
        """Recibe exclusivamente el plan validado por fiscal_ticket_service.

        Devuelve id y creada. Errores SQL se propagan tras recuperar savepoint;
        si la recuperación falla, el propietario debe revertir la transacción.
        """
        h = plan['encabezado']
        nombre = 'ft_' + uuid4().hex
        c = self.cursor
        c.execute('SAVEPOINT ' + nombre)
        try:
            try:
                self._insertar('fiscal_ticket', ENCABEZADO, h)
            except Exception as error:
                if not _es_duplicado(error):
                    raise
                c.execute('ROLLBACK TO SAVEPOINT ' + nombre)
                c.execute('SELECT id, snapshot, huella_snapshot, sucursal_id FROM fiscal_ticket '
                          'WHERE empresa_id = ' + self.marcador + ' AND origen = ' +
                          self.marcador + ' AND ticket_id = ' + self.marcador +
                          ' FOR UPDATE', (h['empresa_id'], h['origen'], h['ticket_id']))
                fila = c.fetchone()
                if fila is None:
                    raise error
                ident, snapshot, huella, sucursal = ((fila[k] for k in ('id', 'snapshot', 'huella_snapshot', 'sucursal_id'))
                                           if isinstance(fila, Mapping) else fila)
                if (snapshot != h['snapshot'] or huella != h['huella_snapshot']
                        or sucursal != h['sucursal_id']):
                    raise ConflictoTicketFiscal('Venta con evidencia fiscal distinta')
                creada = False
            else:
                ident = c.lastrowid
                if type(ident) is not int or ident <= 0:
                    raise ValueError('Identificador fiscal no disponible')
                for partida in plan['partidas']:
                    self._insertar('fiscal_ticket_partida', PARTIDA,
                                   dict(partida, ticket_fiscal_id=ident))
                creada = True
            c.execute('RELEASE SAVEPOINT ' + nombre)
            return dict(ticket_fiscal_id=ident, creada=creada)
        except Exception as original:
            fallos = []
            for sql in ('ROLLBACK TO SAVEPOINT ', 'RELEASE SAVEPOINT '):
                try:
                    c.execute(sql + nombre)
                except Exception as fallo:
                    fallos.append(fallo)
            if fallos:
                raise ErrorRecuperacionFiscal(original, fallos) from original
            raise
