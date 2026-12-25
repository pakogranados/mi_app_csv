"""3O.9: integración cerrada a SQL/red; persistencia exclusivamente con doble.

El lector recibe puertos internos del servidor, nunca identidad de un formulario.
No instala rutas ni abre conexiones. La activación SQL requiere otra fase.
"""
from copy import deepcopy
from hashlib import sha256
import json

from services.caja_cfdi_preparacion import preparar_reserva
from services.caja_cfdi_orquestador import OrquestadorFiscal, DiarioEnsayo, DoblePAC
from services.cfdi_facturama_ensayo import guardar_nuevo, codificar
from services.cfdi_pac_repository import RepositorioPAC
from services.cfdi_pac_service import ErrorPAC, datos_respuesta_pac, emitir_con_reserva


class LectorFiscalAutenticado:
    def __init__(self, *, sesion_actual, permite, cargar_reserva):
        self._sesion, self._permite, self._cargar = sesion_actual, permite, cargar_reserva

    def leer(self, *, empresa_id, documento_id, usuario_id, expediente_fiscal):
        if any(type(v) is not int or v <= 0 for v in
               (empresa_id, documento_id, usuario_id)):
            raise ErrorPAC('IDENTIDAD_INVALIDA')
        sesion = self._sesion()
        if (not sesion or sesion.get('autenticado') is not True
                or sesion.get('usuario_id') != usuario_id
                or sesion.get('empresa_id') != empresa_id):
            raise ErrorPAC('SESION_FISCAL_INVALIDA')
        if self._permite(empresa_id, usuario_id, documento_id) is not True:
            raise ErrorPAC('FACTURACION_NO_AUTORIZADA')
        if documento_id == 5:
            raise ErrorPAC('DOCUMENTO_5_SINTETICO_NO_EMITIBLE')
        reserva = deepcopy(self._cargar(empresa_id, documento_id))
        if not reserva:
            raise ErrorPAC('DOCUMENTO_NO_ENCONTRADO')
        preparar_reserva(**reserva, empresa_id=empresa_id,
                        documento_id=documento_id, expediente_fiscal=expediente_fiscal)
        return reserva


class RepositorioPACDobleDurable(RepositorioPAC):
    """Contrato RepositorioPAC sobre archivos exclusivos de ensayo, sin DB-API.

    Nunca usar como evidencia fiscal real. Una caída conserva la exclusión.
    Las transiciones son evidencia del ensayo; no cambian fiscal_documento.
    """
    def __init__(self, ruta):
        self.diario = DiarioEnsayo(ruta)

    def reservar(self, empresa, documento, clave, huella):
        return self.diario.reservar(empresa, documento, clave, huella)

    def _ruta(self, empresa, ident):
        return self.diario.ruta / f'{empresa}-{ident}'

    def transicion(self, empresa, ident, estado):
        permitidos = dict(preparado=(), enviado=('preparado',),
                          timbrado=('enviado',), rechazado=('enviado',),
                          incierto=('enviado',))
        ruta = self._ruta(empresa, ident)
        if estado not in permitidos or not (ruta / 'reserva.json').exists():
            raise ErrorPAC('TRANSICION_INVALIDA')
        if any(not (ruta / (previo + '.json')).exists() for previo in permitidos[estado]):
            raise ErrorPAC('TRANSICION_INVALIDA')
        if any((ruta / (s + '.json')).exists() for s in ('timbrado', 'rechazado', 'incierto')):
            raise ErrorPAC('TRANSICION_TERMINAL')
        guardar_nuevo(ruta / (estado + '.json'), codificar(dict(estado=estado, simulacion=True)))

    def marcar_incierto(self, empresa, ident, codigo):
        self.transicion(empresa, ident,
            'rechazado' if codigo == 'RECHAZO_DEFINITIVO_DOBLE' else 'incierto')

    def confirmar(self, empresa, ident, respuesta):
        datos_respuesta_pac(respuesta)
        if respuesta.simulado is not True:
            raise ErrorPAC('SOLO_RESPUESTA_SIMULADA')
        self.diario.confirmar(empresa, ident, respuesta)
        self.transicion(empresa, ident, 'timbrado')

    def verificar_conciliable(self, empresa, ident):
        if not (self._ruta(empresa, ident) / 'reserva.json').exists():
            raise ErrorPAC('SOLICITUD_NO_ENCONTRADA')


class ConsultaPACSimulada:
    """Consulta ligada a la reserva durable; no inventa UUID ni libera intentos."""
    def __init__(self):
        self.llamadas = []

    def consultar(self, repositorio, empresa, documento, identidad, huella):
        repositorio.verificar_conciliable(empresa, documento)
        previo = json.loads((repositorio._ruta(empresa, documento) / 'reserva.json').read_bytes())
        if previo != dict(identidad=identidad, huella=huella):
            raise ErrorPAC('CLAVE_IDEMPOTENCIA_CONFLICTO')
        self.llamadas.append((empresa, documento, huella))
        # Incluso no_encontrado no acredita que el PAC no haya recibido el envío.
        return dict(accion='CONSULTAR_SIN_REENVIAR', reenviar=False)


class OrquestadorFiscalDurable:
    def __init__(self, *, lector, repositorio, consulta):
        # Puerta cerrada: ni RepositorioPAC SQL ni transportes arbitrarios.
        if (type(lector) is not LectorFiscalAutenticado
                or type(repositorio) is not RepositorioPACDobleDurable
                or type(consulta) is not ConsultaPACSimulada):
            raise ErrorPAC('SOLO_DOBLES_OFFLINE_3O9')
        self.lector, self.repositorio, self.consulta = lector, repositorio, consulta

    def simular(self, *, doble, **contexto):
        if type(doble) is not DoblePAC:
            raise ErrorPAC('SOLO_DOBLES_OFFLINE_3O9')
        reserva = self.lector.leer(**{k: contexto[k] for k in
            ('empresa_id', 'documento_id', 'usuario_id', 'expediente_fiscal')})
        preparador = OrquestadorFiscal(leer_reserva=lambda *a: reserva, autorizar=lambda *a: True)
        paquete = preparador.preparar(**contexto)
        empresa, documento = paquete['empresa_id'], paquete['documento_id']
        identidad = sha256(f"{empresa}:{paquete['clave']}".encode()).hexdigest()
        repo = self.repositorio
        consulta = self.consulta

        class PuertoReserva:
            def reservar(self, *args):
                r = repo.reservar(*args)
                if not r['nueva']:
                    consulta.consultar(repo, empresa, documento, identidad, paquete['hash_xml'])
                return r

            marcar_incierto = staticmethod(repo.marcar_incierto)
            confirmar = staticmethod(repo.confirmar)

        def ejecutar():
            repo.transicion(empresa, documento, 'preparado')
            repo.transicion(empresa, documento, 'enviado')
            return doble.ejecutar()

        try:
            respuesta = emitir_con_reserva(PuertoReserva(), empresa, documento,
                identidad, paquete['hash_xml'], ejecutar)
        except Exception as error:
            codigo = str(error) if isinstance(error, ErrorPAC) else 'PERSISTENCIA_PAC_INCIERTA'
            return dict(estado='rechazado' if codigo == 'RECHAZO_DEFINITIVO_DOBLE'
                        else 'incierto', codigo=codigo, reenviar=False,
                        enviado=False, simulacion=True, timbrado_habilitado=False)
        return dict(estado='timbrado', respuesta_fixture=respuesta, reenviar=False,
                    enviado=False, simulacion=True, timbrado_habilitado=False)
