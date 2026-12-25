"""Preparación privada e inerte. No conecta, migra, registra ni instala rutas.

La fábrica inyectada entrega conexiones NUEVAS, autocommit=False, cursor tuple.
Todos los escritores deben bloquear primero caja_ventas y después afc_codigo.
"""
from contextlib import contextmanager
import secrets

from services.autofacturacion_comercial_10f import AdaptadorComercial, EntregaPrivada
from services.autofacturacion_etapa7 import LectorTicketsERP
from services.autofacturacion_etapa8 import ResolverFolioCaja
from services.autofacturacion_etapa10d import formato_ticket


def lector_comercial(politica):
    """Pago: fila de cobro Caja Sys, NO forma_pago ni bandera del navegador.

    No acredita liquidación bancaria externa. Sucursal histórica de evidencia;
    valida total/fecha, ocupación y plazo SQL con los componentes existentes.
    """
    lector = LectorTicketsERP(autorizar=lambda e: e == politica.empresa,
        resolver=ResolverFolioCaja(), plazo=politica.evaluar,
        fiscales=lambda *_: {})
    return lambda cur, folio: lector(cur, politica.empresa, folio)


class AdaptadorCierre(AdaptadorComercial):
    def cancelar_en_transaccion(self, conn, cur, folio):
        self.acreditar_conexion(conn, cur)
        # No exige elegibilidad: también permite cancelar tras vencimiento.
        if not folio.isascii() or not folio.isdecimal() or str(int(folio)) != folio:
            raise ValueError('Folio incompatible')
        empresa = self.formato.politica.empresa
        cur.execute('SELECT id FROM caja_ventas WHERE empresa_id=%s AND id=%s FOR UPDATE',
                    (empresa, int(folio)))
        if cur.fetchone() is None:
            raise ValueError('Venta inexistente')
        cur.execute('SELECT huella FROM afc_codigo WHERE empresa=%s AND folio=%s FOR UPDATE',
                    (empresa, folio))
        cur.fetchone()
        cur.execute("UPDATE afc_codigo SET estado='revocado' WHERE empresa=%s AND folio=%s",
                    (empresa, folio))
        cur.execute('UPDATE caja_ventas SET cancelada=1 WHERE empresa_id=%s AND id=%s',
                    (empresa, int(folio)))

    def reemitir_en_transaccion(self, conn, cur, folio, expediente, operador):
        """Permiso persistido por autoridad separada; consumo y revocación atómicos."""
        self.acreditar_conexion(conn, cur)
        reglas = self._reglas(cur)
        v = reglas._ticket(folio)  # bloqueo común de venta antes del código
        cur.execute('SELECT version,huella,clave_id,estado,empresa,sucursal,venta,folio,evidencia,vence FROM afc_codigo '
                    'WHERE empresa=%s AND folio=%s FOR UPDATE', (v[0], folio))
        anterior = cur.fetchone()
        if not anterior or anterior[3] != 'activo' or tuple(anterior[4:]) != v:
            raise ValueError('Reemision no disponible')
        version, huella, clave = anterior[:3]
        cur.execute('SELECT motivo,evidencia FROM afc_permiso WHERE expediente=%s '
                    'AND empresa=%s AND folio=%s AND version=%s AND operador=%s '
                    'AND consumido=0 AND vence_utc>UTC_TIMESTAMP(6) FOR UPDATE',
                    (expediente, v[0], folio, version, operador))
        permiso = cur.fetchone()
        if permiso is None:
            raise ValueError('Reemision no autorizada')
        cur.execute('UPDATE afc_permiso SET consumido=1 WHERE expediente=%s AND consumido=0',
                    (expediente,))
        if cur.rowcount != 1:
            raise ValueError('Permiso consumido')
        cur.execute('INSERT INTO afc_revocado VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,UTC_TIMESTAMP(6))',
                    (huella, v[0], folio, version, clave, expediente, operador, *permiso))
        secreto = secrets.token_urlsafe(32)
        nueva = reglas._huella(v, version + 1, secreto)
        cur.execute('UPDATE afc_codigo SET version=%s,huella=%s,clave_id=%s '
                    'WHERE empresa=%s AND folio=%s',
                    (version + 1, nueva, self.config.clave_id, v[0], folio))
        cur.execute("INSERT INTO afc_entrega VALUES (%s,'pendiente')", (nueva,))
        return EntregaPrivada(v, version + 1, nueva, secreto)


