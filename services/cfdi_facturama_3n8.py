"""Ejecutor manual de un solo POST Sandbox; no importa Flask, SQL ni .env."""
import argparse
from datetime import datetime, timezone
from getpass import getpass
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import certifi
import requests
from requests.adapters import HTTPAdapter
from requests.auth import HTTPBasicAuth

from services import cfdi_facturama_3n7 as anterior
from services.cfdi_facturama_adapter import FacturamaAdapter
from services.cfdi_facturama_ensayo import (
    Expediente, codificar, guardar_nuevo, preparar, conciliar_evidencia, SERVIDOR,
)
from services.cfdi_pac_service import ErrorPAC

ARCHIVOS = anterior.BASE / 'docs' / '3n8a'
# Compartir reserva con 3N.7 evita que la ruta anterior habilite otra emisión.
EXPEDIENTE = anterior.EXPEDIENTE
AUTORIZACION = 'AUTORIZO UN POST CFDI EKU9003173C9 FACTURAMA SANDBOX 3N.8'
SHA_JSON = '055b8510ce0331d580e5cac1560525ec5bfa657a55b104687283a1faa0983fd2'
SHA_XML = 'e3c3f1e302a89fef210052e35c098dd4c5305496a27e2c30ecf520dc45340976'
SHA_MANIFIESTO = '9914aaabd33d151659c07a6fd92bc4fd5bc52f0d5f4dd09244947b6a5352d7b6'


def validar_paquete(*, vigente=True):
    original, _ = anterior.validar_paquete()
    xml = (ARCHIVOS / 'original.xml').read_bytes()
    solicitud = (ARCHIVOS / 'solicitud.json').read_bytes()
    manifiesto = (ARCHIVOS / 'manifiesto.json').read_bytes()
    if [sha256(v).hexdigest() for v in (xml, solicitud, manifiesto)] != [
            SHA_XML, SHA_JSON, SHA_MANIFIESTO]:
        raise ErrorPAC('PAQUETE_3N8_ALTERADO')
    cuerpo = preparar(xml, anterior.FOLIO)
    previo = preparar(original, anterior.FOLIO)
    previo['Date'] = cuerpo['Date']
    if cuerpo != previo or solicitud != codificar(cuerpo):
        raise ErrorPAC('JSON_NO_COINCIDE_CON_XML')
    m = json.loads(manifiesto)
    if m['expediente'] != str(EXPEDIENTE):
        raise ErrorPAC('EXPEDIENTE_NO_COINCIDE')
    if vigente:
        fecha = datetime.fromisoformat(cuerpo['Date']).replace(
            tzinfo=ZoneInfo('America/Mexico_City'))
        edad = (datetime.now(timezone.utc) - fecha).total_seconds()
        # Política local conservadora; no promete aceptación por PAC.
        if not 0 <= edad <= 3600:
            raise ErrorPAC('FECHA_CADUCADA_REVISAR_PAQUETE_Y_REAUTORIZAR')
    return xml, solicitud, m


class TransporteHTTPS:
    def __init__(self, solicitud):
        self.solicitud = solicitud
        self.usado = False
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.mount('https://', HTTPAdapter(max_retries=0))

    def request(self, metodo, url, **kwargs):
        if (self.usado or metodo != 'POST'
                or url != SERVIDOR + '/api-lite/4/cfdis'
                or kwargs.get('allow_redirects') is not False
                or kwargs.get('verify') != certifi.where()
                or kwargs.get('timeout') != 10
                or not isinstance(kwargs.get('auth'), HTTPBasicAuth)
                or codificar(kwargs.pop('json', None)) != self.solicitud):
            raise ErrorPAC('TRANSPORTE_PROHIBIDO')
        self.usado = True
        kwargs['headers'] = {'Accept': 'application/json',
                             'Content-Type': 'application/json'}
        return self.session.request(metodo, url, data=self.solicitud, **kwargs)

    def close(self):
        self.session.close()


def emitir(*, autorizacion, huella, usuario, password):
    xml, solicitud, m = validar_paquete()
    if autorizacion != AUTORIZACION or huella != SHA_JSON:
        raise ErrorPAC('AUTORIZACION_EXPLICITA_LIGADA_AL_JSON_REQUERIDA')
    transporte = TransporteHTTPS(solicitud)
    try:
        almacen = Expediente(EXPEDIENTE)
        pac = FacturamaAdapter(usuario=usuario, password=password,
            preparar_emision=lambda _: preparar(xml, anterior.FOLIO),
            resolver_id=lambda _: None, almacen=almacen, transporte=transporte)
        EXPEDIENTE.parent.mkdir(exist_ok=True)
        reservar = almacen.reservar

        def reserva(*args):
            registro = reservar(*args)
            for nombre, contenido in (
                    ('original.xml', xml), ('solicitud.json', solicitud),
                    ('paquete.json', codificar(m))):
                guardar_nuevo(EXPEDIENTE / nombre, contenido)
            # Revalidar vigencia tras guardar; nunca cambiar bytes.
            validar_paquete()
            return registro

        almacen.reservar = reserva
        respuesta = pac.timbrar(xml, clave='3N8:' + anterior.FOLIO,
            timeout=10, empresa_id=930305, documento_id=93030501)
        guardar_nuevo(EXPEDIENTE / 'timbrado.xml', respuesta.xml_timbrado)
        return respuesta
    finally:
        transporte.close()


