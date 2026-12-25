"""Adaptador exclusivamente sintético. Sin conexión ERP ni impresión real.

Reutiliza transacciones, esquema, HMAC, elegibilidad e idempotencia de 10C.
El callback de venta representa el código existente, no otro motor de ventas.
"""
from copy import copy
from datetime import datetime, timezone
import secrets

from services.autofacturacion_etapa10c import CodigosTicketLaboratorio


def formato_ticket(datos):
    """Texto para puerto privado; jamás respuesta HTTP ni registro administrativo."""
    vence = datetime.fromtimestamp(datos['vence_utc'], timezone.utc).isoformat()
    return (f"Folio: {datos['folio']}\n"
            f"Código secreto: {datos['codigo_secreto']}\n"
            f"Portal: {datos['portal']}\n"
            f"Plazo: {datos['plazo_segundos']} segundos desde la venta\n"
            f"Límite UTC: {vence}\n")


class CobroTicketLaboratorio(CodigosTicketLaboratorio):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with self._tx() as c:
            c.execute('CREATE TABLE IF NOT EXISTS entregas_10d ('
                      'huella TEXT PRIMARY KEY, estado TEXT NOT NULL)')

    def confirmar_sintetica(self, folio, *, guardar, leer, imprimir):
        """guardar(c) usa LA MISMA transacción para la venta sintética.

        leer(c,folio) acredita pago desde filas bloqueadas del servidor.
        No confiar en parámetros de navegador o en una mera forma de pago.
        No imprime dentro de la transacción; no hace commit del ERP real.
        """
        with self._tx() as c:
            guardar(c)
            lector = copy(self)
            lector._leer = lambda f: leer(c, f)
            v = lector._ticket(folio)
            r = c.execute('SELECT * FROM codigos WHERE empresa=? AND folio=?',
                          (self.empresa, folio)).fetchone()
            if r:
                if self._vinculo(r) != v:
                    raise ValueError('Vinculo incompatible')
                return dict(ok=True, codigo='YA_VINCULADA_SIN_ENTREGA')
            secreto = secrets.token_urlsafe(32)
            huella = self._huella(v, 1, secreto)
            c.execute('INSERT INTO codigos VALUES (?,?,?,?,?,?,?,?,?)',
                      (*v, 1, huella, 'activo'))
            c.execute('INSERT INTO entregas_10d VALUES (?,?)', (huella, 'pendiente'))
        # Solo se alcanza después de commit exitoso. Un crash pierde el secreto:
        # recuperación administrativa autorizada; nunca generación automática.
        with self._tx() as c:
            r = c.execute('SELECT * FROM codigos WHERE empresa=? AND folio=?',
                          (self.empresa, folio)).fetchone()
            lector = copy(self)
            lector._leer = lambda f: leer(c, f)
            if (not r or r['huella'] != huella or r['estado'] != 'activo'
                    or lector._ticket(folio) != v):
                return dict(ok=False, codigo='ENTREGA_BLOQUEADA')
            n = c.execute("UPDATE entregas_10d SET estado='incierta' "
                          "WHERE huella=? AND estado='pendiente'", (huella,)).rowcount
            if n != 1:
                return dict(ok=False, codigo='ENTREGA_BLOQUEADA')
        datos = dict(folio=folio, codigo_secreto=secreto, portal=self.formato.portal,
                     plazo_segundos=self.formato.politica.segundos, vence_utc=v[-1])
        try:
            ok = imprimir(formato_ticket(datos)) is True
        except Exception:
            ok = False
        return dict(ok=ok, codigo='ENTREGADO' if ok else 'ENTREGA_INCIERTA')

    def reimprimir_sintetica(self, folio):
        with self._tx() as c:
            self._ticket(folio)
            r = c.execute('SELECT 1 FROM codigos WHERE empresa=? AND folio=?',
                          (self.empresa, folio)).fetchone()
            if not r:
                raise ValueError('Venta sin vinculo')
        return f'Folio: {folio}\nCopia sin código secreto. Reemisión autorizada requerida.\n'

    def reemitir_sintetica(self, folio, imprimir, *, expediente, autorizar):
        """Permiso servidor por vínculo/versión; conserva revocación atómica 10C.

        expediente es opaco y privado; el autorizador debe acreditar operador,
        motivo y evidencia, y consumir permiso ligado a la versión anterior.
        """
        return self.emitir_privado(folio, lambda d: imprimir(formato_ticket(d)),
                                  autorizacion=expediente, autorizar=autorizar)
