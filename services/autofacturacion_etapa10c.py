"""Folio + secreto, exclusivamente laboratorio. Sin fábrica ERP ni HTTP.

SQLite propio, nunca miapp. La clave HMAC debe proceder del servidor y
conservarse fuera del archivo. Los callbacks son puertos privados confiables.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from time import time
from urllib.parse import urlsplit

from services.autofacturacion_integracion import identidad, elegible
from services.autofacturacion_etapa9 import PoliticaEmpresa
from services.fiscal_ticket_service import preparar_ticket_desde_evidencia


@dataclass(frozen=True)
class FormatoEmpresa:
    politica: PoliticaEmpresa
    portal: str

    def __post_init__(self):
        u = urlsplit(self.portal)
        if (u.scheme != 'https' or not u.hostname or u.username or u.password
                or u.fragment or u.query or any(ord(c) < 33 for c in self.portal)
                or self.politica.segundos is None):
            raise ValueError('Configuracion incompleta')


class CodigosTicketLaboratorio:
    """Persistencia aislada; BEGIN IMMEDIATE serializa instancias/procesos.

    leer(folio) debe usar el lector ERP de 9/10B bajo su transacción y devolver
    su ticket con evidencia. Se relee en cada uso; nunca recibe identidad fiscal
    del navegador. No existe conexión real ni callback fiscal en este módulo.
    """
    def __init__(self, archivo, *, laboratorio, clave, formato, leer, reloj=time):
        if laboratorio is not True or type(clave) is not bytes or len(clave) < 32:
            raise ValueError('Almacen exclusivamente de laboratorio; clave requerida')
        self.archivo, self._clave = archivo, clave
        self.formato, self._leer, self._reloj = formato, leer, reloj
        self.empresa = formato.politica.empresa
        with self._tx() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS codigos (
                  empresa INTEGER, sucursal INTEGER, venta INTEGER, folio TEXT,
                  evidencia TEXT, vence REAL, version INTEGER, huella TEXT UNIQUE,
                  estado TEXT, PRIMARY KEY(empresa, folio), UNIQUE(empresa, venta));
                CREATE TRIGGER IF NOT EXISTS vinculo_inmutable BEFORE UPDATE OF
                  empresa,sucursal,venta,folio,evidencia,vence ON codigos
                  BEGIN SELECT RAISE(ABORT,'Vinculo inmutable'); END;
                CREATE TABLE IF NOT EXISTS limites (
                  empresa INTEGER, folio TEXT, ventana INTEGER, total INTEGER,
                  PRIMARY KEY(empresa,folio));
                CREATE TABLE IF NOT EXISTS revocados (huella TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS metadatos (id INTEGER PRIMARY KEY, llave TEXT);
            ''')
            c.execute('BEGIN IMMEDIATE')  # executescript termina la transacción inicial.
            sello = hmac.new(clave, b'10C/verificacion-clave', hashlib.sha256).hexdigest()
            c.execute('INSERT OR IGNORE INTO metadatos VALUES (1,?)', (sello,))
            if not hmac.compare_digest(c.execute('SELECT llave FROM metadatos').fetchone()[0], sello):
                raise ValueError('Clave incorrecta')

    @contextmanager
    def _tx(self):
        c = sqlite3.connect(self.archivo, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute('BEGIN IMMEDIATE')
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    def _ticket(self, folio):
        identidad(self.empresa, folio)
        t = self._leer(folio)
        if not elegible(t, self.empresa, folio):
            raise ValueError('Validacion no disponible')
        p = preparar_ticket_desde_evidencia(t['evidencia'], self.empresa)
        if not p['ok']:
            raise ValueError('Validacion no disponible')
        h = p['plan']['encabezado']
        if t['venta_id'] != h['ticket_id']:
            raise ValueError('Validacion no disponible')
        # Fecha de operación acreditada UTC, nunca fecha de impresión.
        from datetime import timezone
        fecha = h['fecha_operacion']
        if fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=timezone.utc)
        vence = fecha.timestamp() + self.formato.politica.segundos
        if not fecha.timestamp() <= self._reloj() < vence:
            raise ValueError('Validacion no disponible')
        return (self.empresa, h['sucursal_id'], t['venta_id'], folio,
                t['evidencia'].huella_sha256, vence)

    def _huella(self, vinculo, version, secreto):
        if type(secreto) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{43}', secreto):
            secreto = ''
        mensaje = json.dumps([list(vinculo), version, secreto], separators=(',', ':'))
        return hmac.new(self._clave, mensaje.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _vinculo(r):
        return tuple(r[k] for k in ('empresa','sucursal','venta','folio','evidencia','vence'))

    def emitir_privado(self, folio, imprimir, *, autorizacion=None, autorizar=None):
        """Entrega efímera al spool privado. Retorno administrativo sin secreto.

        Reemisión solo con autorización exacta True ligada a vínculo y versión.
        Commit ANTES del spool: fallo/resultado incierto no permite reintento.
        """
        with self._tx() as c:
            v = self._ticket(folio)
            r = c.execute('SELECT * FROM codigos WHERE empresa=? AND folio=?',
                          (self.empresa, folio)).fetchone()
            version = 1
            if r:
                if (self._vinculo(r) != v or r['estado'] != 'activo'
                        or autorizacion is None or autorizar is None
                        or autorizar(autorizacion, v, r['version']) is not True):
                    return {'ok': False, 'codigo': 'REEMISION_AUTORIZADA_REQUERIDA'}
                version = r['version'] + 1
                c.execute('INSERT INTO revocados VALUES (?)', (r['huella'],))
            secreto = secrets.token_urlsafe(32)  # 256 bits CSPRNG
            huella = self._huella(v, version, secreto)
            if c.execute('SELECT 1 FROM revocados WHERE huella=?', (huella,)).fetchone():
                raise ValueError('Credencial no disponible')
            if r:
                c.execute('UPDATE codigos SET version=?,huella=? WHERE empresa=? AND folio=?',
                          (version, huella, self.empresa, folio))
            else:
                c.execute('INSERT INTO codigos VALUES (?,?,?,?,?,?,?,?,?)',
                          (*v, version, huella, 'activo'))
        formato = {'folio': folio, 'codigo_secreto': secreto,
                   'portal': self.formato.portal,
                   'plazo_segundos': self.formato.politica.segundos, 'vence_utc': v[-1]}
        try:
            entregado = imprimir(formato) is True
        except Exception:
            entregado = False  # Nunca propagar mensajes del transporte con secretos.
        return {'ok': entregado, 'codigo': 'ENTREGADO' if entregado else 'ENTREGA_INCIERTA'}

    def _limite(self, c, folio):
        ventana = int(self._reloj() // 60)
        permitida = True
        for f, maximo in (('', 100), (folio, 5)):
            c.execute('INSERT INTO limites VALUES (?,?,?,1) ON CONFLICT(empresa,folio) '
                      'DO UPDATE SET total=CASE WHEN ventana=excluded.ventana '
                      'THEN total+1 ELSE 1 END, ventana=excluded.ventana',
                      (self.empresa, f, ventana))
            n = c.execute('SELECT total FROM limites WHERE empresa=? AND folio=?',
                          (self.empresa, f)).fetchone()[0]
            permitida = permitida and n <= maximo
        return permitida

    def validar(self, folio, secreto, *, reclamar=False):
        """Consulta sin datos; reclamar consume para un único puente privado.

        'pendiente' no se libera automáticamente ante fallo o resultado incierto.
        El puente fiscal futuro conserva reserva/idempotencia de etapas 7/9.
        """
        denegado = {'ok': False, 'codigo': 'VALIDACION_NO_DISPONIBLE'}
        if type(folio) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', folio):
            folio = '?'
        with self._tx() as c:
            limite = self._limite(c, folio)
            r = c.execute('SELECT * FROM codigos WHERE empresa=? AND folio=?',
                          (self.empresa, folio)).fetchone()
            v = self._vinculo(r) if r else (self.empresa, 0, 0, folio, '', 0)
            coincide = hmac.compare_digest(r['huella'] if r else '0'*64,
                                          self._huella(v, r['version'] if r else 0, secreto))
            if not limite or not coincide or r['estado'] != 'activo':
                return denegado
            try:
                if self._ticket(folio) != v:
                    return denegado
            except Exception:
                return denegado
            if reclamar:
                c.execute("UPDATE codigos SET estado='pendiente' WHERE empresa=? AND folio=?",
                          (self.empresa, folio))
            return {'ok': True, 'codigo': 'RECLAMADO' if reclamar else 'VALIDADO'}

    def confirmar_privado(self, folio, evidencia, verificar):
        """Solo evidencia confirmada por servidor. No emite ni recupera CFDI.

        Recuperación documental autorizada sigue por EntregaAutenticada de 9;
        nunca se reactiva este código tras facturar.
        """
        with self._tx() as c:
            r = c.execute('SELECT * FROM codigos WHERE empresa=? AND folio=?',
                          (self.empresa, folio)).fetchone()
            if not r or r['estado'] not in ('pendiente', 'facturado'):
                return False
            if verificar(evidencia, self._vinculo(r)) is not True:
                return False
            c.execute("UPDATE codigos SET estado='facturado' WHERE empresa=? AND folio=?",
                      (self.empresa, folio))
            return True
