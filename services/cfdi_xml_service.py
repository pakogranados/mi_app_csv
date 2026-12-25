"""Borrador CFDI 4.0 individual, puro: sin SQL, Flask, firma ni emision.

Entrada: evidencia v1 para fiscal_ticket/fiscal_ticket_partida y datos fiscales
historicos explicitos. Alcance: ingreso nacional MXN, PUE, receptor individual
con RFC mexicano no generico. No completa datos desde catalogos actuales.
"""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal, localcontext
import json
import re
import xml.etree.ElementTree as ET

from services.fiscal_ticket_service import preparar_ticket_desde_evidencia


NS = 'http://www.sat.gob.mx/cfd/4'
XSI = 'http://www.w3.org/2001/XMLSchema-instance'
XSD = 'http://www.sat.gob.mx/sitio_internet/cfd/4/cfdv40.xsd'
ET.register_namespace('cfdi', NS)
ET.register_namespace('xsi', XSI)


def _texto(obj, clave, patron=r'[^|\x00-\x1f]{1,254}'):
    valor = obj.get(clave)
    if (type(valor) is not str or valor != valor.strip()
            or not re.fullmatch(patron, valor)
            or any(not (ord(c) in (9, 10, 13) or 32 <= ord(c) <= 0xD7FF
                        or 0xE000 <= ord(c) <= 0xFFFD
                        or 0x10000 <= ord(c) <= 0x10FFFF) for c in valor)):
        raise ValueError('DATO_FISCAL_INVALIDO:' + clave)
    return valor


def _persona(datos, receptor=False):
    if type(datos) is not dict:
        raise ValueError('PERSONA_FISCAL_INCOMPLETA')
    claves = {'rfc', 'nombre', 'regimen_fiscal'}
    if receptor:
        claves |= {'domicilio_fiscal', 'uso_cfdi'}
    if set(datos) != claves:
        raise ValueError('PERSONA_FISCAL_INCOMPLETA')
    rfc = _texto(datos, 'rfc', r'[A-ZÑ&]{3,4}[0-9]{6}[A-Z0-9]{2}[0-9A]')
    if rfc in ('XAXX010101000', 'XEXX010101000'):
        raise ValueError('RFC_GENERICO_NO_ADMITIDO')
    try:
        datetime.strptime(rfc[-9:-3], '%y%m%d')
    except ValueError:
        raise ValueError('RFC_FECHA_INVALIDA') from None
    resultado = dict(Rfc=rfc, Nombre=_texto(datos, 'nombre'),
                     **{('RegimenFiscalReceptor' if receptor else 'RegimenFiscal'):
                        _texto(datos, 'regimen_fiscal', r'[0-9]{3}')})
    if receptor:
        resultado.update(DomicilioFiscalReceptor=_texto(datos, 'domicilio_fiscal', r'[0-9]{5}'),
                         UsoCFDI=_texto(datos, 'uso_cfdi', r'[A-Z][0-9]{2}'))
    return resultado


def generar_xml_cfdi(evidencia, empresa_id, datos_fiscales, *, verificar_datos_fiscales=None):
    """Devuelve {ok, errores, xml}; nunca devuelve XML parcial ante rechazo.

    El callable confiable debe validar registro RFC/nombre/CP/regimen, vigencia
    y compatibilidad de TODOS los catalogos (incluidas tasas), fecha y reglas
    fiscales del documento. Recibe copia de {snapshot, datos_fiscales} y solo
    True explicito autoriza. No debe proceder de POST ni ser un flag del cliente.
    LocalSatCatalogVerifier solo cubre tres catalogos: no basta por si solo.
    El llamador debe aportar un verificador offline sin conexiones ni escrituras.
    Excepciones del verificador se propagan para no ocultar fallos operativos.
    """
    preparado = preparar_ticket_desde_evidencia(evidencia, empresa_id)
    if not preparado['ok']:
        return dict(ok=False, errores=preparado['errores'], xml=None)
    try:
        with localcontext() as ctx:
            ctx.prec = 80
            snapshot = json.loads(preparado['plan']['encabezado']['snapshot'])
            datos = deepcopy(datos_fiscales)
            raiz = _construir(snapshot, datos)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        return dict(ok=False, errores=[dict(campo='cfdi', codigo=str(exc))], xml=None)
    if (not callable(verificar_datos_fiscales)
            or verificar_datos_fiscales(deepcopy(dict(snapshot=snapshot, datos_fiscales=datos))) is not True):
        return dict(ok=False, errores=[dict(campo='cfdi', codigo='DATOS_FISCALES_NO_VERIFICADOS')], xml=None)
    return dict(ok=True, errores=[], xml=ET.tostring(raiz, encoding='utf-8', xml_declaration=True))


