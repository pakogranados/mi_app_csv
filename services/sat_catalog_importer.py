"""Preparación local CFDI 4.0. Sin conexión a BD ni generación/ejecución de SQL.

python -B services/sat_catalog_importer.py archivo.xls manifiesto.json salida.json
Lectores opcionales: xlrd (xls), openpyxl (xlsx). No descarga archivos.
"""
import argparse
from datetime import date, datetime, timezone
import hashlib
import json
from io import BytesIO
from pathlib import Path
import re
from urllib.parse import urlsplit


CATALOGS = {
    'c_ClaveProdServ': ('ClaveProdServ', r'[0-9]{8}'),
    'c_ClaveUnidad': ('ClaveUnidad', r'[A-Z0-9]{1,3}'),
    'c_ObjetoImp': ('ObjetoImp', r'[0-9]{2}'),
}


def required_text(value, field, maximum=None):
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f'{field}: texto obligatorio, sin espacios exteriores')
    if any(ord(c) < 32 for c in value) or (maximum and len(value) > maximum):
        raise ValueError(f'{field}: contenido o longitud inválida')
    return value


def official_url(value):
    required_text(value, 'URL', 2048)
    url = urlsplit(value)
    host = url.hostname or ''
    if (url.scheme != 'https' or not (host == 'sat.gob.mx' or host.endswith('.sat.gob.mx'))
            or url.username or url.password or url.port not in (None, 443)):
        raise ValueError('Se requiere URL HTTPS del SAT')
    return value


def iso_date(value):
    if isinstance(value, datetime):
        if value.time().isoformat() != '00:00:00':
            raise ValueError('Fecha con hora inesperada')
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise ValueError('Fecha requerida en formato ISO YYYY-MM-DD')
    return date.fromisoformat(value).isoformat()


def validate_rows(catalog, rows, version, source_url, as_of):
    """Valida todo el catálogo; conserva históricos y futuros sin activarlos."""
    table, pattern = CATALOGS[catalog]
    required_text(version, 'version_fuente', 64)
    official_url(source_url)
    as_of = iso_date(as_of)
    result, seen = [], set()
    for number, row in enumerate(rows, 1):
        key, description, start, end = row
        if not isinstance(key, str) or not re.fullmatch(pattern, key):
            raise ValueError(f'{catalog} fila {number}: clave inválida (no se rellena ni infiere)')
        if key in seen:
            raise ValueError(f'{catalog}: clave duplicada {key}')
        seen.add(key)
        required_text(description, 'descripcion')
        if len(description.encode('utf-8')) > 65535:
            raise ValueError('Descripcion excede capacidad TEXT')
        start = iso_date(start)
        end = None if end is None or end == '' else iso_date(end)
        if end is not None and end < start:
            raise ValueError(f'{catalog} {key}: intervalo invertido')
        result.append(dict(clave=key, descripcion=description, vigencia_desde=start,
                           vigencia_hasta=end, version_fuente=version, fuente_url=source_url))
    if not result:
        raise ValueError(f'{catalog}: catálogo vacío')
    active = sum(r['vigencia_desde'] <= as_of and
                 (r['vigencia_hasta'] is None or as_of <= r['vigencia_hasta']) for r in result)
    return {'tabla': table, 'filas': result, 'vigentes_en_fecha': active}


def read_workbook(path, content=None):
    """Devuelve celdas sin convertir claves numéricas a texto ni completar ceros."""
    if path.suffix.lower() == '.xlsx':
        from openpyxl import load_workbook
        book = load_workbook(BytesIO(content) if content is not None else path,
                             read_only=True, data_only=False, keep_links=False)
        try:
            return {name: list(book[name].values) for name in CATALOGS}
        finally:
            book.close()
    if path.suffix.lower() == '.xls':
        import xlrd
        book = xlrd.open_workbook(file_contents=content) if content is not None else xlrd.open_workbook(path)
        try:
            result = {}
            for name in CATALOGS:
                sheet = book.sheet_by_name(name)
                result[name] = [tuple(xlrd.xldate_as_datetime(c.value, book.datemode)
                                      if c.ctype == xlrd.XL_CELL_DATE else c.value
                                      for c in sheet.row(i)) for i in range(sheet.nrows)]
            return result
        finally:
            book.release_resources()
    raise ValueError('Solo se admite el libro oficial XLS o XLSX, no CSV ni HTML')


