"""Adaptación MariaDB de 10D, exclusivamente laboratorio acreditado.

No importa configuración ERP, abre redes, crea esquemas ni imprime en producción.
La fábrica privada debe verificar la identidad antes de entregar cada conexión.
"""
from contextlib import contextmanager
import hashlib
import hmac

from services.autofacturacion_etapa10d import CobroTicketLaboratorio


class Fila(dict):
    def __getitem__(self, key):
        return tuple(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


class Cursor10E:
    def __init__(self, connection):
        self.cursor = connection.cursor(dictionary=True, buffered=True)

    def execute(self, sql, args=()):
        self.cursor.execute(sql.replace('?', '%s'), args)
        return self

    def fetchone(self):
        row = self.cursor.fetchone()
        return Fila(row) if row is not None else None

    @property
    def rowcount(self):
        return self.cursor.rowcount


class CobroMariaDBLaboratorio(CobroTicketLaboratorio):
    def __init__(self, conectar, *, laboratorio, clave, formato, leer, reloj):
        if laboratorio is not True or type(clave) is not bytes or len(clave) < 32:
            raise ValueError('Solo laboratorio acreditado')
        self._conectar, self._clave = conectar, clave
        self.formato, self._leer, self._reloj = formato, leer, reloj
        self.empresa = formato.politica.empresa
        self.fallo_antes_commit = False
        self.perder_ack = False
        with self._tx() as c:
            sello = hmac.new(clave, b'10C/verificacion-clave', hashlib.sha256).hexdigest()
            if not hmac.compare_digest(c.execute('SELECT llave FROM metadatos WHERE id=1').fetchone()[0], sello):
                raise ValueError('Clave incorrecta')

    @contextmanager
    def _tx(self):
        conn = self._conectar()
        c = Cursor10E(conn)
        try:
            # Fila preexistente: serializa confirmación, reemisión y validación
            # incluso si todavía no existe el folio. No usa locks de proceso.
            c.execute('SELECT empresa FROM cerrojo_10e WHERE empresa=? FOR UPDATE', (self.empresa,))
            if c.fetchone() is None:
                raise ValueError('Empresa sin cerrojo de laboratorio')
            yield c
            if self.fallo_antes_commit:
                self.fallo_antes_commit = False
                raise RuntimeError('Fallo sintetico anterior al COMMIT')
            conn.commit()
            if self.perder_ack:
                self.perder_ack = False
                raise ConnectionError('ACK COMMIT perdido sinteticamente')
        except BaseException:
            conn.rollback()  # Un COMMIT ya confirmado no se deshace.
            raise
        finally:
            c.cursor.close()
            conn.close()

    def _limite(self, c, folio):
        ventana = int(self._reloj() // 60)
        permitido = True
        for f, maximo in (('', 100), (folio, 5)):
            c.execute('INSERT INTO limites VALUES (?,?,?,1) ON DUPLICATE KEY UPDATE '
                      'total=IF(ventana=VALUES(ventana),total+1,1),ventana=VALUES(ventana)',
                      (self.empresa, f, ventana))
            permitido = c.execute('SELECT total FROM limites WHERE empresa=? AND folio=?',
                                  (self.empresa, f)).fetchone()[0] <= maximo and permitido
        return permitido
