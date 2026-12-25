"""Lectura local de las tablas 003; no conecta, escribe ni carga catálogos.

El resultado de prepare debe proceder de almacenamiento confiable revisado por
operador, nunca del POST ni del snapshot. El hash acredita integridad del libro,
no autoría SAT. Sin ese expediente externo las tablas no acreditan procedencia.
"""
from copy import deepcopy
from datetime import datetime
import re

from services.sat_catalog_importer import CATALOGS, iso_date, official_url, required_text, validate_rows


CAMPOS = ('clave', 'descripcion', 'vigencia_desde', 'vigencia_hasta',
          'version_fuente', 'fuente_url')
CLAVES = {'c_ClaveProdServ': 'clave_prod_serv', 'c_ClaveUnidad': 'clave_unidad',
          'c_ObjetoImp': 'objeto_impuesto'}


def simulate_import_in_memory(connection, expediente):
    """Ensayo aislado: rechaza controladores y archivos de BD reales.

    No es un ejecutor MariaDB. La conexion debe estar libre de transacciones.
    Cualquier fallo posterior a BEGIN revierte las tres tablas conjuntamente.
    """
    import sqlite3
    from services.sat_catalog_importer import transaction_plan

    if type(connection) is not sqlite3.Connection:
        raise ValueError('Solo SQLite en memoria para ensayo')
    databases = connection.execute('PRAGMA database_list').fetchall()
    if databases != [(0, 'main', '')] or connection.in_transaction:
        raise ValueError('Se requiere memoria aislada sin transaccion previa')
    e = deepcopy(expediente)
    plan = transaction_plan(e['catalogos'])
    inserted = 0
    connection.execute('BEGIN')
    try:
        for operation in plan['operaciones']:
            table = operation['tabla']
            expected = operation['parametros']
            versions = {r[4] for r in expected}
            if len(versions) != 1:
                raise ValueError('Version ambigua')
            existing = connection.execute(
                'SELECT ' + ', '.join(CAMPOS) + ' FROM ' + table +
                ' WHERE version_fuente = ?', (expected[0][4],)).fetchall()
            target = {r[0]: r for r in expected}
            if len(target) != len(expected) or len({r[0] for r in existing}) != len(existing):
                raise ValueError('Claves duplicadas')
            for row in existing:
                if target.get(row[0]) != tuple(row):
                    raise ValueError('Conflicto con catalogo existente')
            present = {r[0] for r in existing}
            for row in expected:
                if row[0] not in present:
                    connection.execute(operation['insercion'].replace('%s', '?'), row)
                    inserted += 1
        # El verificador compara el contenido completo y la procedencia.
        # Sin partidas: no se autoriza ticket alguno mediante este ensayo.
        verifier = LocalSatCatalogVerifier(connection.cursor(), e, marcador='?')
        verifier._verificar(dict(fecha=e['procedencia']['fecha_consulta_vigencia'] +
                                 'T00:00:00+00:00', partidas=[dict(fiscal_historico={
                                     CLAVES[n]: e['catalogos'][n]['filas'][0]['clave'] for n in CATALOGS})]),
                            comprobar_vigencia=False)
        connection.commit()
        return inserted
    except BaseException:
        connection.rollback()
        raise


class LocalSatCatalogVerifier:
    """Callable para verificar_clasificacion_sat de fiscal_ticket_service.

    Cursor DB-API externo de solo lectura; marcador ? permite pruebas SQLite.
    Reconsulta cada vez, sin caché de autorizaciones. La transacción y la
    estabilidad de las lecturas pertenecen al llamador. No habilita emisión.
    """

    def __init__(self, cursor, expediente=None, *, marcador='%s'):
        if marcador not in ('%s', '?'):
            raise ValueError('Marcador no admitido')
        self.cursor = cursor
        self.expediente = deepcopy(expediente)
        self.marcador = marcador

    def __call__(self, snapshot):
        return self.verificar(snapshot)['ok']

    def verificar(self, snapshot):
        try:
            self._verificar(snapshot)
        except Exception:
            # Incluye fallos del controlador: nunca autorizan persistencia.
            return dict(ok=False, errores=['CATALOGOS_SAT_NO_VERIFICADOS'])
        return dict(ok=True, errores=[])

    def _verificar(self, snapshot, *, comprobar_vigencia=True):
        e = self.expediente
        if e['estado'] != 'preparado_sin_carga_bd':
            raise ValueError('Expediente incompatible')
        m = e['procedencia']
        if m['estado'] != 'verificado' or m['cfdi'] != '4.0':
            raise ValueError('Procedencia pendiente')
        for field in ('fuente_url', 'pagina_oficial_url'):
            official_url(m[field])
        for field in ('verificado_por', 'evidencia_procedencia'):
            required_text(m[field], field)
        iso_date(m['fecha_verificacion'])
        as_of = iso_date(m['fecha_consulta_vigencia'])
        if (not re.fullmatch('[0-9a-f]{64}', m['sha256'])
                or e['sha256_archivo'] != m['sha256']):
            raise ValueError('Integridad pendiente')
        if set(m['catalogos']) != set(CATALOGS) or set(e['catalogos']) != set(CATALOGS):
            raise ValueError('Catálogos incompletos')
        fecha = datetime.fromisoformat(snapshot['fecha'])
        if fecha.utcoffset() is None:
            raise ValueError('Fecha sin offset')
        fecha = fecha.date().isoformat()
        partidas = snapshot['partidas']
        if not isinstance(partidas, list) or not partidas:
            raise ValueError('Sin partidas')
        for name, (table, _) in CATALOGS.items():
            spec = m['catalogos'][name]
            version = required_text(spec['version_fuente'], 'version_fuente', 64)
            for field in ('version_catalogo', 'revision_catalogo'):
                required_text(spec[field]['valor'], field)
            iso_date(spec['fecha_publicacion']['valor'])
            if str(spec['version_cfdi']['valor']) != '4.0':
                raise ValueError('Versión desconocida')
            preparado = e['catalogos'][name]
            if preparado['tabla'] != table:
                raise ValueError('Tabla incompatible')
            esperadas = preparado['filas']
            normalizadas = validate_rows(name,
                [(r['clave'], r['descripcion'], r['vigencia_desde'], r['vigencia_hasta'])
                 for r in esperadas], version, m['fuente_url'], as_of)['filas']
            if esperadas != normalizadas:
                raise ValueError('Expediente inconsistente')
            self.cursor.execute('SELECT ' + ', '.join(CAMPOS) + ' FROM ' + table
                                + ' WHERE version_fuente = ' + self.marcador, (version,))
            locales = []
            for row in self.cursor.fetchall():
                r = dict(row) if hasattr(row, 'keys') else dict(zip(CAMPOS, row))
                r['vigencia_desde'] = iso_date(r['vigencia_desde'])
                if r['vigencia_hasta'] is not None:
                    r['vigencia_hasta'] = iso_date(r['vigencia_hasta'])
                locales.append(r)
            if sorted(locales, key=lambda r: r['clave']) != sorted(esperadas, key=lambda r: r['clave']):
                raise ValueError('Catálogo vacío, alterado o versión desconocida')
            por_clave = {r['clave']: r for r in locales}
            for p in partidas if comprobar_vigencia else []:
                r = por_clave[p['fiscal_historico'][CLAVES[name]]]
                if fecha < r['vigencia_desde'] or (r['vigencia_hasta'] is not None
                                                  and fecha > r['vigencia_hasta']):
                    raise ValueError('Clave fuera de vigencia')