def prepare(path, manifest, loader=read_workbook):
    """El manifiesto es evidencia revisada por operador; un hash no prueba autoría SAT."""
    path = Path(path)
    if str(path).startswith(('\\\\', '//')):
        raise ValueError('Se requiere archivo local, no ruta de red')
    if path.suffix.lower() not in ('.xls', '.xlsx'):
        raise ValueError('Solo se admite el libro local XLS o XLSX')
    if manifest.get('estado') != 'verificado' or manifest.get('cfdi') != '4.0':
        raise ValueError('Procedencia oficial pendiente de verificación')
    for field in ('fuente_url', 'pagina_oficial_url'):
        official_url(manifest[field])
    for field in ('verificado_por', 'evidencia_procedencia'):
        required_text(manifest[field], field)
    iso_date(manifest['fecha_verificacion'])
    as_of = iso_date(manifest['fecha_consulta_vigencia'])
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if manifest['sha256'] != digest:
        raise ValueError('SHA-256 del archivo no coincide')
    if set(manifest['catalogos']) != set(CATALOGS):
        raise ValueError('Se requieren exactamente los tres catálogos')
    if loader is read_workbook:
        signature = b'PK\x03\x04' if path.suffix.lower() == '.xlsx' else bytes.fromhex('d0cf11e0a1b11ae1')
        if not content.startswith(signature):
            raise ValueError('Firma del archivo incompatible con su formato')
        sheets = read_workbook(path, content)
    else:
        sheets = loader(path)  # Inyeccion exclusiva para pruebas sinteticas.
    output = {}
    for name in CATALOGS:
        spec, sheet = manifest['catalogos'][name], sheets[name]
        # Posiciones 1-based revisadas contra el libro oficial, sin adivinar layout.
        def cell(position):
            r, c = position
            if type(r) is not int or type(c) is not int or min(r, c) < 1:
                raise ValueError('Posición de celda inválida')
            return sheet[r - 1][c - 1]
        required_text(spec['version_fuente'], 'version_fuente', 64)
        for field in ('version_catalogo', 'revision_catalogo'):
            required_text(spec[field]['valor'], field, 64)
        for field in ('version_catalogo', 'revision_catalogo', 'fecha_publicacion', 'version_cfdi'):
            expected = spec[field]['valor']
            actual = cell(spec[field]['celda'])
            if field == 'fecha_publicacion':
                actual, expected = iso_date(actual), iso_date(expected)
            if actual != expected:
                raise ValueError(f'{name}: metadato {field} difiere del libro')
        if str(spec['version_cfdi']['valor']) != '4.0':
            raise ValueError('Versión CFDI incompatible')
        if iso_date(spec['fecha_publicacion']['valor']) > iso_date(manifest['fecha_verificacion']):
            raise ValueError('Publicacion posterior a la verificacion')
        header = spec['encabezado_fila']
        columns = spec['columnas']
        fields = ('clave', 'descripcion', 'vigencia_desde', 'vigencia_hasta')
        if type(header) is not int or header < 1 or set(columns) != set(fields):
            raise ValueError('Mapeo de columnas inválido')
        if len({columns[f]['indice'] for f in fields}) != 4:
            raise ValueError('Columnas repetidas')
        for field in fields:
            if cell([header, columns[field]['indice']]) != columns[field]['titulo']:
                raise ValueError(f'{name}: encabezado inesperado {field}')
        rows = []
        for row in sheet[header:]:
            if all(v is None or v == '' for v in row):
                continue
            values = tuple(row[columns[f]['indice'] - 1] for f in fields)
            rows.append(values)
        output[name] = validate_rows(name, rows, spec['version_fuente'], manifest['fuente_url'], as_of)
    result = {'estado': 'preparado_sin_carga_bd', 'creado_utc': datetime.now(timezone.utc).isoformat(),
              'sha256_archivo': digest, 'procedencia': json.loads(json.dumps(manifest)), 'catalogos': output}
    result['plan_transaccional'] = transaction_plan(output)
    return result


def transaction_plan(catalogs):
    """Contrato de ejecucion futura. Sin conexion, ejecutor ni opcion de habilitacion."""
    fields = ('clave', 'descripcion', 'vigencia_desde', 'vigencia_hasta',
              'version_fuente', 'fuente_url')
    statements = []
    for name, (table, _) in CATALOGS.items():
        cat = catalogs[name]
        if cat['tabla'] != table:
            raise ValueError('Tabla incompatible')
        statements.append(dict(
            tabla=table,
            consulta='SELECT ' + ', '.join(fields) + ' FROM ' + table +
                     ' WHERE version_fuente = %s FOR UPDATE',
            insercion='INSERT INTO ' + table + ' (' + ', '.join(fields) +
                      ') VALUES (%s, %s, %s, %s, %s, %s)',
            parametros=[tuple(row[f] for f in fields) for row in cat['filas']]))
    return dict(carga_real_habilitada=False, tickets_automaticos_habilitados=False,
                inicio='START TRANSACTION', exito='COMMIT', error='ROLLBACK',
                politica='Comparar version completa; omitir filas identicas; abortar conflictos y claves extra; '
                         'insertar solo faltantes; verificar tres tablas antes de COMMIT',
                operaciones=statements)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archivo', type=Path)
    parser.add_argument('manifiesto', type=Path)
    parser.add_argument('salida', type=Path)
    args = parser.parse_args()
    try:
        manifest = json.loads(args.manifiesto.read_text(encoding='utf-8'))
        result = prepare(args.archivo, manifest)
        # Validación completa antes de crear; nunca sobrescribe un resultado previo.
        with args.salida.open('x', encoding='utf-8') as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
    except (ValueError, KeyError, IndexError, TypeError, OSError, ImportError) as exc:
        parser.exit(1, f'FAIL: {exc}\n')
    print('PASS: preparación local; cero escrituras en BD')


if __name__ == '__main__':
    main()
