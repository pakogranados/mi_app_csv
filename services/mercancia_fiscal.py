"""Captura provisional: nunca certifica claves ni deduce valores fiscales."""
import re


FORMATOS = {
    'clave_prod_serv': r'[0-9]{8}',
    'clave_unidad': r'[A-Z0-9]{1,3}',
    'objeto_impuesto': r'[0-9]{2}',
}


def capturar_clasificacion_venta(cursor, empresa_id, partidas):
    """Lectura por tenant; nunca certifica la captura provisional de mercancia.

    No existe aun un registro de verificacion oficial persistible. Conservar
    las claves originales como evidencia pendiente no acredita catalogo SAT.
    No modifica las partidas comerciales ni consulta productos de otra empresa.
    """
    from copy import deepcopy

    if type(empresa_id) is not int or empresa_id <= 0:
        raise ValueError('Empresa autenticada invalida.')
    resultado = deepcopy(partidas)
    for partida in resultado:
        ident = partida.get('mercancia_id')
        fila = None
        if type(ident) is int and ident > 0:
            cursor.execute('''SELECT clave_prod_serv, clave_unidad, objeto_impuesto
                FROM mercancia WHERE id=%s AND empresa_id=%s''',
                (ident, empresa_id))
            fila = cursor.fetchone()
        partida['fiscal_historico'] = dict(
            origen='ticket', fuente='mercancia', verificada=False,
            estado='pendiente_verificacion' if fila else 'mercancia_no_disponible',
            **dict(zip(FORMATOS, fila if fila else (None, None, None))))
    return resultado


def validar_clasificacion(form):
    # No existe un estado verificado persistible en esta fase, aun con POST manual.
    if set(form) - set(FORMATOS):
        raise ValueError('Solo se permite capturar los tres campos fiscales pendientes.')
    valores = []
    for campo, formato in FORMATOS.items():
        if hasattr(form, 'getlist') and len(form.getlist(campo)) > 1:
            raise ValueError('Campo fiscal repetido: ' + campo)
        valor = form.get(campo)
        if valor is not None and not isinstance(valor, str):
            raise ValueError('Formato invalido: ' + campo)
        valor = valor.strip() if valor else None
        valor = valor or None
        if valor is not None and not re.fullmatch(formato, valor):
            raise ValueError('Formato invalido: ' + campo)
        valores.append(valor)
    return tuple(valores)


def guardar_clasificacion(cursor, mercancia_id, empresa_id, form):
    if type(empresa_id) is not int or empresa_id <= 0:
        raise ValueError('Empresa autenticada invalida.')
    valores = validar_clasificacion(form)
    cursor.execute('SELECT id FROM mercancia WHERE id=%s AND empresa_id=%s',
                   (mercancia_id, empresa_id))
    if cursor.fetchone() is None:
        raise LookupError('Mercancia no disponible para esta empresa.')
    cursor.execute('''UPDATE mercancia
        SET clave_prod_serv=%s, clave_unidad=%s, objeto_impuesto=%s
        WHERE id=%s AND empresa_id=%s''', valores + (mercancia_id, empresa_id))
