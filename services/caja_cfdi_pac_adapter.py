"""3O.11: puente del ensayo 3O.9 al contrato SQL existente, sin activacion.

No instala rutas, conexiones, transporte ni cambia el orquestador aprobado.
Los estados enviado/rechazado son evidencia local de simulacion, nunca ENUM SQL.
"""
from copy import deepcopy
from hashlib import sha256
import json

from services.caja_cfdi_orquestador import OrquestadorFiscal, DoblePAC
from services.caja_cfdi_durable import LectorFiscalAutenticado
from services.cfdi_pac_repository import RepositorioPAC
from services.cfdi_pac_service import ErrorPAC, emitir_con_reserva


def proyectar_reserva(reserva):
    """Columnas reales a contrato 3O.7; conserva XML y snapshot congelados."""
    r = deepcopy(reserva)
    t = r['ticket']
    if 'huella_snapshot' in t:
        if 'hash_snapshot' in t and t['hash_snapshot'] != t['huella_snapshot']:
            raise ErrorPAC('HASH_SNAPSHOT_INVALIDO')
        t['hash_snapshot'] = t.pop('huella_snapshot')
    for campo in ('emisor', 'receptor'):
        valor = r['documento'][campo]
        if isinstance(valor, (str, bytes)):
            r['documento'][campo] = json.loads(valor)
    return r


def estado_fiscal(documento, intento=None):
    """Proyeccion conservadora: en_proceso acredita reserva, nunca envio."""
    if intento is not None:
        if intento['estado'] == 'resultado_desconocido':
            return 'incierto'
        if intento['estado'] == 'en_proceso':
            return 'reservado'
        if (intento['estado'] == 'completada' and intento['respuesta'] is not None
                and intento['respuesta'].simulado is False
                and intento['respuesta'].xml_timbrado is not None
                and documento['estado_emision'] == 'timbrado'
                and documento['resultado_emision'] == 'confirmado'
                and documento['uuid'] == intento['respuesta'].uuid):
            return 'timbrado'
        raise ErrorPAC('ESTADO_FISCAL_INCONSISTENTE')
    if (documento['estado_emision'] == 'borrador'
            and documento['resultado_emision'] == 'sin_resultado'
            and documento['uuid'] is None):
        return 'borrador'
    return 'incierto'


class AdaptadorPAC:
    """Puerto reservar/confirmar/incierto y consulta por intento, sin archivos.

    Cada llamada usa el repositorio inyectado. En esta fase SOLO se instancia
    con fabrica DB-API doble. simular admite exclusivamente DoblePAC.
    """
    def __init__(self, repositorio):
        if type(repositorio) is not RepositorioPAC:
            raise ErrorPAC('REPOSITORIO_PAC_REQUERIDO')
        self.repositorio = repositorio
        self._nuevos = set()

    @staticmethod
    def _identidad(empresa, documento, huella):
        if (any(type(v) is not int or v <= 0 for v in (empresa, documento))
                or type(huella) is not str or len(huella) != 64
                or any(c not in '0123456789abcdef' for c in huella)):
            raise ErrorPAC('IDENTIDAD_INVALIDA')

    def reservar(self, empresa, documento, clave, huella):
        self._identidad(empresa, documento, huella)
        if documento == 5:
            raise ErrorPAC('DOCUMENTO_5_SINTETICO_NO_EMITIBLE')
        self._identidad(empresa, documento, clave)
        # Documento 4 solo se consulta: ni siquiera se crea un alias nuevo.
        if documento == 4:
            raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
        r = self.repositorio.reservar(empresa, documento, clave, huella)
        if r['nueva']:
            self._nuevos.add((empresa, r['id']))
        return r

    def consultar(self, empresa, documento, huella):
        self._identidad(empresa, documento, huella)
        intento = self.repositorio.leer_intento(empresa, documento, huella)
        return dict(intento=intento, reenviar=False,
                    accion='CONSULTAR_SIN_REENVIAR')

    def marcar_incierto(self, empresa, intento_id, codigo):
        if (empresa, intento_id) not in self._nuevos:
            raise ErrorPAC('INTENTO_NO_RESERVADO_POR_ADAPTADOR')
        self.repositorio.marcar_incierto(empresa, intento_id, codigo)
        self._nuevos.discard((empresa, intento_id))

    def confirmar(self, empresa, intento_id, respuesta):
        if (empresa, intento_id) not in self._nuevos:
            raise ErrorPAC('INTENTO_NO_RESERVADO_POR_ADAPTADOR')
        self.repositorio.confirmar(empresa, intento_id, respuesta)
        self._nuevos.discard((empresa, intento_id))

    def reservar_envio(self, identidad):
        self._identidad(identidad.empresa, identidad.documento, identidad.hash_xml)
        if identidad.documento in (4, 5):
            raise ErrorPAC('INTENTO_PENDIENTE_CONCILIACION')
        return self.repositorio.reservar_envio(identidad)

    def consultar_envio(self, solicitud):
        return self.repositorio.estado_envio(solicitud)

    def enviar_durable(self, solicitud, enviar):
        from services.caja_envio_durable import PuertoEnvio
        from services.caja_envio_3o19 import enviar_reservado
        return enviar_reservado(PuertoEnvio(self.repositorio), solicitud, enviar)

    def simular(self, *, lector, doble, **contexto):
        if type(doble) is not DoblePAC or type(lector) is not LectorFiscalAutenticado:
            raise ErrorPAC('SOLO_DOBLES_OFFLINE_3O11')
        # Se reutilizan autenticacion, permisos y preparacion fiscal existentes.
        reserva = lector.leer(**{k: contexto[k] for k in
            ('empresa_id', 'documento_id', 'usuario_id', 'expediente_fiscal')})
        paquete = OrquestadorFiscal(leer_reserva=lambda *a: reserva,
            autorizar=lambda *a: True).preparar(**contexto)
        empresa, documento = paquete['empresa_id'], paquete['documento_id']
        clave = sha256(f"{empresa}:{paquete['clave']}".encode()).hexdigest()
        eventos = []

        def ejecutar():
            eventos.append('enviado')
            try:
                return doble.ejecutar()
            except ErrorPAC as error:
                if str(error) == 'RECHAZO_DEFINITIVO_DOBLE':
                    eventos.append('rechazado')
                raise

        try:
            respuesta = emitir_con_reserva(self, empresa, documento, clave,
                                          paquete['hash_xml'], ejecutar)
        except Exception as error:
            codigo = str(error) if isinstance(error, ErrorPAC) else 'PERSISTENCIA_PAC_INCIERTA'
            return dict(estado='incierto', codigo=codigo, eventos_simulados=eventos,
                        reenviar=False, enviado=False, simulacion=True,
                        timbrado_habilitado=False)
        return dict(estado='timbrado', respuesta_fixture=respuesta,
                    eventos_simulados=eventos, reenviar=False, enviado=False,
                    simulacion=True, timbrado_habilitado=False)
