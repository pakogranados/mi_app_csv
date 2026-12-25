"""Ejecutor DB-API sin conexiones propias, CLI ni COMMIT.

El expediente y su aprobacion deben proceder de almacenamiento confiable del
operador. Un hash vincula contenido; no acredita autoria ni concede permisos.
"""
from copy import deepcopy
import hashlib
import json
import sqlite3
from uuid import uuid4

from services.sat_catalog_importer import CATALOGS, iso_date, required_text
from services.sat_catalog_verifier import CAMPOS, CLAVES, LocalSatCatalogVerifier


def expediente_sha256(expediente):
    return hashlib.sha256(json.dumps(expediente, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':')).encode('utf-8')).hexdigest()


def _verify(cursor, expediente, marcador):
    LocalSatCatalogVerifier(cursor, expediente, marcador=marcador)._verificar(
        dict(fecha=expediente['procedencia']['fecha_consulta_vigencia'] + 'T00:00:00+00:00',
             partidas=[dict(fiscal_historico={CLAVES[n]:
                 expediente['catalogos'][n]['filas'][0]['clave'] for n in CATALOGS})]),
        comprobar_vigencia=False)


class _PreparedCursor:
    """Reutiliza la validacion 3E antes de tocar la conexion externa."""
    def __init__(self, expediente):
        self.rows = iter(expediente['catalogos'][n]['filas'] for n in CATALOGS)

    def execute(self, sql, params):
        self.current = next(self.rows)

    def fetchall(self):
        return self.current


def execute_import(connection, expediente=None, aprobacion=None, *, marcador='%s'):
    """Inserta faltantes; el llamador conserva la transaccion y decide COMMIT.

    MariaDB: autocommit=False (propiedad o get_autocommit), marcador %s o ?.
    SQLite: solo memoria aislada, transaccion ya abierta y marcador ?.
    Fallos de rollback invalidan la conexion: el llamador debe descartarla.
    """
    e, approval = deepcopy(expediente), deepcopy(aprobacion)
    if not e or not approval or approval.get('estado') != 'aprobado':
        raise ValueError('Se requiere expediente oficial validado y aprobado')
    required_text(approval.get('aprobado_por'), 'aprobado_por')
    required_text(approval.get('evidencia_aprobacion'), 'evidencia_aprobacion')
    iso_date(approval.get('fecha_aprobacion'))
    if approval.get('expediente_sha256') != expediente_sha256(e):
        raise ValueError('Aprobacion no corresponde al expediente')
    if marcador not in ('%s', '?'):
        raise ValueError('Marcador no admitido')
    _verify(_PreparedCursor(e), e, marcador)
    if type(connection) is sqlite3.Connection:
        if (marcador != '?' or not connection.in_transaction or
                connection.execute('PRAGMA database_list').fetchall() != [(0, 'main', '')]):
            raise ValueError('SQLite requiere memoria aislada y transaccion externa')
    else:
        getter = getattr(connection, 'get_autocommit', None)
        autocommit = getter() if callable(getter) else getattr(connection, 'autocommit', None)
        if autocommit is not False and not (type(autocommit) is int and autocommit == 0):
            raise ValueError('Se requiere autocommit desactivado comprobable')
    cursor = connection.cursor()
    savepoint = 'sat_' + uuid4().hex
    created = False
    inserted = 0
    try:
        cursor.execute('SAVEPOINT ' + savepoint)
        created = True
        for name, (table, _) in CATALOGS.items():
            expected = e['catalogos'][name]['filas']
            cursor.execute('SELECT ' + ', '.join(CAMPOS) + ' FROM ' + table +
                           ' WHERE version_fuente = ' + marcador +
                           ('' if type(connection) is sqlite3.Connection else ' FOR UPDATE'),
                           (expected[0]['version_fuente'],))
            target = {r['clave']: r for r in expected}
            present = set()
            for row in cursor.fetchall():
                row = dict(row) if hasattr(row, 'keys') else dict(zip(CAMPOS, row))
                row['vigencia_desde'] = iso_date(row['vigencia_desde'])
                if row['vigencia_hasta'] is not None:
                    row['vigencia_hasta'] = iso_date(row['vigencia_hasta'])
                if row != target.get(row['clave']) or row['clave'] in present:
                    raise ValueError('Conflicto con catalogo existente')
                present.add(row['clave'])
            for row in expected:
                if row['clave'] not in present:
                    cursor.execute('INSERT INTO ' + table + ' (' + ', '.join(CAMPOS) +
                                   ') VALUES (' + ', '.join([marcador] * len(CAMPOS)) + ')',
                                   tuple(row[f] for f in CAMPOS))
                    inserted += 1
        _verify(cursor, e, marcador)
        cursor.execute('RELEASE SAVEPOINT ' + savepoint)
        created = False
        return inserted
    except BaseException:
        if created:
            cursor.execute('ROLLBACK TO SAVEPOINT ' + savepoint)
            cursor.execute('RELEASE SAVEPOINT ' + savepoint)
        raise
    finally:
        cursor.close()