def consultar_incierto(*, usuario, password, page=0, id_proveedor=None):
    """GET manual separado. Vacío/404 jamás libera la reserva ni permite POST."""
    xml, solicitud, _ = validar_paquete(vigente=False)
    if ((EXPEDIENTE / 'original.xml').read_bytes() != xml
            or (EXPEDIENTE / 'solicitud.json').read_bytes() != solicitud
            or not (EXPEDIENTE / 'reserva.json').is_file()):
        raise ErrorPAC('EXPEDIENTE_ALTERADO')
    if type(page) is not int or page < 0:
        raise ErrorPAC('PAGINA_INVALIDA')
    ruta = '/cfdi'
    params = dict(type='issuedLite', page=page, status='all',
                  folio=anterior.FOLIO, rfcIssuer='EKU9003173C9')
    if id_proveedor is not None:
        if (type(id_proveedor) is not str or not id_proveedor.strip()
                or len(id_proveedor) > 256 or any(ord(c) < 32 for c in id_proveedor)):
            raise ErrorPAC('FACTURAMA_ID_NO_DISPONIBLE')
        ruta, params = '/api-lite/cfdis/' + quote(id_proveedor, safe=''), None
    pac = FacturamaAdapter(usuario=usuario, password=password,
        preparar_emision=None, resolver_id=None, almacen=None)
    try:
        # Sesión nueva: cero reintentos explícitos también en consultas.
        pac._transporte.mount('https://', HTTPAdapter(max_retries=0))
        r = pac._transporte.request('GET', SERVIDOR + ruta, params=params,
            auth=pac._auth, verify=certifi.where(), timeout=10,
            allow_redirects=False, headers={'Accept': 'application/json'})
        if r.status_code != 200:
            raise ErrorPAC('CONSULTA_INCIERTA_NO_REENVIAR')
        # Evidencia privada, sin cabeceras/credenciales; no confirma emisión.
        datos = r.json()
        from uuid import uuid4
        guardar_nuevo(EXPEDIENTE / ('consulta-' + uuid4().hex + '.json'),
                      codificar(datos))
        return datos
    except (requests.RequestException, ValueError):
        raise ErrorPAC('CONSULTA_INCIERTA_NO_REENVIAR') from None
    finally:
        pac._transporte.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('accion', choices=['verificar', 'emitir', 'consultar', 'conciliar'])
    parser.add_argument('--autorizar')
    parser.add_argument('--sha256')
    parser.add_argument('--page', type=int, default=0)
    parser.add_argument('--id')
    parser.add_argument('--uuid')
    parser.add_argument('--xml', type=Path)
    args = parser.parse_args()
    try:
        if args.accion == 'verificar':
            validar_paquete()
            print('PASS JSON SHA256=' + SHA_JSON)
        elif args.accion == 'conciliar':
            validar_paquete(vigente=False)
            conciliar_evidencia(expediente=EXPEDIENTE,
                xml_timbrado=args.xml.read_bytes(), uuid=args.uuid,
                id_proveedor=args.id, folio=anterior.FOLIO)
            print('COTEJADO OFFLINE; pendiente revisión del proveedor; reserva permanente')
        else:
            if args.accion == 'emitir':
                validar_paquete()
                if args.autorizar != AUTORIZACION or args.sha256 != SHA_JSON:
                    raise ErrorPAC('AUTORIZACION_EXPLICITA_LIGADA_AL_JSON_REQUERIDA')
                if EXPEDIENTE.exists():
                    raise ErrorPAC('EXPEDIENTE_EXISTENTE_NO_REENVIAR')
            usuario = getpass('Usuario Sandbox (oculto): ')
            password = getpass('Contraseña Sandbox (oculta): ')
            if args.accion == 'emitir':
                r = emitir(autorizacion=args.autorizar, huella=args.sha256,
                           usuario=usuario, password=password)
                print('Resultado conservado. UUID=' + r.uuid)
            else:
                consultar_incierto(usuario=usuario, password=password,
                                   page=args.page, id_proveedor=args.id)
                print('Consulta conservada; revisar evidencia sin repetir POST')
    except Exception:
        raise SystemExit('BLOQUEADO/INCIERTO. Revisar expediente; no repetir POST.') from None


if __name__ == '__main__':
    main()
