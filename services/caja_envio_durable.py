"""3O.20: puerto SQL optativo; requiere esquema autorizado, nunca lo crea.

La capacidad local de una sola invocación solo se entrega tras reservar+COMMIT.
No se reconstruye en reinicios: incluso RESERVADO exige conciliación entonces.
"""
from dataclasses import dataclass, asdict
from hashlib import sha256
import json

from services.cfdi_pac_service import (
    ErrorPAC, datos_respuesta_pac, reconstruir_respuesta_pac,
)


def canonico(valor):
    return json.dumps(valor, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False)


@dataclass(frozen=True)
class IdentidadEnvio:
    empresa: int
    documento: int
    clave: str
    hash_xml: str
    hash_json: str
    folio: str

    def validar(self):
        if (any(type(v) is not int or v <= 0 for v in (self.empresa, self.documento))
                or any(type(v) is not str or len(v) != 64
                       or any(c not in '0123456789abcdef' for c in v)
                       for v in (self.clave, self.hash_xml, self.hash_json))
                or type(self.folio) is not str or not 1 <= len(self.folio) <= 40):
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        return canonico(asdict(self))

    def cuerpo(self, xml):
        from services.cfdi_facturama_json import json_desde_xml
        self.validar()
        if type(xml) is not bytes or sha256(xml).hexdigest() != self.hash_xml:
            raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
        cuerpo = json_desde_xml(xml, folio=self.folio)
        if sha256(canonico(cuerpo).encode()).hexdigest() != self.hash_json:
            raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
        return cuerpo


