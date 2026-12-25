"""Puerto fiscal DB-API para una transaccion externa ya abierta.

No conecta ni controla la transaccion global. El llamador debe desactivar
autocommit y mantener vigente la transaccion; tambien conserva la propiedad
del cursor (incluido el obtenido mediante conexion.cursor()). No compartir
una misma conexion/cursor entre hilos. Exito no significa commit.
"""

from collections.abc import Mapping
from uuid import uuid4

from services.caja_fiscal_integracion import PlanEvidencia


CAMPOS = (
    'empresa_id', 'origen', 'venta_id', 'evidencia_json', 'huella_sha256',
    'version_contrato', 'estado_validacion', 'errores', 'fecha_captura',
    'actor', 'correlacion',
)


class ErrorRecuperacionFiscal(RuntimeError):
    """No se pudo recuperar/liberar el savepoint: no continuar como exito.

    La transaccion requiere decision del propietario; nunca se revierte aqui.
    Conserva tanto el fallo original como los fallos de recuperacion.
    """

    def __init__(self, original, fallos):
        super().__init__('Fallo al recuperar/liberar el savepoint fiscal')
        self.original = original
        self.fallos = tuple(fallos)


def _es_duplicado(error):
    # Codigo MariaDB/MySQL; no inferir duplicados por texto ni por SQLSTATE
    # 23000, que tambien incluye otras violaciones de integridad.
    codigo = getattr(error, 'errno', None)
    if codigo is None and error.args:
        codigo = error.args[0]
    return codigo == 1062


class CajaFiscalRepository:
    """Implementa TransaccionEvidencia con INSERT y lectura de duplicados.

    Acepta cursor DB-API o conexion externa. Marcador %s por defecto; usar ?
    para un controlador qmark. No detecta ni cambia autocommit/aislamiento.
    """

    def __init__(self, transaccion, *, marcador='%s'):
        if marcador not in ('%s', '?'):
            raise ValueError('Marcador DB-API no admitido')
        self.cursor = (transaccion if callable(getattr(transaccion, 'execute', None))
                       else transaccion.cursor())
        self.insertar = (
            'INSERT INTO fiscal_caja_evidencia (' + ', '.join(CAMPOS) +
            ') VALUES (' + ', '.join([marcador] * len(CAMPOS)) + ')')
        self.consultar = (
            'SELECT ' + ', '.join(CAMPOS) + ' FROM fiscal_caja_evidencia '
            'WHERE empresa_id = ' + marcador + ' AND origen = ' + marcador +
            ' AND venta_id = ' + marcador + ' FOR UPDATE')

    def registrar_si_ausente(self, plan: PlanEvidencia) -> PlanEvidencia | None:
        if not isinstance(plan, PlanEvidencia):
            raise TypeError('Se requiere PlanEvidencia')
        cursor = self.cursor
        # Identificador interno, no derivado de entradas del usuario.
        nombre = 'fce_' + uuid4().hex
        cursor.execute('SAVEPOINT ' + nombre)
        try:
            try:
                cursor.execute(self.insertar, tuple(getattr(plan, c) for c in CAMPOS))
            except Exception as error:
                if not _es_duplicado(error):
                    raise
                # Deshacer solo este intento; lectura actual incluso en
                # REPEATABLE READ, tras esperar al ganador de la unicidad.
                cursor.execute('ROLLBACK TO SAVEPOINT ' + nombre)
                cursor.execute(self.consultar, plan.clave)
                fila = cursor.fetchone()
                if fila is None:
                    raise error
                existente = (PlanEvidencia(**{c: fila[c] for c in CAMPOS})
                             if isinstance(fila, Mapping) else PlanEvidencia(*fila))
                if existente.clave != plan.clave:
                    raise ValueError('Identidad fiscal recuperada distinta')
            else:
                existente = None
            cursor.execute('RELEASE SAVEPOINT ' + nombre)
            return existente
        except Exception as original:
            fallos = []
            for sql in ('ROLLBACK TO SAVEPOINT ', 'RELEASE SAVEPOINT '):
                try:
                    cursor.execute(sql + nombre)
                except Exception as fallo:
                    fallos.append(fallo)
            if fallos:
                raise ErrorRecuperacionFiscal(original, fallos) from original
            raise


class FacturaVentaRepository:
    """Reserva sobre cursor de transaccion externa, nunca desde datos del POST.

    El servicio debe bloquear venta/evidencia y validar permisos/SAT antes de
    entregar el plan. Requiere 001/002, InnoDB y autocommit=False.
    El propietario revierte la transaccion completa ante cualquier excepcion.
    """

    def __init__(self, cursor):
        self.cursor = cursor

    def reservar_documento(self, plan, emisor):
        import json
        from hashlib import sha256
        from services.fiscal_ticket_repository import FiscalTicketRepository
        from services.cfdi_pac_service import ErrorPAC
        c = self.cursor
        empresa = plan['empresa_id']
        sucursal = plan['ticket']['encabezado'].get('sucursal_id')
        if type(sucursal) is not int or sucursal <= 0:
            raise ErrorPAC('SUCURSAL_NO_VERIFICABLE')
        ticket = FiscalTicketRepository(c).registrar_si_ausente(plan['ticket'])
        tid = ticket['ticket_fiscal_id']
        c.execute('SELECT documento_id FROM fiscal_ticket_ocupacion '
                  'WHERE empresa_id=%s AND ticket_fiscal_id=%s FOR UPDATE', (empresa, tid))
        if c.fetchone() is not None:
            raise ErrorPAC('VENTA_YA_FACTURADA_O_RESERVADA')
        # Tambien rechazar un vinculo historico: nunca refacturar por liberar ocupacion.
        c.execute('SELECT documento_id FROM fiscal_documento_ticket '
                  'WHERE empresa_id=%s AND ticket_fiscal_id=%s FOR UPDATE', (empresa, tid))
        if c.fetchone() is not None:
            raise ErrorPAC('VENTA_YA_FACTURADA_O_RESERVADA')
        h = plan['ticket']['encabezado']
        xml = plan['xml_original']
        campos = ('moneda', 'subtotal', 'descuento', 'impuestos', 'total')
        c.execute("INSERT INTO fiscal_documento (empresa_id, modalidad, "
                  "moneda, subtotal, descuento, impuestos, total, emisor, receptor, xml, hash_xml) "
                  "VALUES (%s,'individual',%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (empresa, *(h[k] for k in campos), json.dumps(emisor),
                   json.dumps(plan['receptor']), xml, sha256(xml).hexdigest()))
        documento = c.lastrowid
        if type(documento) is not int or documento <= 0:
            raise ValueError('DOCUMENTO_INVALIDO')
        c.execute('INSERT INTO fiscal_documento_ticket '
                  '(empresa_id, documento_id, ticket_fiscal_id, importe_integrado, fecha) '
                  'VALUES (%s,%s,%s,%s,UTC_TIMESTAMP(6))',
                  (empresa, documento, tid, h['total']))
        # La PK (empresa,ticket) es la ultima defensa ante concurrencia.
        c.execute('INSERT INTO fiscal_ticket_ocupacion '
                  '(empresa_id, ticket_fiscal_id, documento_id, fecha) '
                  'VALUES (%s,%s,%s,UTC_TIMESTAMP(6))', (empresa, tid, documento))
        return dict(documento_id=documento, ticket_fiscal_id=tid,
                    estado='reservada_sin_emision', timbrado_habilitado=False)
