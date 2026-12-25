"""Preparación y persistencia de tickets desde el contrato de evidencia v1.

La preparación acepta PlanEvidencia o Mapping, sin consultar ni persistir.
El plan contiene parámetros para fiscal_ticket y fiscal_ticket_partida;
La persistencia enlaza ticket_fiscal_id al insertar en la transacción externa.
La huella verifica integridad, no autenticidad ni procedencia de la evidencia.
"""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import hmac
import json
import re

from services.caja_fiscal_capture import capturar_evidencia_fiscal
from services.caja_fiscal_integracion import PlanEvidencia


def persistir_ticket_desde_evidencia(evidencia, empresa_id, venta_id, transaccion,
                                    *, verificar_clasificacion_sat=None, marcador='%s'):
    """Persiste sin commit; identidades provienen del contexto autenticado.

    El llamador aporta un verificador confiable (no datos de POST ni un flag
    de evidencia). Recibe el snapshot histórico completo y debe comprobar
    clasificación, fuente, versión y vigencia SAT para cada partida/fecha.
    Solo True explícito autoriza. Sin verificador se bloquea por defecto:
    el adaptador v1 únicamente acredita estructura, no validez de catálogo.
    Fallos de SQL/verificador se propagan; no se convierten en éxito.

    Conexión local preparada: LocalSatCatalogVerifier(cursor_lectura,
    expediente_revisado) puede inyectarse como verificar_clasificacion_sat.
    Su expediente proviene de sat_catalog_importer.prepare y almacenamiento
    confiable; no de la petición. No se instancia ni activa automáticamente.
    """
    def rechazo(campo, codigo):
        return dict(ok=False, errores=[dict(campo=campo, codigo=codigo)],
                    ticket_fiscal_id=None, creada=False)

    if type(venta_id) is not int or not 0 < venta_id <= 2147483647:
        return rechazo('venta_id', 'VENTA_AUTENTICADA_INVALIDA')
    resultado = preparar_ticket_desde_evidencia(evidencia, empresa_id)
    if not resultado['ok']:
        return dict(ok=False, errores=resultado['errores'], ticket_fiscal_id=None, creada=False)
    plan = resultado['plan']
    if plan['encabezado']['ticket_id'] != venta_id:
        return rechazo('venta_id', 'VENTA_DISTINTA')
    snapshot = plan['encabezado']['snapshot']
    if (not callable(verificar_clasificacion_sat)
            or verificar_clasificacion_sat(_json(snapshot)) is not True):
        return rechazo('partidas', 'CLASIFICACION_SAT_NO_VERIFICADA')
    from services.fiscal_ticket_repository import FiscalTicketRepository
    persistido = FiscalTicketRepository(transaccion, marcador=marcador).registrar_si_ausente(plan)
    return dict(ok=True, errores=[], **persistido)


def _objeto(pares):
    resultado = {}
    for clave, valor in pares:
        if clave in resultado:
            raise ValueError('Clave JSON duplicada')
        resultado[clave] = valor
    return resultado


def _json(texto):
    def constante(_):
        raise ValueError('Constante JSON no admitida')
    return json.loads(texto, object_pairs_hook=_objeto, parse_constant=constante)


def _decodificar(nodo, profundidad=0):
    if profundidad > 64 or type(nodo) is not list or len(nodo) < 2:
        raise ValueError('Nodo tipado inválido')
    tipo, valor = nodo[:2]
    if type(tipo) is not str or len(nodo) != (3 if tipo == 'datetime' else 2):
        raise ValueError('Etiqueta inválida')
    if tipo == 'null' and valor is None:
        return None
    if tipo in ('str', 'int', 'bool'):
        if type(valor) is not {'str': str, 'int': int, 'bool': bool}[tipo]:
            raise ValueError('Tipo primitivo incorrecto')
        return valor
    if tipo == 'decimal' and type(valor) is str:
        resultado = Decimal(valor)
        if not resultado.is_finite():
            raise ValueError('Decimal no finito')
        return resultado
    if tipo == 'float' and type(valor) is str:
        # Se conserva el tipo; el adaptador rechaza floats en datos fiscales.
        return float.fromhex(valor)
    if tipo == 'datetime' and type(valor) is str:
        if type(nodo[2]) is not int or nodo[2] not in (0, 1):
            raise ValueError('fold inválido')
        return datetime.fromisoformat(valor).replace(fold=nodo[2])
    if tipo == 'map' and type(valor) is dict:
        return {k: _decodificar(v, profundidad + 1) for k, v in valor.items()}
    if tipo in ('list', 'tuple') and type(valor) is list:
        elementos = [_decodificar(v, profundidad + 1) for v in valor]
        return elementos if tipo == 'list' else tuple(elementos)
    raise ValueError('Tipo de evidencia no admitido')


