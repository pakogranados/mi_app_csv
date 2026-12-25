"""Adaptador aislado de etapa 4. Sin conexiones al importar ni wiring operativo.

Factory DB-API mysql.connector: conexión nueva, exclusiva por operación,
autocommit=False. Nunca reintentar un commit de resultado incierto.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import re

from services.autofacturacion_integracion import identidad


@dataclass(frozen=True)
class Laboratorio:
    base: str
    hostname: str
    puerto: int
    servidor: int

    def __post_init__(self):
        if (not re.fullmatch(r'af_tokens_lab_[a-f0-9]{32}', self.base)
                or not self.hostname or type(self.puerto) is not int
                or not 1 <= self.puerto <= 65535
                or type(self.servidor) is not int or self.servidor <= 0):
            raise ValueError('Identidad de laboratorio invalida')


class AlmacenMariaDB:
    def __init__(self, conectar, laboratorio: Laboratorio):
        if not isinstance(laboratorio, Laboratorio):
            raise ValueError('Laboratorio acreditado requerido')
        self.conectar, self.lab = conectar, laboratorio

    @contextmanager
    def _transaccion(self):
        conn = self.conectar()
        cur = None
        try:
            if conn.autocommit:
                raise RuntimeError('Se requiere autocommit desactivado')
            cur = conn.cursor()
            # Primera consulta: solo identidad. Ninguna escritura antes del match.
            cur.execute('SELECT DATABASE(), @@hostname, @@port, @@server_id, VERSION()')
            base, host, port, server, version = cur.fetchone()
            if ((base, host, port, server) !=
                    (self.lab.base, self.lab.hostname, self.lab.puerto, self.lab.servidor)
                    or 'MariaDB' not in version):
                raise RuntimeError('Destino de laboratorio no acreditado')
            yield cur
            conn.commit()
        except BaseException:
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

    @staticmethod
    def _validar(huella, empresa, folio):
        identidad(empresa, folio)
        if type(huella) is not str or not re.fullmatch('[0-9a-f]{64}', huella):
            raise ValueError('Huella invalida')
        return bytes.fromhex(huella)

    @staticmethod
    def _bloquear(cur, empresa):
        # Mutex persistente por empresa, compartido entre conexiones/procesos.
        cur.execute('INSERT INTO af_empresa (empresa) VALUES (%s) '
                    'ON DUPLICATE KEY UPDATE empresa=VALUES(empresa)', (empresa,))
        cur.execute('SELECT inicio, total FROM af_empresa WHERE empresa=%s FOR UPDATE', (empresa,))
        inicio, total = cur.fetchone()
        # Reloj del servidor DESPUES de adquirir bloqueo, nunca del cliente.
        cur.execute('SELECT UTC_TIMESTAMP(6)')
        return inicio, total, cur.fetchone()[0]

    def emitir(self, huella, empresa, folio, vigencia):
        digest = self._validar(huella, empresa, folio)
        if type(vigencia) is not int or not 1 <= vigencia <= 900:
            raise ValueError('Vigencia invalida')
        with self._transaccion() as cur:
            _, _, ahora = self._bloquear(cur, empresa)
            cur.execute('SELECT COUNT(*) FROM af_token WHERE empresa=%s '
                        'AND consumido IS NULL AND vence>%s', (empresa, ahora))
            if cur.fetchone()[0] >= 1000:
                raise ValueError('Credencial no disponible')
            cur.execute('INSERT INTO af_token (huella, empresa, folio, vence) '
                        'VALUES (%s,%s,%s,TIMESTAMPADD(SECOND,%s,%s))',
                        (digest, empresa, folio, vigencia, ahora))

    def autorizar(self, huella, empresa, folio):
        digest = self._validar(huella, empresa, folio)
        with self._transaccion() as cur:
            inicio, total, ahora = self._bloquear(cur, empresa)
            if inicio is None or (ahora - inicio).total_seconds() >= 60:
                inicio, total = ahora, 0
                cur.execute('DELETE FROM af_intento WHERE empresa=%s', (empresa,))
            # Saturar contador evita overflow, manteniendo el rechazo.
            total = min(total + 1, 101)
            cur.execute('UPDATE af_empresa SET inicio=%s,total=%s WHERE empresa=%s',
                        (inicio, total, empresa))
            autorizado = False
            if total <= 100:
                cur.execute('INSERT INTO af_intento (empresa,folio,total) VALUES (%s,%s,1) '
                            'ON DUPLICATE KEY UPDATE total=LEAST(total+1,6)', (empresa, folio))
                cur.execute('SELECT total FROM af_intento WHERE empresa=%s AND folio=%s',
                            (empresa, folio))
                if cur.fetchone()[0] <= 5:
                    cur.execute('UPDATE af_token SET consumido=%s WHERE huella=%s '
                                'AND empresa=%s AND folio=%s AND consumido IS NULL AND vence>%s',
                                (ahora, digest, empresa, folio, ahora))
                    autorizado = cur.rowcount == 1
        # Solo devolver éxito DESPUES del commit confirmado.
        return autorizado
