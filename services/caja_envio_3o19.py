"""Prototipo de contrato 3O.19; sin SQL, transporte ni integración activa.

El puerto debe adquirir por CAS y confirmar COMMIT antes de retornar True.
No es una implementación durable ni habilita emisión.
"""
from services.cfdi_pac_service import ErrorPAC


def enviar_reservado(puerto, identidad, enviar):
    """Identidad inmutable: empresa/documento/intento/hash XML/hash JSON/clave.

    Un error de adquisición (incluso COMMIT ambiguo) impide invocar enviar.
    Confirmar también queda dentro del manejo conservador de incertidumbre.
    """
    if puerto.iniciar_envio(identidad) is not True:
        raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
    try:
        respuesta = enviar()
        puerto.confirmar(identidad, respuesta)
    except Exception:
        try:
            puerto.marcar_incierto(identidad, 'PAC_ERROR_RESULTADO_INCIERTO')
        except Exception:
            pass  # ENVIO_INICIADO durable sigue bloqueando aunque falle SQL.
        raise ErrorPAC('PAC_ERROR_RESULTADO_INCIERTO') from None
    return respuesta
