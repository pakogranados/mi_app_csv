"""Preparación inerte. Sin registro HTTP, conexión, archivos ni red al importar.

Los proveedores son internos del servidor. Este módulo no acredita su origen
ni habilita producción: conserva la barrera de laboratorio de etapas 4B/7.
"""
from copy import deepcopy
from dataclasses import dataclass

from services.autofacturacion_integracion import identidad
from services.autofacturacion_etapa7 import LectorTicketsERP
from services.autofacturacion_etapa8 import ResolverFolioCaja, PlazoAutofacturacion
from services.caja_fiscal_validator import FiscalValidator
from services.sat_catalog_verifier import LocalSatCatalogVerifier


@dataclass(frozen=True)
class PoliticaEmpresa:
    empresa: int
    segundos: int | None = None
    autorizacion: str | None = None

    def __post_init__(self):
        identidad(self.empresa, 'politica')
        if self.segundos is not None and (
                type(self.segundos) is not int or not 1 <= self.segundos <= 366*86400
                or type(self.autorizacion) is not str or not self.autorizacion.strip()):
            raise ValueError('Plazo requiere autorizacion administrativa')

    def evaluar(self, cursor, encabezado):
        if (self.segundos is None or encabezado['empresa_id'] != self.empresa
                or type(encabezado['empresa_id']) is not int):
            return False
        sucursal = encabezado['sucursal_id']
        if type(sucursal) is not int or sucursal <= 0:
            return False
        return PlazoAutofacturacion({(self.empresa, sucursal): self.segundos})(cursor, encabezado)


class RecursosFiscales:
    """Proveedor de servidor por (empresa, sucursal), sin fallback entre empresas.

    obtener(cursor, empresa, sucursal) debe leer almacenamiento administrativo
    confiable. No se proporciona un repositorio inventado para constancias.
    Retorna datos_fiscales, expediente_fiscal y expediente_sat existentes.
    Su procedencia y permisos requieren acreditación operativa independiente.
    """
    def __init__(self, empresa, obtener):
        identidad(empresa, 'recursos')
        self.empresa, self.obtener = empresa, obtener

    def leer(self, cursor, empresa, sucursal):
        if (type(empresa) is not int or empresa != self.empresa
                or type(sucursal) is not int or sucursal <= 0):
            raise ValueError('Ambito fiscal no autorizado')
        r = deepcopy(self.obtener(cursor, empresa, sucursal))
        if (type(r['empresa_id']) is not int or type(r['sucursal_id']) is not int
                or (r['empresa_id'], r['sucursal_id']) != (empresa, sucursal)):
            raise ValueError('Expediente de otro ambito')
        if any(type(r.get(k)) is not dict or not r[k] for k in
               ('datos_fiscales', 'expediente_fiscal', 'expediente_sat')):
            raise ValueError('Expediente pendiente')
        return r

    def lector(self, politica, autorizar):
        if politica.empresa != self.empresa:
            raise ValueError('Politica de otra empresa')
        return LectorTicketsERP(autorizar=autorizar, resolver=ResolverFolioCaja(),
            plazo=politica.evaluar,
            fiscales=lambda c, e, s: self.leer(c, e, s)['datos_fiscales'],
            expediente_fiscal=lambda c, e, s: self.leer(c, e, s)['expediente_fiscal'])

    def verificadores(self, cursor, ticket):
        # Sucursal de evidencia validada, nunca de la petición o sesión actual.
        from services.fiscal_ticket_service import preparar_ticket_desde_evidencia
        p = preparar_ticket_desde_evidencia(ticket['evidencia'], self.empresa)
        if not p['ok'] or ticket['empresa_id'] != self.empresa:
            raise ValueError('Evidencia no verificable')
        r = self.leer(cursor, self.empresa, p['plan']['encabezado']['sucursal_id'])
        return (LocalSatCatalogVerifier(cursor, r['expediente_sat']),
                FiscalValidator(r['expediente_fiscal']))

    def verificar_sat(self, cursor, ticket):
        return self.verificadores(cursor, ticket)[0]

    def verificar_fiscal(self, cursor, ticket):
        return self.verificadores(cursor, ticket)[1]


class EntregaAutenticada:
    """Puente privado; no es una sesión ni un transporte implementado.

    autenticar debe comprobar comprador/empresa/ticket/solicitud y destino
    confidencial. entregar resuelve ese destino desde contexto servidor; no
    admite email/teléfono del POST. Sin entrega confirmada no se reemite.
    La credencial queda vigente hasta vencer si falla el transporte.
    """
    def __init__(self, conexion, autenticar, entregar):
        self.conexion, self.autenticar, self.entregar = conexion, autenticar, entregar

    def enviar(self, contexto, folio, *, clave=None):
        c = self.conexion
        identidad(c.empresa, folio)
        if clave is not None:
            c._ambito(folio, clave)
        if self.autenticar(contexto, c.empresa, folio, clave) is not True:
            raise ValueError('Validacion no disponible')
        # Recuperación conserva además el autorizador interno de etapa 7.
        secreto = (c.emitir_recuperacion_confiable(folio, clave) if clave is not None
                   else c.portal.revision.emitir_para_entrega_confiable(folio))
        if self.entregar(contexto, c.empresa, folio, clave, secreto) is not True:
            raise ValueError('Entrega no confirmada; no reintentar automaticamente')
        return dict(entregado=True, timbrado_habilitado=False)
