"""Adaptador Sandbox aislado; no se registra en Flask ni en ServicioPAC.

El constructor no abre conexiones. El llamador aporta traducción XML -> JSON,
resolución UUID -> Id de Facturama y almacén de intentos. El almacén en memoria
solo protege la vida de ese objeto: no habilitar red sin reserva durable externa.
Formatos cotejados con documentación pública; integración real deshabilitada.
"""
from hashlib import sha256
from dataclasses import replace
import math
from time import monotonic
from urllib.parse import quote

import certifi
import requests
from requests.auth import HTTPBasicAuth

from services.cfdi_pac_service import (
    Ambiente, ErrorPAC, RespuestaPAC, validar_uuid, emitir_con_reserva,
    datos_respuesta_pac,
)


class FacturamaAdapter:
    ambiente = Ambiente.PRUEBAS
    simulado = False
    servidor = 'https://apisandbox.facturama.mx'

    def __init__(self, *, usuario, password, preparar_emision, resolver_id,
                 almacen, transporte=None):
        if (not all(type(v) is str and v.strip() for v in (usuario, password))
                or ':' in usuario):
            raise ErrorPAC('CREDENCIALES_EXTERNAS_REQUERIDAS')
        self._auth = HTTPBasicAuth(usuario, password)
        self._preparar = preparar_emision
        self._resolver = resolver_id
        self._almacen = almacen
        if transporte is None:
            transporte = requests.Session()
            transporte.trust_env = False
        self._transporte = transporte

    @staticmethod
    def _timeout(timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ErrorPAC('TIMEOUT_INVALIDO')

    def _request(self, metodo, ruta, timeout, **kwargs):
        self._timeout(timeout)
        codigo = None
        inicio = monotonic()
        try:
            r = self._transporte.request(
                metodo, self.servidor + ruta, auth=self._auth,
                verify=certifi.where(), timeout=timeout, allow_redirects=False,
                headers={'Accept': 'application/json'}, **kwargs)
            if monotonic() - inicio > timeout:
                raise TimeoutError
            if r.status_code == 404 and metodo == 'GET':
                return None
            if not 200 <= r.status_code < 300:
                codigo = 'PAC_HTTP_RESULTADO_INCIERTO'
            else:
                datos = r.json()
                if type(datos) is dict:
                    return datos
                codigo = 'RESPUESTA_PAC_INVALIDA'
        except (requests.Timeout, TimeoutError):
            codigo = 'PAC_TIMEOUT_RESULTADO_INCIERTO'
        except Exception:
            codigo = 'PAC_ERROR_RESULTADO_INCIERTO'
        raise ErrorPAC(codigo)

    def _unico(self, identidad, contenido, ejecutar):
        # Reserva ANTES de red; todo fallo conserva la reserva sin respuesta.
        with self._almacen.lock:
            anterior = self._almacen.intentos.get(identidad)
            if anterior is not None and anterior[0] != contenido:
                raise ErrorPAC('CLAVE_IDEMPOTENCIA_CONFLICTO')
            registro = anterior or self._almacen.intentos.get(contenido)
            if registro is not None:
                self._almacen.intentos[identidad] = registro
                if registro[1] is None:
                    raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
                return registro[1]
            registro = [contenido, None]
            self._almacen.intentos[identidad] = registro
            self._almacen.intentos[contenido] = registro
        respuesta = ejecutar()
        with self._almacen.lock:
            registro[1] = respuesta
        return respuesta

    def timbrar(self, xml, *, clave, timeout, empresa_id=None, documento_id=None,
                solicitud_durable=None):
        self._timeout(timeout)
        if type(xml) is not bytes or not xml or type(clave) is not str or not 1 <= len(clave) <= 128:
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        codigo = None
        try:
            cuerpo = self._preparar(xml)
        except Exception:
            codigo = 'TRADUCCION_FACTURAMA_INVALIDA'
        if codigo:
            raise ErrorPAC(codigo)
        if type(cuerpo) is not dict or not cuerpo:
            raise ErrorPAC('TRADUCCION_FACTURAMA_INVALIDA')

        def emitir():
            datos = self._request('POST', '/api-lite/4/cfdis', timeout, json=cuerpo)
            if solicitud_durable is not None:
                try:
                    return self.consultar_envio_por_id(
                        solicitud_durable, remoto=datos['Id'],
                        uuid=datos['TaxStamp']['Uuid'].upper(), timeout=timeout)
                except Exception:
                    raise ErrorPAC('RESPUESTA_PAC_INVALIDA') from None
            codigo = None
            try:
                uuid = datos['TaxStamp']['Uuid'].upper()
                validar_uuid(uuid)
                r = RespuestaPAC(uuid, 'vigente', simulado=False,
                                 proveedor='facturama', id_proveedor=datos['Id'],
                                 xml_timbrado=self._xml(datos['XmlBase64'], uuid, cuerpo))
                self._cotejar_timbre(datos['TaxStamp'], r.xml_timbrado)
                if ('Complement' in datos and
                        datos['Complement']['TaxStamp']['Uuid'].upper() != uuid):
                    raise ValueError
                datos_respuesta_pac(r)
                return r
            except Exception:
                codigo = 'RESPUESTA_PAC_INVALIDA'
            raise ErrorPAC(codigo)

        if solicitud_durable is not None:
            from services.caja_envio_durable import PuertoEnvio
            from services.caja_envio_3o19 import enviar_reservado
            _, identidad = solicitud_durable
            if ((empresa_id, documento_id, sha256(f'{empresa_id}:{clave}'.encode()).hexdigest())
                    != (identidad.empresa, identidad.documento, identidad.clave)
                    or identidad.cuerpo(xml) != cuerpo):
                raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
            return enviar_reservado(PuertoEnvio(self._almacen), solicitud_durable, emitir)

        if hasattr(self._almacen, 'reservar'):
            # Misma reserva/confirmación que ServicioPAC, sin habilitarlo para PAC real.
            identidad = sha256(f'{empresa_id}:{clave}'.encode()).hexdigest()
            return emitir_con_reserva(self._almacen, empresa_id, documento_id,
                identidad, sha256(xml).hexdigest(), emitir)
        return self._unico(('facturama-emision-clave', sha256(clave.encode()).hexdigest()),
                           ('facturama-emision-xml', sha256(xml).hexdigest()), emitir)

    @staticmethod
    def _xml(valor, uuid, cuerpo):
        from services.cfdi_xml_timbrado import decodificar_xml, validar_xml_timbrado
        return validar_xml_timbrado(decodificar_xml(valor), uuid, cuerpo=cuerpo)

    @staticmethod
    def _cotejar_timbre(datos, xml):
        from lxml import etree
        t = etree.fromstring(xml).find(
            './/{http://www.sat.gob.mx/TimbreFiscalDigital}TimbreFiscalDigital')
        campos = dict(Version='Version', Date='FechaTimbrado', CfdiSign='SelloCFD',
                      SatCertNumber='NoCertificadoSAT', SatSign='SelloSAT',
                      RfcProvCertif='RfcProvCertif')
        if any(datos[k] != t.get(v) for k, v in campos.items() if k in datos):
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA')

    def consultar_envio_por_id(self, solicitud, *, remoto, uuid, timeout):
        """Fuente interna GET: contexto durable original, consulta y XML separados.

        Id/UUID proceden del POST de esta solicitud o de conciliacion acreditada.
        No confirma ni libera reservas. No se expone como entrada HTTP.
        """
        self._timeout(timeout)
        cuerpo = self._almacen.contexto_conciliacion_envio(solicitud)
        validar_uuid(uuid)
        if (type(remoto) is not str or not 1 <= len(remoto) <= 256
                or remoto.strip() != remoto or any(ord(c) < 32 for c in remoto)):
            raise ErrorPAC('FACTURAMA_ID_NO_DISPONIBLE')
        datos = self._request('GET', '/api-lite/cfdis/' + quote(remoto, safe=''), timeout)
        archivo = self._request('GET', '/cfdi/xml/issuedLite/' + quote(remoto, safe=''), timeout)
        try:
            if datos['Id'] != remoto or datos['Status'] != 'active':
                raise ValueError
            timbres = [datos[k]['TaxStamp'] if k == 'Complement' else datos[k]
                       for k in ('TaxStamp', 'Complement') if k in datos]
            if not timbres or any(t['Uuid'].upper() != uuid for t in timbres):
                raise ValueError
            if (archivo['ContentEncoding'] != 'base64' or archivo['ContentType'] != 'xml'
                    or type(archivo['ContentLength']) is not int):
                raise ValueError
            xml = self._xml(archivo['Content'], uuid, cuerpo)
            if archivo['ContentLength'] != len(xml):
                raise ValueError
            for t in timbres:
                self._cotejar_timbre(t, xml)
            if 'XmlBase64' in datos and self._xml(datos['XmlBase64'], uuid, cuerpo) != xml:
                raise ValueError
            r = RespuestaPAC(uuid, 'vigente', simulado=False, proveedor='facturama',
                             id_proveedor=remoto, xml_timbrado=xml)
            datos_respuesta_pac(r)
            return r
        except Exception:
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA') from None

    def verificar_envio_pac(self, solicitud, respuesta, *, timeout=10):
        """Puerto para RepositorioPAC: confirma solo evidencia GET coincidente."""
        try:
            return self.consultar_envio_por_id(solicitud, remoto=respuesta.id_proveedor,
                uuid=respuesta.uuid, timeout=timeout) == respuesta
        except Exception:
            return False

    def conciliar_envio(self, solicitud, *, evidencia_verificada, timeout):
        """Evidencia de fuente confiable ligada a identidad; solo GET, nunca POST.

        evidencia_verificada es un puerto interno autenticado, nunca input HTTP.
        Devuelve (Id remoto, UUID) acreditados para esta solicitud exacta.
        """
        self._timeout(timeout)
        remoto, uuid = evidencia_verificada(solicitud)
        r = self.consultar_envio_por_id(solicitud, remoto=remoto, uuid=uuid, timeout=timeout)
        self._almacen.confirmar_envio(solicitud, r)
        return r

    def recuperar_xml(self, uuid, *, empresa_id, documento_id, xml_original, timeout):
        """Solo GET; asociación durable y huella original antes de usar la red."""
        self._timeout(timeout)
        validar_uuid(uuid)
        if (any(type(v) is not int or v <= 0 for v in (empresa_id, documento_id))
                or type(xml_original) is not bytes or not xml_original):
            raise ErrorPAC('DOCUMENTO_INVALIDO')
        contexto = self._almacen.contexto_facturama(
            empresa_id, documento_id, uuid, sha256(xml_original).hexdigest())
        r = contexto['respuesta']
        datos_respuesta_pac(r)
        if r.uuid != uuid or r.proveedor != 'facturama' or r.simulado:
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
        codigo = None
        try:
            cuerpo = self._preparar(xml_original)
            if type(cuerpo) is not dict or not cuerpo:
                raise ValueError
        except Exception:
            codigo = 'TRADUCCION_FACTURAMA_INVALIDA'
        if codigo:
            raise ErrorPAC(codigo)
        ruta = '/cfdi/xml/issuedLite/' + quote(r.id_proveedor, safe='')
        datos = self._request('GET', ruta, timeout)
        try:
            if (type(datos) is not dict or datos['ContentEncoding'] != 'base64'
                    or datos['ContentType'] != 'xml'
                    or type(datos['ContentLength']) is not int
                    or datos['ContentLength'] <= 0):
                raise ValueError
            xml = self._xml(datos['Content'], uuid, cuerpo)
            if datos['ContentLength'] != len(xml):
                raise ValueError
            if r.xml_timbrado is not None and r.xml_timbrado != xml:
                raise ValueError
        except Exception:
            pass
        else:
            nuevo = replace(r, xml_timbrado=xml)
            self._almacen.confirmar(empresa_id, contexto['id'], nuevo)
            return nuevo
        raise ErrorPAC('XML_TIMBRADO_INVALIDO')

    def _ruta(self, uuid):
        validar_uuid(uuid)
        codigo = None
        try:
            identificador = self._resolver(uuid)
        except Exception:
            codigo = 'FACTURAMA_ID_NO_DISPONIBLE'
        if codigo:
            raise ErrorPAC(codigo)
        if (type(identificador) is not str or not identificador or len(identificador) > 256
                or identificador != identificador.strip()
                or any(ord(c) < 32 for c in identificador)):
            raise ErrorPAC('FACTURAMA_ID_NO_DISPONIBLE')
        return '/api-lite/cfdis/' + quote(identificador, safe='')

    def consultar(self, uuid, *, timeout):
        self._timeout(timeout)
        ruta = self._ruta(uuid)
        datos = self._request('GET', ruta, timeout)
        if datos is None:
            return RespuestaPAC(uuid, 'no_encontrado', simulado=False)
        codigo = None
        try:
            if (datos['Complement']['TaxStamp']['Uuid'].upper() != uuid
                    or ('TaxStamp' in datos and datos['TaxStamp']['Uuid'].upper() != uuid)
                    or '/api-lite/cfdis/' + quote(datos['Id'], safe='') != ruta):
                raise ValueError
            estado = {'active': 'vigente', 'cancel': 'cancelado',
                      'canceled': 'cancelado'}[datos['Status']]
            xml = None
            if 'XmlBase64' in datos:
                xml = self._xml(datos['XmlBase64'], uuid, None)
                self._cotejar_timbre(datos['Complement']['TaxStamp'], xml)
                if 'TaxStamp' in datos:
                    self._cotejar_timbre(datos['TaxStamp'], xml)
            return RespuestaPAC(uuid, estado, simulado=False,
                                proveedor='facturama', id_proveedor=datos['Id'],
                                xml_timbrado=xml)
        except Exception:
            codigo = 'RESPUESTA_PAC_INVALIDA'
        raise ErrorPAC(codigo)

    def cancelar(self, uuid, *, motivo, timeout):
        self._timeout(timeout)
        ruta = self._ruta(uuid)
        if motivo not in ('02', '03', '04'):
            raise ErrorPAC('MOTIVO_NO_SOPORTADO')
        if hasattr(self._almacen, 'reservar'):
            raise ErrorPAC('CANCELACION_DURABLE_NO_PREPARADA')

        def cancelar():
            datos = self._request('DELETE', ruta, timeout, params={'motive': motivo})
            if (type(datos.get('Uuid')) is not str
                    or datos['Uuid'].upper() != uuid
                    or datos.get('Status') != 'canceled'):
                raise ErrorPAC('PAC_CANCELACION_RESULTADO_INCIERTO')
            # La aceptación de la solicitud no acredita cancelación definitiva.
            respuesta = self.consultar(uuid, timeout=timeout)
            if respuesta.estado != 'cancelado':
                raise ErrorPAC('PAC_CANCELACION_RESULTADO_INCIERTO')
            return respuesta

        return self._unico(('facturama-cancelacion', uuid),
                           ('facturama-cancelacion-motivo', uuid, motivo), cancelar)
