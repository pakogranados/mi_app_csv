"""Preparación comercial sin wiring, conexiones automáticas ni commits.

El llamador aporta cursor de la venta, lector acreditado y custodia de claves.
No usar hasta autorizar lector, permisos, esquema y protocolo de cancelación.
"""
from dataclasses import dataclass, field
import re
import secrets
from services.autofacturacion_etapa10c import CodigosTicketLaboratorio


@dataclass(frozen=True)
class ConfiguracionComercial:
    base: str
    hostname: str
    puerto: int
    servidor: int
    usuario: str
    clave_id: str

    def __post_init__(self):
        if (not all(type(x) is str and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', x)
                    for x in (self.base, self.hostname, self.usuario, self.clave_id))
                or type(self.puerto) is not int or not 1 <= self.puerto <= 65535
                or type(self.servidor) is not int or self.servidor <= 0):
            raise ValueError('Configuracion independiente requerida')


@dataclass(frozen=True, repr=False)
class EntregaPrivada:
    vinculo: tuple
    version: int
    huella: str
    secreto: str = field(repr=False)


class AdaptadorComercial:
    def __init__(self, config, *, formato, obtener_clave, leer, reloj):
        self.config, self.formato = config, formato
        self._clave, self._leer, self._reloj = obtener_clave, leer, reloj

    def acreditar_conexion(self, conn, cur):
        if conn.autocommit:
            raise ValueError('Transaccion requerida')
        cur.execute('SELECT DATABASE(), @@hostname, @@port, @@server_id, VERSION(), CURRENT_USER()')
        base, host, port, server, version, user = cur.fetchone()
        c = self.config
        if ((base, host, port, server) != (c.base, c.hostname, c.puerto, c.servidor)
                or 'MariaDB' not in version or user.split('@')[0] != c.usuario):
            raise ValueError('Destino comercial no acreditado')

    def _reglas(self, cur):
        # Reutilizar reglas puras 10C sin constructor SQLite ni su transacción.
        r = object.__new__(CodigosTicketLaboratorio)
        r.empresa = self.formato.politica.empresa
        r.formato, r._reloj = self.formato, self._reloj
        r._leer = lambda folio: self._leer(cur, folio)
        r._clave = self._clave(self.config.clave_id)
        if type(r._clave) is not bytes or len(r._clave) < 32:
            raise ValueError('Clave HMAC no disponible')
        return r

    def preparar_en_cobro(self, conn, cur, folio):
        """Antes del commit ERP. No imprimir ni devolver este objeto por HTTP.

        leer bloquea venta/pago/evidencia con este cursor, también si no existe
        código. Cancelación y reemisión deben adquirir el mismo bloqueo.
        """
        self.acreditar_conexion(conn, cur)
        r = self._reglas(cur)
        v = r._ticket(folio)
        cur.execute('SELECT empresa,sucursal,venta,folio,evidencia,vence FROM afc_codigo '
                    'WHERE empresa=%s AND folio=%s FOR UPDATE', (v[0], folio))
        anterior = cur.fetchone()
        if anterior:
            if tuple(anterior) != v:
                raise ValueError('Vinculo incompatible')
            return None  # Reconciliación: nunca recuperar ni volver a generar.
        secreto = secrets.token_urlsafe(32)
        huella = r._huella(v, 1, secreto)
        cur.execute('INSERT INTO afc_codigo '
                    '(empresa,sucursal,venta,folio,evidencia,vence,version,huella,clave_id,estado) '
                    "VALUES (%s,%s,%s,%s,%s,%s,1,%s,%s,'activo')",
                    (*v, huella, self.config.clave_id))
        cur.execute("INSERT INTO afc_entrega VALUES (%s,'pendiente')", (huella,))
        return EntregaPrivada(v, 1, huella, secreto)

    def marcar_despacho(self, conn, cur, entrega):
        """Transacción NUEVA tras commit confirmado; confirmar antes de imprimir.

        El puerto privado debe conservar exclusión con cancelación/reemisión
        hasta acabar transporte. No hay callback de impresión conectado aquí.
        """
        self.acreditar_conexion(conn, cur)
        r = self._reglas(cur)
        if r._ticket(entrega.vinculo[3]) != entrega.vinculo:
            return False
        cur.execute('SELECT huella,version,estado FROM afc_codigo '
                    'WHERE empresa=%s AND folio=%s FOR UPDATE',
                    (entrega.vinculo[0], entrega.vinculo[3]))
        if cur.fetchone() != (entrega.huella, entrega.version, 'activo'):
            return False
        cur.execute("UPDATE afc_entrega SET estado='incierta' "
                    "WHERE huella=%s AND estado='pendiente'", (entrega.huella,))
        return cur.rowcount == 1