def _construir(s, datos):
    if type(datos) is not dict or set(datos) != {'emisor', 'receptor', 'fecha', 'lugar_expedicion', 'exportacion'}:
        raise ValueError('DATOS_FISCALES_INCOMPLETOS')
    emisor, receptor = _persona(datos['emisor']), _persona(datos['receptor'], True)
    fecha = _texto(datos, 'fecha', r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}')
    datetime.fromisoformat(fecha)
    lugar = _texto(datos, 'lugar_expedicion', r'[0-9]{5}')
    if datos['exportacion'] != '01' or s['moneda'] != 'MXN' or s['metodo_pago'] != 'PUE':
        raise ValueError('OPERACION_FUERA_DE_ALCANCE')

    def monto(v):
        return format(Decimal(v), '.2f')

    def nodo(padre, nombre, atributos):
        return ET.SubElement(padre, '{' + NS + '}' + nombre, atributos)

    raiz = ET.Element('{' + NS + '}Comprobante', {
        '{' + XSI + '}schemaLocation': NS + ' ' + XSD,
        'Version': '4.0', 'Fecha': fecha, 'SubTotal': monto(s['subtotal']),
        'Moneda': s['moneda'], 'Total': monto(s['total']), 'TipoDeComprobante': 'I',
        'Exportacion': '01', 'MetodoPago': s['metodo_pago'], 'FormaPago': s['forma_pago'],
        'LugarExpedicion': lugar})
    if Decimal(s['descuento']):
        raiz.set('Descuento', monto(s['descuento']))
    nodo(raiz, 'Emisor', emisor)
    nodo(raiz, 'Receptor', receptor)
    conceptos = nodo(raiz, 'Conceptos', {})
    grupos, retenidos = {}, {}
    for p in s['partidas']:
        f = p['fiscal_historico']
        descripcion = _texto(f, 'descripcion', r'[^|\x00-\x1f]{1,1000}')
        concepto = nodo(conceptos, 'Concepto', dict(
            ClaveProdServ=f['clave_prod_serv'], ClaveUnidad=f['clave_unidad'],
            ObjetoImp=f['objeto_impuesto'], Descripcion=descripcion,
            Cantidad=p['cantidad'], ValorUnitario=p['precio_unitario'], Importe=monto(p['subtotal'])))
        if Decimal(p['descuento']):
            concepto.set('Descuento', monto(p['descuento']))
        if not p['impuestos']:
            continue
        impuestos = nodo(concepto, 'Impuestos', {})
        for tipo, plural, singular in [('traslado', 'Traslados', 'Traslado'),
                                        ('retencion', 'Retenciones', 'Retencion')]:
            items = [i for i in p['impuestos'] if i['tipo'] == tipo]
            if not items:
                continue
            contenedor = nodo(impuestos, plural, {})
            for i in items:
                attrs = dict(Base=monto(i['base']), Impuesto=i['impuesto'], TipoFactor=i['factor'])
                if i['factor'] != 'Exento':
                    attrs.update(TasaOCuota=format(Decimal(i['tasa']), '.6f'), Importe=monto(i['importe']))
                nodo(contenedor, singular, attrs)
                if tipo == 'retencion':
                    retenidos[i['impuesto']] = retenidos.get(i['impuesto'], Decimal(0)) + Decimal(i['importe'])
                else:
                    clave = (i['impuesto'], i['factor'], attrs.get('TasaOCuota'))
                    base, importe = grupos.get(clave, (Decimal(0), Decimal(0)))
                    grupos[clave] = (base + Decimal(i['base']), importe + Decimal(i['importe'] or '0'))
    if grupos or retenidos:
        impuestos = nodo(raiz, 'Impuestos', {})
        if retenidos:
            impuestos.set('TotalImpuestosRetenidos', monto(sum(retenidos.values(), Decimal(0))))
            contenedor = nodo(impuestos, 'Retenciones', {})
            for clave, importe in sorted(retenidos.items()):
                nodo(contenedor, 'Retencion', dict(Impuesto=clave, Importe=monto(importe)))
        gravados = sum((v[1] for k, v in grupos.items() if k[1] != 'Exento'), Decimal(0))
        if any(k[1] != 'Exento' for k in grupos):
            impuestos.set('TotalImpuestosTrasladados', monto(gravados))
        if grupos:
            contenedor = nodo(impuestos, 'Traslados', {})
            for (clave, factor, tasa), (base, importe) in sorted(grupos.items()):
                attrs = dict(Base=monto(base), Impuesto=clave, TipoFactor=factor)
                if factor != 'Exento':
                    attrs.update(TasaOCuota=tasa, Importe=monto(importe))
                nodo(contenedor, 'Traslado', attrs)
    return raiz
