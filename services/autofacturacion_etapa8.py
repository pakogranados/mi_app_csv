"""Adaptadores etapa 8. Inertes: sin conexiones, rutas ni transporte externo."""
import re
from hashlib import sha256
from services.autofacturacion_integracion import identidad
from services.fiscal_ticket_service import preparar_ticket_desde_evidencia
from services.caja_fiscal_integracion import PlanEvidencia
from services.caja_fiscal_repository import CAMPOS


class ResolverFolioCaja:
    """Contrato del folio consecutivo caja_ventas.id observado en el cobro.

    La sucursal debe estar acreditada en evidencia inmutable; nunca se infiere
    del usuario actual. Requiere capturar esa evidencia en el cobro comercial.
    """
    def __call__(self, cursor, empresa, folio):
        identidad(empresa, folio)
        if not re.fullmatch(r'[1-9][0-9]{0,9}', folio) or int(folio) > 2147483647:
            return []
        cursor.execute('SELECT id FROM caja_ventas WHERE empresa_id=%s AND id=%s FOR UPDATE',
                       (empresa, int(folio)))
        venta = cursor.fetchone()
        if venta is None:
            return []
        cursor.execute('SELECT ' + ', '.join(CAMPOS) + ' FROM fiscal_caja_evidencia '
                       "WHERE empresa_id=%s AND origen='caja_sys' AND venta_id=%s FOR UPDATE",
                       (empresa, venta[0]))
        row = cursor.fetchone()
        if row is None:
            return []
        resultado = preparar_ticket_desde_evidencia(PlanEvidencia(*row), empresa)
        if not resultado['ok']:
            return []
        return [(venta[0], resultado['plan']['encabezado']['sucursal_id'])]


class PlazoAutofacturacion:
    """Duracion en segundos por empresa/sucursal, UTC, limite inclusivo.

    Configuracion exclusivamente del servidor. Sin configuracion se deniega.
    La fecha de operacion del contrato fiscal esta normalizada a UTC.
    """
    def __init__(self, segundos_por_sucursal):
        self.politicas = dict(segundos_por_sucursal)
        if any(type(v) is not int or not 1 <= v <= 366*86400 for v in self.politicas.values()):
            raise ValueError('Plazo invalido')

    def __call__(self, cursor, encabezado):
        plazo = self.politicas.get((encabezado['empresa_id'], encabezado['sucursal_id']))
        if plazo is None:
            return False
        cursor.execute('SELECT UTC_TIMESTAMP(6)')
        ahora = cursor.fetchone()[0]
        edad = (ahora - encabezado['fecha_operacion']).total_seconds()
        return 0 <= edad <= plazo


class CanalTitular:
    """Puerto privado: autenticar acredita titular/empresa/folio/clave.

    El contexto procede de la sesion autenticada del servidor, nunca del POST.
    Este adaptador no registra rutas. Solo devuelve secretos al canal privado.
    """
    def __init__(self, conexion, autenticar):
        self.conexion, self.autenticar = conexion, autenticar

    def emitir_posesion(self, contexto, folio, *, vigencia=300):
        if self.autenticar(contexto, self.conexion.empresa, folio, None) is not True:
            raise ValueError('Validacion no disponible')
        return self.conexion.portal.revision.emitir_para_entrega_confiable(folio, vigencia=vigencia)
