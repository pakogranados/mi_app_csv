"""Preparacion administrativa pura. Sin rutas, SQL ejecutable ni conexion.

Solo admite empresas cuya operacion completa corresponde a una ubicacion.
El ID de sucursal lo asignara la persistencia, nunca el formulario.
"""


def preparar_alta_sucursal(contexto, formulario, *, autorizar):
    empresa = contexto.get('empresa_id')
    usuario = contexto.get('usuario_id')
    if (contexto.get('autenticado') is not True
            or any(type(v) is not int or v <= 0 for v in (empresa, usuario))
            or not autorizar(usuario, empresa, 'administrar_sucursal_fiscal')):
        raise ValueError('SUCURSAL_ADMIN_NO_AUTORIZADO')
    if any(k in formulario for k in ('sucursal_id', 'empresa_id', 'usuario_id')):
        raise ValueError('IDENTIDAD_DESDE_CLIENTE_NO_ADMITIDA')
    if formulario.get('ubicacion_unica_confirmada') != 'si':
        raise ValueError('EMPRESA_MULTISUCURSAL_NO_ADMITIDA')
    datos = {}
    for clave, limite in (('nombre', 160), ('domicilio', 500), ('referencia_evidencia', 500)):
        valor = formulario.get(clave)
        if type(valor) is not str or not valor.strip() or len(valor.strip()) > limite:
            raise ValueError('SUCURSAL_EVIDENCIA_REQUERIDA')
        datos[clave] = valor.strip()
    return dict(empresa_id=empresa, confirmado_por=usuario,
                ubicacion_unica_confirmada=True, **datos)


def resolver_sucursal_operativa(empresa_id, fila_persistida):
    """Solo fila interna leida por empresa en la transaccion de una venta NUEVA.

    No usar para reconstruir ventas anteriores ni recibirla del navegador.
    """
    fila = fila_persistida
    if (type(empresa_id) is not int or empresa_id <= 0 or not fila
            or type(fila.get('empresa_id')) is not int
            or fila['empresa_id'] != empresa_id
            or type(fila.get('id')) is not int or fila['id'] <= 0
            or fila.get('ubicacion_unica_confirmada') != 1
            or not fila.get('referencia_evidencia')):
        raise ValueError('SUCURSAL_NO_VERIFICABLE')
    return fila['id']


def leer_sucursal_venta_nueva(cursor, empresa_id):
    """Lectura interna en la transaccion del cobro. Nunca resuelve historicos."""
    try:
        cursor.execute(
            'SELECT id, empresa_id, ubicacion_unica_confirmada, referencia_evidencia '
            'FROM fiscal_sucursal_operativa WHERE empresa_id = %s LOCK IN SHARE MODE',
            (empresa_id,))
        fila = cursor.fetchone()
    except Exception as error:
        # Instalacion pendiente: conservar el cobro y la ausencia de evidencia.
        codigo = getattr(error, 'errno', None)
        if codigo is None and error.args:
            codigo = error.args[0]
        if codigo == 1146:
            return None
        raise
    if fila is not None and not isinstance(fila, dict):
        fila = dict(zip(('id', 'empresa_id', 'ubicacion_unica_confirmada',
                         'referencia_evidencia'), fila))
    try:
        return resolver_sucursal_operativa(empresa_id, fila)
    except ValueError:
        return None


def registrar_sucursal(cursor, contexto, formulario):
    """Alta inmutable con permiso y pertenencia vigentes en BD; commit externo."""
    def autorizar(usuario, empresa, permiso):
        cursor.execute(
            "SELECT u.id FROM usuarios u WHERE u.id = %s AND u.activo = 1 "
            "AND u.rol = 'admin' AND (u.empresa_id = %s OR EXISTS "
            "(SELECT 1 FROM usuarios_empresas ue WHERE ue.usuario_id = u.id "
            "AND ue.empresa_id = %s AND ue.estado = 'activo')) FOR UPDATE",
            (usuario, empresa, empresa))
        return cursor.fetchone() is not None

    datos = preparar_alta_sucursal(contexto, formulario, autorizar=autorizar)
    cursor.execute(
        'INSERT INTO fiscal_sucursal_operativa '
        '(empresa_id, nombre, domicilio, referencia_evidencia, '
        'ubicacion_unica_confirmada, confirmado_por) VALUES (%s, %s, %s, %s, %s, %s)',
        tuple(datos[k] for k in ('empresa_id', 'nombre', 'domicilio',
              'referencia_evidencia', 'ubicacion_unica_confirmada', 'confirmado_por')))
    return cursor.lastrowid
