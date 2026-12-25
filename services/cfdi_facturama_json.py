"""Conversión fiscal offline. No firma, CSD, reloj, configuración ni transporte.

Alcance de Caja: ingreso nacional MXN/PUE, impuestos con factor Tasa.
Folio es una referencia histórica estable aportada por el llamador.
"""
from decimal import Decimal
import re
import xml.etree.ElementTree as ET

from services.cfdi_pac_service import ErrorPAC
from services.cfdi_xml_service import NS, generar_xml_cfdi


def preparar_json_facturama(evidencia, empresa_id, datos_fiscales, *,
                            folio, verificar_datos_fiscales):
    borrador = generar_xml_cfdi(evidencia, empresa_id, datos_fiscales,
        verificar_datos_fiscales=verificar_datos_fiscales)
    if not borrador['ok']:
        raise ErrorPAC('BORRADOR_INVALIDO')
    return json_desde_xml(borrador['xml'], folio=folio)


def json_desde_xml(xml, *, folio):
    """Traduce únicamente el subconjunto conocido; rechaza datos sin equivalencia.

    Puede inyectarse en preparar_emision mediante un closure con folio inmutable.
    Los sellos locales no se envían: Multiemisor sella con su CSD registrado.
    """
    codigo = None
    try:
        return _convertir(xml, folio)
    except Exception:
        codigo = 'TRADUCCION_FACTURAMA_INVALIDA'
    raise ErrorPAC(codigo)


