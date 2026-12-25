"""Verificacion offline contra expediente revisado del servidor; sin red ni SQL.

No acredita identidad por sintaxis: exige constancias RFC/nombre/CP/regimen.
Catalogos contienen filas con clave, desde, hasta y restricciones explicitas.
No admite callbacks ni banderas de validez procedentes de HTTP.
"""
from copy import deepcopy
from datetime import date
from decimal import Decimal


class FiscalValidator:
    def __init__(self, expediente):
        self.expediente = deepcopy(expediente)

    def __call__(self, contexto):
        try:
            self._validar(contexto)
            return True
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return False

    def _validar(self, contexto):
        e = self.expediente
        d, s = contexto['datos_fiscales'], contexto['snapshot']
        fecha = date.fromisoformat(d['fecha'][:10])
        def vigente(r):
            return (date.fromisoformat(r['desde']) <= fecha and
                    (r['hasta'] is None or fecha <= date.fromisoformat(r['hasta'])))
        if not e['evidencia_procedencia'] or not e['verificado_por'] or not vigente(e):
            raise ValueError('Expediente no vigente')

        def catalogo(nombre, clave):
            filas = [r for r in e['catalogos'][nombre] if r['clave'] == clave and vigente(r)]
            if len(filas) != 1:
                raise ValueError('Catalogo ausente, ambiguo o vencido')
            return filas[0]

        for rol in ('emisor', 'receptor'):
            p = d[rol]
            cp = p['domicilio_fiscal'] if rol == 'receptor' else d['lugar_expedicion']
            registros = [r for r in e['identidades'] if r['rfc'] == p['rfc'] and vigente(r)]
            if len(registros) != 1:
                raise ValueError('Identidad no acreditada')
            registro = registros[0]
            if (registro['nombre'] != p['nombre'] or cp not in registro['codigos_postales']
                    or p['regimen_fiscal'] not in registro['regimenes']):
                raise ValueError('Constancia fiscal incompatible')
            tipo = 'fisica' if len(p['rfc']) == 13 else 'moral'
            if tipo not in catalogo('c_RegimenFiscal', p['regimen_fiscal'])['personas']:
                raise ValueError('Regimen incompatible')
            catalogo('c_CodigoPostal', cp)
            if rol == 'receptor':
                uso = catalogo('c_UsoCFDI', p['uso_cfdi'])
                if tipo not in uso['personas'] or p['regimen_fiscal'] not in uso['regimenes']:
                    raise ValueError('Uso incompatible')
        for nombre, clave in [('c_Moneda', s['moneda']), ('c_MetodoPago', s['metodo_pago']),
                              ('c_FormaPago', s['forma_pago']), ('c_Exportacion', d['exportacion']),
                              ('c_TipoDeComprobante', 'I')]:
            catalogo(nombre, clave)
        for p in s['partidas']:
            f = p['fiscal_historico']
            for nombre, campo in [('c_ClaveProdServ', 'clave_prod_serv'),
                                  ('c_ClaveUnidad', 'clave_unidad'), ('c_ObjetoImp', 'objeto_impuesto')]:
                catalogo(nombre, f[campo])
            # Alcance conservador: objetos 01 y 02; otros requieren reglas adicionales.
            if f['objeto_impuesto'] not in ('01', '02') or bool(p['impuestos']) != (f['objeto_impuesto'] == '02'):
                raise ValueError('Objeto e impuestos incompatibles')
            for i in p['impuestos']:
                catalogo('c_Impuesto', i['impuesto'])
                catalogo('c_TipoFactor', i['factor'])
                reglas = [r for r in e['tasas'] if vigente(r) and
                          (r['impuesto'], r['factor'], r['tipo']) ==
                          (i['impuesto'], i['factor'], i['tipo']) and
                          (i['factor'] == 'Exento' or
                           Decimal(r['minimo']) <= Decimal(i['tasa']) <= Decimal(r['maximo']))]
                if len(reglas) != 1 or (i['factor'] == 'Exento' and i['tipo'] != 'traslado'):
                    raise ValueError('Tasa no acreditada')