class CoordinadorPrivado:
    """Sin reintentos automáticos; resultados administrativos cerrados sin secretos.

    Un error COMMIT se trata siempre como incierto. Nunca se repite guardar.
    El transporte debe ser síncrono, privado y sin spool persistente abierto.
    No ofrece exactamente-una-impresión: incertidumbre exige reemisión autorizada.
    """
    def __init__(self, adaptador, conectar, transportar):
        self.a, self._conectar, self._transportar = adaptador, conectar, transportar

    @contextmanager
    def _tx(self):
        conn = self._conectar()
        cur = None
        try:
            cur = conn.cursor()
            self.a.acreditar_conexion(conn, cur)
            yield conn, cur
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                if cur is not None:
                    cur.close()
            finally:
                conn.close()

    def confirmar(self, conn, cur, folio, guardar):
        """Propietario explícito del COMMIT; guardar usa exactamente este cursor."""
        try:
            self.a.acreditar_conexion(conn, cur)
            guardar(cur)
            entrega = self.a.preparar_en_cobro(conn, cur, folio)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return {'codigo': 'TRANSACCION_ABORTADA_REVISAR'}
        try:
            conn.commit()
        except Exception:
            # No rollback/recobro tras ACK perdido. Descartar secreto.
            entrega = None
            return self.conciliar(folio)
        return self.despachar(entrega) if entrega else {'codigo': 'YA_VINCULADA_SIN_ENTREGA'}

    def conciliar(self, folio):
        try:
            with self._tx() as (_, cur):
                v = self.a._reglas(cur)._ticket(folio)
                cur.execute('SELECT empresa,sucursal,venta,folio,evidencia,vence '
                            'FROM afc_codigo WHERE empresa=%s AND folio=%s FOR UPDATE',
                            (v[0], folio))
                existe = cur.fetchone() == v
            return {'codigo': 'CONFIRMADA_SIN_ENTREGA' if existe else 'COMMIT_INCIERTO'}
        except Exception:
            return {'codigo': 'COMMIT_INCIERTO'}

    def reemitir(self, folio, expediente, operador):
        """Operador ya autenticado por servidor; nunca tomar identidad de HTTP."""
        try:
            with self._tx() as (conn, cur):
                entrega = self.a.reemitir_en_transaccion(conn, cur, folio, expediente, operador)
        except Exception:
            # Permiso consumido/rotación pueden haber confirmado sin ACK.
            # Nunca volver a consumir ni restaurar la versión anterior.
            return {'codigo': 'REEMISION_NO_ENTREGADA_REVISAR'}
        return self.despachar(entrega)

    def despachar(self, entrega):
        try:
            with self._tx() as (conn, cur):
                if not self.a.marcar_despacho(conn, cur, entrega):
                    return {'codigo': 'ENTREGA_BLOQUEADA'}
            # Marcador durable antes del transporte. Volver a bloquear/revalidar:
            # cancelación o rotación en el intervalo impide entregar el anterior.
            with self._tx() as (_, cur):
                if self.a._reglas(cur)._ticket(entrega.vinculo[3]) != entrega.vinculo:
                    return {'codigo': 'ENTREGA_BLOQUEADA'}
                cur.execute('SELECT huella,version,estado FROM afc_codigo '
                            'WHERE empresa=%s AND folio=%s FOR UPDATE',
                            (entrega.vinculo[0], entrega.vinculo[3]))
                if cur.fetchone() != (entrega.huella, entrega.version, 'activo'):
                    return {'codigo': 'ENTREGA_BLOQUEADA'}
                texto = formato_ticket(dict(folio=entrega.vinculo[3],
                    codigo_secreto=entrega.secreto, portal=self.a.formato.portal,
                    plazo_segundos=self.a.formato.politica.segundos,
                    vence_utc=entrega.vinculo[-1]))
                if self._transportar(texto) is not True:
                    return {'codigo': 'ENTREGA_INCIERTA'}
                cur.execute("UPDATE afc_entrega SET estado='confirmada' "
                            "WHERE huella=%s AND estado='incierta'", (entrega.huella,))
            return {'codigo': 'ENTREGADO'}
        except Exception:
            return {'codigo': 'ENTREGA_INCIERTA'}
