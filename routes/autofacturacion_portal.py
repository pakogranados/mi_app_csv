"""Blueprint no registrado: formulario de revision offline independiente."""
from secrets import compare_digest, token_urlsafe

from flask import Blueprint, render_template, request, session

from services.autofacturacion_portal import CAMPOS_RECEPTOR, PortalOffline


def crear_blueprint_portal(portal):
    if not isinstance(portal, PortalOffline):
        raise TypeError('Se requiere un portal offline')
    bp = Blueprint('autofacturacion_portal', __name__,
                   template_folder='../templates', url_prefix='/autofacturacion')

    @bp.after_request
    def proteger(respuesta):
        respuesta.headers['Referrer-Policy'] = 'no-referrer'
        respuesta.headers['Cache-Control'] = 'no-store'
        respuesta.headers['X-Content-Type-Options'] = 'nosniff'
        respuesta.headers['Content-Security-Policy'] = (
            "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        return respuesta

    @bp.route('/', methods=['GET', 'POST'])
    def formulario():
        token = session.get('portal_offline_csrf')
        if not isinstance(token, str):
            token = session['portal_offline_csrf'] = token_urlsafe(32)
        resultado, status = None, 200
        if request.method == 'POST':
            enviado = request.form.get('csrf', '')
            if not compare_digest(token.encode(), enviado.encode()):
                resultado, status = dict(codigo='CSRF_INVALIDO'), 403
            elif (set(request.form) != {'csrf', 'folio', 'token_posesion', *CAMPOS_RECEPTOR}
                  or any(len(request.form.getlist(k)) != 1 for k in request.form)):
                resultado, status = dict(codigo='VALIDACION_NO_DISPONIBLE'), 422
            else:
                resultado = portal.revisar({k: request.form[k]
                                           for k in ('folio', 'token_posesion', *CAMPOS_RECEPTOR)})
                status = 200 if resultado['ok'] else 422
        return render_template('autofacturacion_portal.html', csrf=token,
                               resultado=resultado), status

    return bp