class EnvioDurableSQL:
    def reservar_envio(self, identidad):
        congelada = identidad.validar()
        r = self.reservar(identidad.empresa, identidad.documento, identidad.clave,
                          identidad.hash_xml, _envio=congelada)
        with self._derechos_lock:
            self._derechos_envio.add((r['id'], congelada))
        return r

    def _contexto_envio(self, c, ident, identidad):
        congelada = identidad.validar()
        # Orden común: documento, clave, intento, extensión de envío.
        c.execute('SELECT uuid, estado_emision, xml FROM fiscal_documento '
                  'WHERE empresa_id=%s AND id=%s FOR UPDATE',
                  (identidad.empresa, identidad.documento))
        doc = c.fetchone()
        c.execute('SELECT documento_id, hash_xml FROM fiscal_pac_clave '
                  'WHERE empresa_id=%s AND clave_hash=%s FOR UPDATE',
                  (identidad.empresa, identidad.clave))
        alias = c.fetchone()
        c.execute('SELECT documento_id, hash_xml, respuesta FROM fiscal_pac_intento '
                  'WHERE empresa_id=%s AND id=%s FOR UPDATE', (identidad.empresa, ident))
        intento = c.fetchone()
        c.execute('SELECT identidad, estado FROM fiscal_pac_envio '
                  'WHERE empresa_id=%s AND intento_id=%s FOR UPDATE',
                  (identidad.empresa, ident))
        envio = c.fetchone()
        if (doc is None or alias is None or intento is None or envio is None
                or tuple(alias) != (identidad.documento, identidad.hash_xml)
                or tuple(intento[:2]) != (identidad.documento, identidad.hash_xml)
                or envio[0] != congelada):
            raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
        return doc, intento[2], envio[1]

    def iniciar_envio(self, solicitud):
        ident, identidad = solicitud
        congelada = identidad.validar()
        # Consumir ANTES de SQL: rollback, COMMIT ambiguo y reinicio no rearman.
        with self._derechos_lock:
            derecho = (ident, congelada)
            if derecho not in self._derechos_envio:
                raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
            self._derechos_envio.remove(derecho)
        with self._tx(durable=True) as c:
            doc, respuesta, estado = self._contexto_envio(c, ident, identidad)
            if doc[0] is not None or doc[1] != 'borrador' or respuesta is not None:
                raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
            identidad.cuerpo(doc[2])
            c.execute("UPDATE fiscal_pac_envio SET estado='ENVIO_INICIADO' "
                      "WHERE empresa_id=%s AND intento_id=%s AND identidad=%s "
                      "AND estado='RESERVADO'",
                      (identidad.empresa, ident, congelada))
            if estado != 'RESERVADO' or c.rowcount != 1:
                raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
        return True  # _tx ya confirmó COMMIT; jamás retornar desde el with.

    def incierto_envio(self, solicitud, codigo):
        ident, identidad = solicitud
        with self._tx(durable=True) as c:
            _, _, estado = self._contexto_envio(c, ident, identidad)
            if estado not in ('ENVIO_INICIADO', 'RESULTADO_DESCONOCIDO'):
                return
            c.execute("UPDATE fiscal_pac_envio SET estado='RESULTADO_DESCONOCIDO' "
                      "WHERE empresa_id=%s AND intento_id=%s AND identidad=%s "
                      "AND estado='ENVIO_INICIADO'",
                      (identidad.empresa, ident, identidad.validar()))
            c.execute("UPDATE fiscal_pac_intento SET estado='resultado_desconocido', "
                      "error_codigo='R20_CONTROL_DURABLE' "
                      "WHERE empresa_id=%s AND id=%s AND respuesta IS NULL "
                      "AND estado='en_proceso'", (identidad.empresa, ident))

    def confirmar_envio(self, solicitud, respuesta):
        ident, identidad = solicitud
        if respuesta.simulado or respuesta.xml_timbrado is None:
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
        datos = datos_respuesta_pac(respuesta)
        verificar = self._verificar_evidencia_pac
        if (verificar is None or respuesta.proveedor != 'facturama'
                or verificar(solicitud, respuesta) is not True):
            raise ErrorPAC('EVIDENCIA_PAC_NO_ACREDITADA')
        from services.cfdi_xml_timbrado import validar_xml_timbrado
        with self._tx(durable=True) as c:
            doc, previa, estado = self._contexto_envio(c, ident, identidad)
            if estado == 'RESULTADO_CONFIRMADO':
                if previa is None or reconstruir_respuesta_pac(json.loads(previa)) != respuesta:
                    raise ErrorPAC('UUID_NO_CORRESPONDE')
                return
            if estado not in ('ENVIO_INICIADO', 'RESULTADO_DESCONOCIDO'):
                raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
            cuerpo = identidad.cuerpo(doc[2])
            validar_xml_timbrado(respuesta.xml_timbrado, respuesta.uuid, cuerpo=cuerpo)
            # Siempre confirmación fiscal conjunta, incluso si vincular_caja=False.
            self._confirmar_documento(c, identidad.empresa, ident, respuesta, cuerpo=cuerpo)
            c.execute("UPDATE fiscal_pac_intento SET estado='completada', uuid=%s, "
                      "respuesta=%s, error_codigo=NULL WHERE empresa_id=%s AND id=%s",
                      (respuesta.uuid, json.dumps(datos), identidad.empresa, ident))
            c.execute("UPDATE fiscal_pac_envio SET estado='RESULTADO_CONFIRMADO' "
                      "WHERE empresa_id=%s AND intento_id=%s AND identidad=%s "
                      "AND estado IN ('ENVIO_INICIADO','RESULTADO_DESCONOCIDO')",
                      (identidad.empresa, ident, identidad.validar()))
            if c.rowcount != 1:
                raise ErrorPAC('PERSISTENCIA_PAC_INCIERTA')

    def estado_envio(self, solicitud):
        ident, identidad = solicitud
        with self._tx(durable=True) as c:
            _, _, estado = self._contexto_envio(c, ident, identidad)
        return dict(estado=estado, reenviar=False,
                    accion='CONCILIAR' if estado != 'RESULTADO_CONFIRMADO' else 'CONSULTAR')

    def contexto_conciliacion_envio(self, solicitud):
        ident, identidad = solicitud
        with self._tx(durable=True) as c:
            doc, previa, estado = self._contexto_envio(c, ident, identidad)
            if estado not in ('ENVIO_INICIADO', 'RESULTADO_DESCONOCIDO'):
                raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
            return identidad.cuerpo(doc[2])


class PuertoEnvio:
    """Puente al contrato 3O.19, sin fingir una reserva nueva."""
    def __init__(self, repositorio):
        self.repositorio = repositorio

    def iniciar_envio(self, solicitud):
        return self.repositorio.iniciar_envio(solicitud)

    def confirmar(self, solicitud, respuesta):
        return self.repositorio.confirmar_envio(solicitud, respuesta)

    def marcar_incierto(self, solicitud, codigo):
        return self.repositorio.incierto_envio(solicitud, codigo)
