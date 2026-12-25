"""Descarga SAT verificable y compilacion local. No importa la aplicacion.

Ejecutar: python xslt_sat/manage_sat_xslt.py [--offline]
El manifiesto registra observaciones HTTPS, no una firma digital del SAT.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import ssl
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, build_opener

import certifi
from lxml import etree

ROOT = Path(__file__).resolve().parent
MAIN = ROOT / 'cadenaoriginal_4_0.xslt'
MAIN_URL = 'https://www.sat.gob.mx/sitio_internet/cfd/4/cadenaoriginal_4_0/cadenaoriginal_4_0.xslt'
MANIFEST = ROOT / 'manifest.json'
REPORT = ROOT / 'validation_report.json'
NS = '{http://www.w3.org/1999/XSL/Transform}'


def canonical(url):
    parts = urlsplit(url)
    if (parts.scheme not in ('http', 'https') or parts.netloc != 'www.sat.gob.mx'
            or parts.query or parts.fragment or '%' in parts.path
            or '\\' in parts.path or any(p in ('.', '..') for p in parts.path.split('/'))):
        raise ValueError('URL SAT no autorizada: ' + url)
    return urlunsplit(('https', parts.netloc, parts.path, '', ''))


def local_path(url):
    path = ROOT / urlsplit(canonical(url)).path.lstrip('/')
    if not path.resolve().is_relative_to(ROOT):
        raise ValueError('Ruta fuera de xslt_sat')
    return path


def parse(data, url):
    parser = etree.XMLParser(no_network=True, resolve_entities=False, load_dtd=False)
    doc = etree.fromstring(data, parser, base_url=url)
    if doc.getroottree().docinfo.doctype:
        raise ValueError('DTD no permitido: ' + url)
    if doc.tag not in (NS + 'stylesheet', NS + 'transform'):
        raise ValueError('El documento no es XSLT: ' + url)
    return doc


def dependencies(doc, url):
    return [canonical(urljoin(node.base or url, node.attrib['href']))
            for node in doc if node.tag in (NS + 'include', NS + 'import')]


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # No degradacion a HTTP, ni redireccion a otro dominio.
        if urlsplit(newurl).scheme != 'https':
            raise ValueError('Redireccion sin HTTPS: ' + newurl)
        canonical(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def digest(data):
    return hashlib.sha256(data).hexdigest()


class LocalResolver(etree.Resolver):
    def __init__(self, manifest):
        self.resources = {}
        for record in manifest['files']:
            key = canonical(record['url'])
            if key != record['url'] or key in self.resources:
                raise ValueError('Registro SAT duplicado o no canonico')
            path = MAIN if key == MAIN_URL else local_path(key)
            if not path.resolve().is_relative_to(ROOT.resolve()):
                raise ValueError('Ruta fuera de xslt_sat')
            data = path.read_bytes()
            if digest(data) != record['sha256'] or len(data) != record['size']:
                raise OSError('Contenido local alterado: ' + key)
            parse(data, key)  # Rechaza DTD antes de compilar cualquier recurso.
            self.resources[key] = data
        if MAIN_URL not in self.resources:
            raise ValueError('Falta XSLT principal en manifiesto')

    def resolve(self, url, public_id, context):
        key = canonical(url)
        if key not in self.resources:
            raise OSError('Recurso sin verificar: ' + url)
        return self.resolve_string(self.resources[key], context, base_url=key)


def compile_local(manifest):
    parser = etree.XMLParser(no_network=True, resolve_entities=False, load_dtd=False)
    parser.resolvers.add(LocalResolver(manifest))
    doc = etree.parse(MAIN_URL, parser)
    return etree.XSLT(doc, access_control=etree.XSLTAccessControl.DENY_ALL)


SYNTHETIC = b'''<cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4"
 Version="4.0" Fecha="2026-10-31T12:00:00" NoCertificado="00000000000000000000"
 SubTotal="100.00" Moneda="MXN" Total="100.00" TipoDeComprobante="I"
 Exportacion="01" LugarExpedicion="32000">
 <cfdi:Emisor Rfc="AAA010101AAA" Nombre="EMISOR SINTETICO" RegimenFiscal="601"/>
 <cfdi:Receptor Rfc="XAXX010101000" Nombre="PUBLICO EN GENERAL"
 DomicilioFiscalReceptor="32000" RegimenFiscalReceptor="616" UsoCFDI="S01"/>
 <cfdi:Conceptos><cfdi:Concepto ClaveProdServ="01010101" Cantidad="1"
 ClaveUnidad="H87" Descripcion="PRUEBA SINTETICA" ValorUnitario="100.00"
 Importe="100.00" ObjetoImp="01"/></cfdi:Conceptos></cfdi:Comprobante>'''
EXPECTED = ('||4.0|2026-10-31T12:00:00|00000000000000000000|100.00|MXN|100.00|I|01|32000'
            '|AAA010101AAA|EMISOR SINTETICO|601|XAXX010101000|PUBLICO EN GENERAL|32000|616|S01'
            '|01010101|1|H87|PRUEBA SINTETICA|100.00|100.00|01||')


def run(offline=False):
    report = dict(status='FAIL', errors=[], pending=[], compilation='NOT_RUN', cadena_original=None)
    report['direct_dependencies'] = len(dependencies(parse(MAIN.read_bytes(), MAIN_URL), MAIN_URL))
    if offline:
        manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    else:
        opener = build_opener(HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())), SafeRedirect())
        manifest = dict(created_at=datetime.now(timezone.utc).isoformat(),
                        ca_bundle=certifi.where(), files=[], edges=[])
        initial = parse(MAIN.read_bytes(), MAIN_URL)
        report['direct_dependencies'] = len(dependencies(initial, MAIN_URL))
        queue, seen = [MAIN_URL], set()
        while queue:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            path = MAIN if url == MAIN_URL else local_path(url)
            try:
                with opener.open(url, timeout=30) as response:
                    data = response.read(8 * 1024 * 1024 + 1)
                    final_url = canonical(response.url)
                if len(data) > 8 * 1024 * 1024:
                    raise ValueError('XSLT excede limite de 8 MiB')
                doc = parse(data, url)
                refs = dependencies(doc, url)
                queue.extend(refs)
                manifest['edges'].append(dict(url=url, dependencies=refs))
                if path.exists():
                    if path.read_bytes() != data:
                        raise ValueError('Archivo existente difiere de HTTPS SAT; conservado sin sobrescribir')
                    action = 'verified_existing'
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open('xb') as output:
                        output.write(data)
                    action = 'downloaded'
                manifest['files'].append(dict(url=url, final_url=final_url,
                    path=path.relative_to(ROOT).as_posix(), size=len(data), sha256=digest(data), action=action))
                print(action, url, len(data), flush=True)
            except Exception as exc:
                report['errors'].append(dict(url=url, error=str(exc)))
                report['pending'].append(url)
                # El inventario local permite seguir aun si la raiz no coincide o no descarga.
                if url == MAIN_URL:
                    queue.extend(dependencies(initial, MAIN_URL))
                print('FAIL', url, str(exc), flush=True)
        MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        if report['errors']:
            raise ValueError('Paquete incompleto o no verificado; compilacion bloqueada')
        transform = compile_local(manifest)
        report['compilation'] = 'PASS'
        result = str(transform(etree.fromstring(SYNTHETIC)))
        report['cadena_original'] = result
        if result != EXPECTED:
            raise ValueError('La cadena sintetica no coincide con el resultado esperado')
        report['status'] = 'PASS'
    except Exception as exc:
        report['errors'].append(dict(stage='compilation_or_transform', error=str(exc)))
    report['verified_files'] = len(manifest['files'])
    report['dependency_files'] = [r['path'] for r in manifest['files'] if r['url'] != MAIN_URL]
    report['additional_transitive_dependencies'] = len(set(
        dependency for edge in manifest['edges'] for dependency in edge['dependencies']
    ) - set(dependencies(parse(MAIN.read_bytes(), MAIN_URL), MAIN_URL)))
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('--offline', action='store_true')
    raise SystemExit(run(args.parse_args().offline))
