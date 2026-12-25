"""DB-API MariaDB; infraestructura preparada, sin conexión/configuración global.

La fábrica inyectada entrega conexión NUEVA, autocommit=False, sin transacción
ajena. No instanciar contra miapp. SQL 003 pendiente de autorización.
Cada método posee su transacción; nunca se mantiene un lock durante la red.
"""
from contextlib import contextmanager
from dataclasses import replace
import json
from functools import wraps

from services.cfdi_pac_service import ErrorPAC, validar_uuid
from services.cfdi_pac_service import datos_respuesta_pac, reconstruir_respuesta_pac


def _sanear(metodo):
    @wraps(metodo)
    def ejecutar(*args, **kwargs):
        codigo = None
        try:
            return metodo(*args, **kwargs)
        except ErrorPAC as error:
            codigo = str(error)
        except Exception:
            codigo = 'PERSISTENCIA_PAC_INCIERTA'
        # Fuera del manejador: contextlib puede adjuntar la excepción original.
        raise ErrorPAC(codigo)
    return ejecutar


from services.caja_envio_durable import EnvioDurableSQL


class RepositorioPAC(EnvioDurableSQL):
    def __init__(self, conectar, *, vincular_caja=False, verificar_evidencia_pac=None):
        self._conectar = conectar
        # Puerto interno de confianza; nunca un booleano recibido del cliente.
        self._verificar_evidencia_pac = verificar_evidencia_pac
        self.vincular_caja = vincular_caja
        self._derechos_envio = set()
        from threading import Lock
        self._derechos_lock = Lock()

    @contextmanager
    def _tx(self, *, durable=False):
        conexion = cursor = None
        codigo = None
        try:
            conexion = self._conectar()
            if self.vincular_caja or durable:
                getter = getattr(conexion, 'get_autocommit', None)
                auto = getter() if callable(getter) else getattr(conexion, 'autocommit', None)
                if auto is not False and not (type(auto) is int and auto == 0):
                    raise ErrorPAC('TRANSACCION_FISCAL_REQUERIDA')
            iniciar = getattr(conexion, 'begin', None)
            if not callable(iniciar):
                iniciar = conexion.start_transaction
            iniciar()
            cursor = conexion.cursor()
            yield cursor
            conexion.commit()
        except Exception as error:
            codigo = str(error) if isinstance(error, ErrorPAC) else 'PERSISTENCIA_PAC_INCIERTA'
            if conexion is not None:
                try:
                    conexion.rollback()
                except Exception:
                    pass
        finally:
            for recurso in (cursor, conexion):
                if recurso is not None:
                    try:
                        recurso.close()
                    except Exception:
                        pass
        if codigo:
            raise ErrorPAC(codigo)

    @_sanear
    def reservar(self, empresa, documento, clave, huella, *, _envio=None):
        with self._tx(durable=_envio is not None) as c:
            # Serializa reservas del mismo documento, aun usando claves distintas.
            c.execute('SELECT uuid, estado_emision FROM fiscal_documento '
                      'WHERE empresa_id=%s AND id=%s FOR UPDATE', (empresa, documento))
            doc = c.fetchone()
            if doc is None:
                raise ErrorPAC('DOCUMENTO_NO_ENCONTRADO')
            c.execute('SELECT documento_id, hash_xml FROM fiscal_pac_clave '
                      'WHERE empresa_id=%s AND clave_hash=%s FOR UPDATE', (empresa, clave))
            alias = c.fetchone()
            if alias is not None and tuple(alias) != (documento, huella):
                raise ErrorPAC('CLAVE_IDEMPOTENCIA_CONFLICTO')
            c.execute('SELECT id, documento_id, hash_xml, respuesta FROM fiscal_pac_intento '
                      'WHERE empresa_id=%s AND (documento_id=%s OR hash_xml=%s) FOR UPDATE',
                      (empresa, documento, huella))
            filas = c.fetchall()
            if filas:
                if len(filas) != 1 or tuple(filas[0][1:3]) != (documento, huella):
                    raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
                ident, _, _, respuesta = filas[0]
                nueva = False
            else:
                if doc[0] is not None or doc[1] != 'borrador':
                    raise ErrorPAC('DOCUMENTO_NO_RESERVABLE')
                c.execute("INSERT INTO fiscal_pac_intento "
                          "(empresa_id, documento_id, hash_xml, estado, fecha_actualizacion) "
                          "VALUES (%s,%s,%s,'en_proceso',UTC_TIMESTAMP(6))",
                          (empresa, documento, huella))
                ident, respuesta, nueva = c.lastrowid, None, True
            if _envio is not None:
                if not nueva:
                    raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
                c.execute("UPDATE fiscal_pac_intento SET error_codigo='R20_CONTROL_DURABLE' "
                          "WHERE empresa_id=%s AND id=%s", (empresa, ident))
                c.execute("INSERT INTO fiscal_pac_envio "
                          "(empresa_id,intento_id,identidad,estado) VALUES (%s,%s,%s,'RESERVADO')",
                          (empresa, ident, _envio))
            if alias is None:
                c.execute('INSERT INTO fiscal_pac_clave '
                          '(empresa_id, clave_hash, documento_id, hash_xml) VALUES (%s,%s,%s,%s)',
                          (empresa, clave, documento, huella))
            r = None
            if respuesta is not None:
                datos = json.loads(respuesta)
                r = reconstruir_respuesta_pac(datos)
        return dict(id=ident, nueva=nueva, respuesta=r)

    @_sanear
    def leer_intento(self, empresa, documento, huella):
        """Consulta por identidad completa; no reserva, crea alias ni reenvia."""
        with self._tx() as c:
            c.execute('SELECT id, documento_id, hash_xml, estado, respuesta '
                      'FROM fiscal_pac_intento WHERE empresa_id=%s '
                      'AND (documento_id=%s OR hash_xml=%s)',
                      (empresa, documento, huella))
            filas = c.fetchall()
            if not filas:
                return None
            if len(filas) != 1 or tuple(filas[0][1:3]) != (documento, huella):
                raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
            ident, _, _, estado, respuesta = filas[0]
            return dict(intento_id=ident, documento_id=documento,
                        empresa_id=empresa, hash_xml=huella, estado=estado,
                        respuesta=(reconstruir_respuesta_pac(json.loads(respuesta))
                                   if respuesta is not None else None))

    @_sanear
    def marcar_incierto(self, empresa, ident, codigo):
        # Lista cerrada: nunca persistir texto de una excepción del driver/PAC.
        seguros = {'PAC_TIMEOUT_RESULTADO_INCIERTO', 'PAC_ERROR_RESULTADO_INCIERTO',
                   'RESPUESTA_PAC_INVALIDA', 'UUID_INVALIDO', 'UUID_NO_CORRESPONDE'}
        codigo = codigo if codigo in seguros else 'PAC_ERROR_RESULTADO_INCIERTO'
        with self._tx() as c:
            c.execute("UPDATE fiscal_pac_intento SET estado='resultado_desconocido', "
                      "error_codigo=%s, fecha_actualizacion=UTC_TIMESTAMP(6) "
                      "WHERE empresa_id=%s AND id=%s AND estado='en_proceso' "
                      "AND (error_codigo IS NULL OR error_codigo<>'R20_CONTROL_DURABLE')",
                      (codigo, empresa, ident))
            if self.vincular_caja:
                c.execute("UPDATE fiscal_documento d JOIN fiscal_pac_intento i "
                          "ON i.empresa_id=d.empresa_id AND i.documento_id=d.id "
                          "SET d.estado_emision='en_proceso', d.resultado_emision='desconocido' "
                          "WHERE i.empresa_id=%s AND i.id=%s "
                          "AND i.estado='resultado_desconocido' AND d.uuid IS NULL",
                          (empresa, ident))

    @_sanear
    def verificar_conciliable(self, empresa, ident):
        with self._tx() as c:
            c.execute('SELECT id FROM fiscal_pac_intento WHERE empresa_id=%s AND id=%s',
                      (empresa, ident))
            if c.fetchone() is None:
                raise ErrorPAC('SOLICITUD_NO_ENCONTRADA')

    @_sanear
    def pendientes(self, empresa):
        """Incluye reservas de procesos vivos: nunca concede derecho a reenviar."""
        if type(empresa) is not int or empresa <= 0:
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        with self._tx() as c:
            c.execute("SELECT id, documento_id, estado, error_codigo FROM fiscal_pac_intento "
                      "WHERE empresa_id=%s AND estado IN "
                      "('en_proceso','resultado_desconocido') ORDER BY id LIMIT 100",
                      (empresa,))
            filas = c.fetchall()
        return filas

    @_sanear
    def confirmar(self, empresa, ident, respuesta):
        datos = datos_respuesta_pac(respuesta)
        if self.vincular_caja and (respuesta.simulado or respuesta.xml_timbrado is None):
            raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
        with self._tx() as c:
            c.execute('SELECT respuesta, error_codigo FROM fiscal_pac_intento '
                      'WHERE empresa_id=%s AND id=%s FOR UPDATE', (empresa, ident))
            fila = c.fetchone()
            if fila is None:
                raise ErrorPAC('SOLICITUD_NO_ENCONTRADA')
            if fila[1] == 'R20_CONTROL_DURABLE':
                raise ErrorPAC('CONTROL_DURABLE_REQUERIDO')
            if fila[0] is not None:
                previa = reconstruir_respuesta_pac(json.loads(fila[0]))
                if (previa != respuesta and not (
                        previa.xml_timbrado is None
                        and replace(respuesta, xml_timbrado=None) == previa)):
                    raise ErrorPAC('UUID_NO_CORRESPONDE')
            if self.vincular_caja:
                self._confirmar_documento(c, empresa, ident, respuesta)
            c.execute("UPDATE fiscal_pac_intento SET estado='completada', uuid=%s, "
                      "respuesta=%s, error_codigo=NULL, fecha_actualizacion=UTC_TIMESTAMP(6) "
                      "WHERE empresa_id=%s AND id=%s",
                      (respuesta.uuid, json.dumps(datos),
                       empresa, ident))

    def _confirmar_documento(self, c, empresa, ident, respuesta, *, cuerpo=None):
        """Misma transaccion que el intento; Id remoto queda en respuesta JSON."""
        from hashlib import sha256
        from services.cfdi_facturama_json import json_desde_xml
        from services.cfdi_xml_timbrado import validar_xml_timbrado
        c.execute('SELECT d.id, d.uuid, d.xml, t.ticket_id, i.hash_xml '
                  'FROM fiscal_pac_intento i JOIN fiscal_documento d '
                  'ON d.empresa_id=i.empresa_id AND d.id=i.documento_id '
                  'JOIN fiscal_ticket_ocupacion o ON o.empresa_id=d.empresa_id '
                  'AND o.documento_id=d.id JOIN fiscal_ticket t '
                  'ON t.empresa_id=o.empresa_id AND t.id=o.ticket_fiscal_id '
                  'WHERE i.empresa_id=%s AND i.id=%s FOR UPDATE', (empresa, ident))
        filas = c.fetchall()
        if len(filas) != 1:
            raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
        documento, uuid, original, venta, huella = filas[0]
        if uuid is not None:
            if uuid != respuesta.uuid or original != respuesta.xml_timbrado:
                raise ErrorPAC('UUID_NO_CORRESPONDE')
            return
        if sha256(original).hexdigest() != huella:
            raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
        validar_xml_timbrado(respuesta.xml_timbrado, respuesta.uuid,
            cuerpo=(cuerpo if cuerpo is not None else
                    json_desde_xml(original, folio=f'caja_sys:{empresa}:{venta}')))
        c.execute("UPDATE fiscal_documento SET uuid=%s, xml=%s, hash_xml=%s, "
                  "estado_emision='timbrado', resultado_emision='confirmado' "
                  "WHERE empresa_id=%s AND id=%s AND uuid IS NULL",
                  (respuesta.uuid, respuesta.xml_timbrado,
                   sha256(respuesta.xml_timbrado).hexdigest(), empresa, documento))

    @_sanear
    def contexto_facturama(self, empresa, documento, uuid, huella):
        """Vincula empresa/documento/hash original/UUID/Id en una misma fila."""
        validar_uuid(uuid)
        if (any(type(v) is not int or v <= 0 for v in (empresa, documento))
                or type(huella) is not str or len(huella) != 64
                or any(c not in '0123456789abcdef' for c in huella)):
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        with self._tx() as c:
            c.execute("SELECT id, respuesta FROM fiscal_pac_intento "
                      "WHERE empresa_id=%s AND documento_id=%s AND uuid=%s "
                      "AND hash_xml=%s AND estado='completada'",
                      (empresa, documento, uuid, huella))
            filas = c.fetchall()
            if len(filas) != 1 or filas[0][1] is None:
                raise ErrorPAC('DOCUMENTO_O_CONTENIDO_CONFLICTO')
            ident, datos = filas[0]
            r = reconstruir_respuesta_pac(json.loads(datos))
            if r.uuid != uuid or r.proveedor != 'facturama' or r.simulado:
                raise ErrorPAC('RESPUESTA_PAC_INVALIDA')
        return dict(id=ident, respuesta=r)

    @_sanear
    def resolver_id_facturama(self, empresa, uuid):
        """Resolución aislada por empresa; nunca utiliza UUID como Id remoto."""
        validar_uuid(uuid)
        if type(empresa) is not int or empresa <= 0:
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        with self._tx() as c:
            c.execute('SELECT respuesta FROM fiscal_pac_intento '
                      'WHERE empresa_id=%s AND uuid=%s AND estado=\'completada\'',
                      (empresa, uuid))
            fila = c.fetchone()
            if fila is None or fila[0] is None:
                raise ErrorPAC('FACTURAMA_ID_NO_DISPONIBLE')
            r = reconstruir_respuesta_pac(json.loads(fila[0]))
            if r.uuid != uuid or r.proveedor != 'facturama':
                raise ErrorPAC('FACTURAMA_ID_NO_DISPONIBLE')
            return r.id_proveedor
