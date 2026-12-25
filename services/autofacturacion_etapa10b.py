"""Puente privado de laboratorio. Sin conexión, reserva, emisión ni HTTP.

transaccion() aporta un cursor bajo bloqueos hasta salir del contexto.
acreditar(cursor, ticket) lee un expediente privado, nunca una petición.
La huella acredita integridad; la procedencia la garantiza ese proveedor.
"""
from dataclasses import dataclass
from threading import RLock

from services.autofacturacion_etapa10a import AccesoCompradorLaboratorio, VinculoComprador
from services.autofacturacion_etapa7 import LectorTicketsERP
from services.autofacturacion_etapa8 import ResolverFolioCaja
from services.autofacturacion_integracion import elegible, identidad
from services.fiscal_ticket_service import preparar_ticket_desde_evidencia


@dataclass(frozen=True)
class AcreditacionVenta:
    empresa: int
    sucursal: int
    venta: int
    huella: str
    comprador: str
    canal: str
    referencia_fiscal: str
    evidencia_titularidad: str
    canal_verificado: bool


class CompradorTicketLaboratorio:
    """No acepta empresa, venta, comprador ni receptor desde acceso público.

    Proveedor y transporte son puertos de servidor pendientes de acreditar en
    operación. Solo consultar; una consulta nunca reserva ni autoriza emitir.
    Cada uso relee estado y expediente bajo la transacción del llamador.
    """
    def __init__(self, empresa, *, transaccion, autorizar, plazo, fiscales,
                 acreditar, enviar):
        identidad(empresa, 'laboratorio')
        self.empresa, self._tx, self._acreditar = empresa, transaccion, acreditar
        self._lector = LectorTicketsERP(autorizar=autorizar,
            resolver=ResolverFolioCaja(), plazo=plazo, fiscales=fiscales)
        self._registros = {}
        self._lock = RLock()
        self._acceso = AccesoCompradorLaboratorio(empresa,
            verificar_canal=self._verificar, enviar=enviar,
            acciones={'consultar': self._consultar})

    def _leer(self, folio):
        with self._tx() as cursor:
            t = self._lector(cursor, self.empresa, folio)
            if not elegible(t, self.empresa, folio):
                raise ValueError('Validacion no disponible')
            p = preparar_ticket_desde_evidencia(t['evidencia'], self.empresa)
            if not p['ok']:
                raise ValueError('Validacion no disponible')
            h = p['plan']['encabezado']
            a = self._acreditar(cursor, t)
            if (type(a) is not AcreditacionVenta
                    or any(type(x) is not int or x <= 0
                           for x in (a.empresa, a.sucursal, a.venta))
                    or (a.empresa, a.sucursal, a.venta, a.huella) !=
                       (self.empresa, h['sucursal_id'], t['venta_id'],
                        t['evidencia'].huella_sha256)
                    or a.canal_verificado is not True
                    or any(type(x) is not str or not 1 <= len(x) <= 100
                           for x in (a.comprador, a.canal, a.referencia_fiscal,
                                     a.evidencia_titularidad))):
                raise ValueError('Validacion no disponible')
            return a, t['revision']

    def _vigente(self, v):
        actual = self._leer(v.folio)
        if (actual != self._registros.get(v.folio)
                or v != VinculoComprador(self.empresa, v.folio,
                                         actual[0].comprador, actual[0].canal)):
            raise ValueError('Validacion no disponible')
        return actual[0]

    def _verificar(self, v):
        try:
            self._vigente(v)
            return True
        except Exception:
            return False

    def _consultar(self, v):
        self._vigente(v)
        return dict(codigo='TITULARIDAD_VALIDADA_SIN_RESERVA',
                    reserva_creada=False, timbrado_habilitado=False)

    def provisionar_privado(self, folio):
        with self._lock:
            if folio in self._registros:
                raise ValueError('Validacion no disponible')
            a, revision = self._leer(folio)
            self._registros[folio] = (a, revision)
            try:
                self._acceso.provisionar_privado(VinculoComprador(
                    self.empresa, folio, a.comprador, a.canal))
            except Exception:
                del self._registros[folio]
                raise

    def autenticar(self, folio, factor):
        return self._acceso.autenticar(folio, factor)

    def consultar(self, folio, sesion):
        return self._acceso.ejecutar(folio, sesion, 'consultar')

    def recuperar_acceso(self, folio):
        return self._acceso.recuperar_acceso(folio)