def _convertir(xml, folio):
    if (type(xml) is not bytes or b'<!' in xml
            or type(folio) is not str
            or not re.fullmatch(r'[^|\x00-\x1f]{1,40}', folio)
            or folio != folio.strip()):
        raise ValueError
    raiz = ET.fromstring(xml)
    q = lambda nombre: '{' + NS + '}' + nombre
    permitidos = {
        'Comprobante': {'Version', 'Fecha', 'SubTotal', 'Descuento', 'Moneda',
            'Total', 'TipoDeComprobante', 'Exportacion', 'MetodoPago', 'FormaPago',
            'LugarExpedicion', 'Sello', 'Certificado', 'NoCertificado', 'Folio', 'Serie',
            '{http://www.w3.org/2001/XMLSchema-instance}schemaLocation'},
        'Emisor': {'Rfc', 'Nombre', 'RegimenFiscal'},
        'Receptor': {'Rfc', 'Nombre', 'RegimenFiscalReceptor', 'DomicilioFiscalReceptor', 'UsoCFDI'},
        'Conceptos': set(),
        'Concepto': {'ClaveProdServ', 'ClaveUnidad', 'ObjetoImp', 'Descripcion',
            'Cantidad', 'ValorUnitario', 'Importe', 'Descuento'},
        'Impuestos': {'TotalImpuestosTrasladados', 'TotalImpuestosRetenidos'},
        'Traslados': set(), 'Retenciones': set(),
        'Traslado': {'Base', 'Impuesto', 'TipoFactor', 'TasaOCuota', 'Importe'},
        'Retencion': {'Base', 'Impuesto', 'TipoFactor', 'TasaOCuota', 'Importe'},
    }
    for nodo in raiz.iter():
        nombre = nodo.tag.removeprefix('{' + NS + '}')
        if (nodo.tag != q(nombre) or nombre not in permitidos
                or set(nodo.attrib) - permitidos[nombre]):
            raise ValueError
        hijos = {
            'Comprobante': {'Emisor', 'Receptor', 'Conceptos', 'Impuestos'},
            'Conceptos': {'Concepto'}, 'Concepto': {'Impuestos'},
            'Impuestos': {'Traslados', 'Retenciones'},
            'Traslados': {'Traslado'}, 'Retenciones': {'Retencion'},
        }.get(nombre, set())
        if any(h.tag not in {q(n) for n in hijos} for h in nodo):
            raise ValueError
        if nombre not in ('Conceptos', 'Traslados', 'Retenciones'):
            if len({h.tag for h in nodo}) != len(nodo):
                raise ValueError
    a = raiz.attrib
    if (raiz.tag != q('Comprobante') or a['Version'] != '4.0'
            or a['TipoDeComprobante'] != 'I' or a['Moneda'] != 'MXN'
            or a['MetodoPago'] != 'PUE' or a['Exportacion'] != '01'
            or a.get('Folio', folio) != folio
            or [n.tag for n in raiz] not in (
                [q('Emisor'), q('Receptor'), q('Conceptos')],
                [q('Emisor'), q('Receptor'), q('Conceptos'), q('Impuestos')])):
        raise ValueError

    def numero(valor):
        d = Decimal(valor)
        if not d.is_finite() or d < 0 or Decimal(str(float(d))) != d:
            raise ValueError
        return float(d)

    e, r = raiz.find(q('Emisor')).attrib, raiz.find(q('Receptor')).attrib
    cuerpo = dict(Folio=folio, Date=a['Fecha'], Currency=a['Moneda'],
        CfdiType='I', PaymentForm=a['FormaPago'], PaymentMethod='PUE',
        ExpeditionPlace=a['LugarExpedicion'], Exportation='01',
        Issuer=dict(Rfc=e['Rfc'], Name=e['Nombre'], FiscalRegime=e['RegimenFiscal']),
        Receiver=dict(Rfc=r['Rfc'], Name=r['Nombre'],
            FiscalRegime=r['RegimenFiscalReceptor'],
            TaxZipCode=r['DomicilioFiscalReceptor'], CfdiUse=r['UsoCFDI']), Items=[])
    if 'Serie' in a:
        cuerpo['Serie'] = a['Serie']
    subtotal = descuento = total = Decimal(0)
    for c in raiz.find(q('Conceptos')):
        if c.tag != q('Concepto') or any(n.tag != q('Impuestos') for n in c):
            raise ValueError
        v = c.attrib
        item = dict(ProductCode=v['ClaveProdServ'], UnitCode=v['ClaveUnidad'],
            Description=v['Descripcion'], TaxObject=v['ObjetoImp'],
            Quantity=numero(v['Cantidad']), UnitPrice=numero(v['ValorUnitario']),
            Subtotal=numero(v['Importe']))
        base = Decimal(v['Importe']) - Decimal(v.get('Descuento', '0'))
        importe = base
        if 'Descuento' in v:
            item['Discount'] = numero(v['Descuento'])
        taxes = []
        for contenedor in c:
            for grupo in contenedor:
                if grupo.tag not in (q('Traslados'), q('Retenciones')):
                    raise ValueError
                retencion = grupo.tag == q('Retenciones')
                for t in grupo:
                    if t.tag != q('Retencion' if retencion else 'Traslado'):
                        raise ValueError
                    f = t.attrib
                    if f['TipoFactor'] != 'Tasa':
                        raise ValueError  # Exento/Cuota requieren cotejo específico.
                    taxes.append(dict(Name={'001': 'ISR', '002': 'IVA', '003': 'IEPS'}[f['Impuesto']],
                        Base=numero(f['Base']), Rate=numero(f['TasaOCuota']),
                        Total=numero(f['Importe']), IsRetention=retencion))
                    importe += Decimal(f['Importe']) * (-1 if retencion else 1)
        if taxes:
            item['Taxes'] = taxes
        item['Total'] = numero(importe)
        subtotal += Decimal(v['Importe'])
        descuento += Decimal(v.get('Descuento', '0'))
        total += importe
        cuerpo['Items'].append(item)
    if (not cuerpo['Items'] or subtotal != Decimal(a['SubTotal'])
            or descuento != Decimal(a.get('Descuento', '0'))
            or total != Decimal(a['Total'])):
        raise ValueError
    return cuerpo