def preparar_ticket_desde_evidencia(evidencia, empresa_id):
    """Devuelve {ok, errores, plan}; ante rechazo plan es None.

    empresa_id es la empresa esperada del contexto autenticado. Solo evidencia
    marcada válida, sin errores y revalidada permite preparar el plan. Fechas
    de operación son datetime locales sin tzinfo, conforme al contrato SQL.
    No asigna identificadores nuevos, fechas actuales ni metadatos opcionales.
    """
    def rechazo(campo, codigo):
        return dict(ok=False, errores=[dict(campo=campo, codigo=codigo)], plan=None)

    if type(empresa_id) is not int or not 0 < empresa_id <= 2147483647:
        return rechazo('empresa_id', 'EMPRESA_AUTENTICADA_INVALIDA')
    if isinstance(evidencia, PlanEvidencia):
        evidencia = evidencia.parametros()
    if not isinstance(evidencia, Mapping):
        return rechazo('evidencia', 'EVIDENCIA_INVALIDA')
    requeridos = ('empresa_id', 'venta_id', 'origen', 'version_contrato',
                  'estado_validacion', 'errores', 'evidencia_json', 'huella_sha256')
    if any(k not in evidencia or evidencia[k] is None for k in requeridos):
        return rechazo('evidencia', 'EVIDENCIA_INCOMPLETA')
    e = evidencia
    if type(e['version_contrato']) is not int or e['version_contrato'] != 1:
        return rechazo('version_contrato', 'VERSION_NO_COMPATIBLE')
    if type(e['empresa_id']) is not int or e['empresa_id'] != empresa_id:
        return rechazo('empresa_id', 'EMPRESA_DISTINTA')
    if (type(e['venta_id']) is not int or not 0 < e['venta_id'] <= 2147483647
            or e['origen'] != 'caja_sys'):
        return rechazo('venta_id', 'IDENTIDAD_INCONSISTENTE')
    if e['estado_validacion'] != 'valida':
        return rechazo('estado_validacion', 'EVIDENCIA_NO_VALIDA')
    try:
        if type(e['errores']) is not str or _json(e['errores']) != []:
            return rechazo('errores', 'EVIDENCIA_NO_VALIDA')
        contenido, huella = e['evidencia_json'], e['huella_sha256']
        if (type(contenido) is not str or type(huella) is not str
                or not re.fullmatch('[0-9a-f]{64}', huella)
                or not hmac.compare_digest(hashlib.sha256(contenido.encode('utf-8')).hexdigest(), huella)):
            return rechazo('huella_sha256', 'SHA256_INCORRECTO')
        sobre = _json(contenido)
        if type(sobre) is not dict or set(sobre) != {'version', 'evidencia'}:
            return rechazo('evidencia_json', 'EVIDENCIA_INVALIDA')
        if type(sobre['version']) is not int or sobre['version'] != 1:
            return rechazo('evidencia_json.version', 'VERSION_NO_COMPATIBLE')
        original = _decodificar(sobre['evidencia'])
        claves = {'empresa_id', 'flujo', 'encabezado', 'carrito_original', 'partidas', 'datos_pago'}
        if type(original) is not dict or set(original) != claves:
            return rechazo('evidencia_json', 'EVIDENCIA_INCOMPLETA')
        h = original['encabezado']
        if (type(original['empresa_id']) is not int or original['empresa_id'] != empresa_id
                or not isinstance(h, Mapping) or type(h.get('id')) is not int
                or h['id'] != e['venta_id']):
            return rechazo('evidencia_json', 'IDENTIDAD_INCONSISTENTE')
        captura = capturar_evidencia_fiscal(empresa_id, h, original['carrito_original'],
            original['partidas'], original['datos_pago'], flujo=original['flujo'])
        if not captura['ok']:
            return dict(ok=False, errores=captura['errores'], plan=None)
        validacion = captura['validacion']
        s = _json(validacion['snapshot_json'])
        with localcontext() as contexto:
            contexto.prec = 80
            encabezado = dict(empresa_id=empresa_id, origen=s['origen'], ticket_id=s['ticket_id'],
                sucursal_id=s.get('sucursal_id'),
                fecha_operacion=datetime.fromisoformat(s['fecha']).replace(tzinfo=None),
                zona_horaria=s['zona_horaria'], moneda=s['moneda'],
                forma_pago=s['forma_pago'], metodo_pago=s['metodo_pago'], revision=1,
                snapshot=validacion['snapshot_json'], huella_snapshot=validacion['huella_sha256'],
                **{destino: Decimal(s[fuente]) for destino, fuente in
                   [('subtotal', 'subtotal'), ('descuento', 'descuento'),
                    ('impuestos', 'iva'), ('total', 'total')]})
            partidas = []
            for renglon, p in enumerate(s['partidas'], 1):
                fiscal = p['fiscal_historico']
                neto = sum((Decimal(i['importe']) * (1 if i['tipo'] == 'traslado' else -1)
                            for i in p['impuestos'] if i['importe'] is not None), Decimal(0))
                partidas.append(dict(empresa_id=empresa_id, ticket_fiscal_id=None,
                    renglon=renglon, detalle_origen_id=p['id'], producto=p['mercancia_id'],
                    descripcion=fiscal['descripcion'],
                    claves_fiscales=json.dumps(dict(fiscal, impuestos=p['impuestos']),
                        ensure_ascii=False, sort_keys=True, separators=(',', ':')),
                    cantidad=Decimal(p['cantidad']), precio=Decimal(p['precio_unitario']),
                    descuento=Decimal(p['descuento']), base=Decimal(p['base']), impuestos=neto))
            # El adaptador admite importes mayores que DECIMAL(20,6).
            for fila in [encabezado, *partidas]:
                if any(isinstance(v, Decimal) and abs(v) >= Decimal('1e14') for v in fila.values()):
                    return rechazo('plan', 'IMPORTE_FUERA_DE_CONTRATO')
            for p in partidas:
                if any(not 0 < p[k] <= 2147483647 for k in ('detalle_origen_id', 'producto')):
                    return rechazo('partidas', 'IDENTIDAD_INVALIDA')
        return dict(ok=True, errores=[], plan=dict(encabezado=encabezado, partidas=partidas))
    except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError,
            UnicodeError, RecursionError):
        return rechazo('evidencia_json', 'EVIDENCIA_INVALIDA')
