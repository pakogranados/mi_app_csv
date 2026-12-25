"""Revision offline del portal. Sin persistencia, SQL, PAC ni autorizacion fiscal.

El expediente y el indice por folio son copias confiables del servidor.
Posesion mediante credencial opaca firmada. Estado solo en memoria: no publicar.
"""
from copy import deepcopy
import re
import hmac
from secrets import token_bytes, token_urlsafe
from threading import Lock
from time import monotonic

from services.caja_fiscal_validator import FiscalValidator
from services.cfdi_xml_service import generar_xml_cfdi


CAMPOS_RECEPTOR = ('rfc', 'nombre', 'domicilio_fiscal', 'regimen_fiscal', 'uso_cfdi')


class PortalOffline:
    def __init__(self, empresa_id, tickets=None, *, reloj=monotonic):
        if type(empresa_id) is not int or empresa_id <= 0:
            raise ValueError('Empresa de servidor requerida')
        self.empresa_id = empresa_id
        self._tickets = deepcopy(tickets or {})
        self._clave = token_bytes(32)
        self._reloj = reloj
        self._lock = Lock()
        self._credenciales = {}
        self._intentos = {}
        self._ventana = reloj()
        self._total = 0

    def emitir_token_posesion(self, folio, *, vigencia=300):
        """Solo canal confiable de entrega del ticket; nunca endpoint publico.

        Token portador: quien lo recibe puede consumirlo una sola vez, incluso
        si falla la revision fiscal. No acredita identidad del comprador.
        """
        if (type(folio) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', folio)
                or type(vigencia) is not int or not 1 <= vigencia <= 900):
            raise ValueError('Credencial no disponible')
        with self._lock:
            ahora = self._reloj()
            self._credenciales = {k: v for k, v in self._credenciales.items()
                                  if v[2] > ahora}
            t = self._tickets.get(folio, {})
            if (t.get('empresa_id') != self.empresa_id
                    or t.get('pagada') is not True or t.get('cancelada') is not False
                    or t.get('ocupada') is not False or len(self._credenciales) >= 1000):
                raise ValueError('Credencial no disponible')
            nonce = token_urlsafe(32)
            self._credenciales[nonce] = (self.empresa_id, folio, ahora + vigencia)
            firma = hmac.digest(self._clave, ('portal-posesion-v1:' + nonce).encode(), 'sha256').hex()
            return nonce + '.' + firma

    def _autorizar(self, entrada):
        # Un bloqueo protege contador y consumo: dos hilos no pueden reutilizarlo.
        with self._lock:
            ahora = self._reloj()
            if ahora - self._ventana >= 60:
                self._ventana, self._total, self._intentos = ahora, 0, {}
            folio = entrada.get('folio', '') if type(entrada) is dict else ''
            folio = folio if type(folio) is str and len(folio) <= 100 else ''
            self._total += 1
            if self._total > 100:
                return False
            self._intentos[folio] = self._intentos.get(folio, 0) + 1
            if self._intentos[folio] > 5:
                return False
            token = entrada.get('token_posesion', '') if type(entrada) is dict else ''
            if type(token) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{43}\.[0-9a-f]{64}', token):
                return False
            nonce, firma = token.split('.')
            esperada = hmac.digest(self._clave, ('portal-posesion-v1:' + nonce).encode(), 'sha256').hex()
            if not hmac.compare_digest(firma, esperada):
                return False
            registro = self._credenciales.get(nonce)
            if not registro or registro[:2] != (self.empresa_id, folio):
                return False
            del self._credenciales[nonce]
            return registro[2] > ahora

    def revisar(self, entrada):
        def resultado(ok, codigo):
            return dict(ok=ok, codigo=codigo, solicitud_registrada=False,
                        timbrado_habilitado=False)

        if not self._autorizar(entrada):
            return resultado(False, 'VALIDACION_NO_DISPONIBLE')
        if (type(entrada) is not dict or set(entrada) != {'folio', 'token_posesion', *CAMPOS_RECEPTOR}
                or any(type(v) is not str or not 0 < len(v) <= 254
                       or v != v.strip() for v in entrada.values())
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', entrada['folio'])):
            return resultado(False, 'VALIDACION_NO_DISPONIBLE')
        ticket = self._tickets.get(entrada['folio'])
        if (not ticket or ticket.get('empresa_id') != self.empresa_id
                or ticket.get('pagada') is not True
                or ticket.get('cancelada') is not False
                or ticket.get('ocupada') is not False):
            return resultado(False, 'VALIDACION_NO_DISPONIBLE')
        if not all(k in ticket for k in ('evidencia', 'datos_fiscales', 'expediente_fiscal')):
            return resultado(False, 'EXPEDIENTE_PENDIENTE')
        datos = deepcopy(ticket['datos_fiscales'])
        datos['receptor'] = {k: entrada[k] for k in CAMPOS_RECEPTOR}
        borrador = generar_xml_cfdi(ticket['evidencia'], self.empresa_id, datos,
            verificar_datos_fiscales=FiscalValidator(ticket['expediente_fiscal']))
        # No devolver XML, evidencia, importes ni identidades del almacenamiento.
        return resultado(borrador['ok'], 'REVISION_VALIDA_SIN_REGISTRO' if borrador['ok']
                         else 'DATOS_FISCALES_NO_VERIFICADOS')
