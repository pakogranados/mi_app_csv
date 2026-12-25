"""Documentación interna: catálogo explícito, sin conexiones de base de datos."""
from pathlib import Path
import stat
from zipfile import ZipFile, BadZipFile
from xml.etree import ElementTree as ET
from flask import Blueprint, abort, current_app, render_template, request, send_file, session
from utils.decorators import require_login

bp = Blueprint("documentacion_tecnica", __name__, url_prefix="/documentacion-tecnica")
DOCUMENTOS = {
    "especificacion-maestra-cfdi-v1": {
        "titulo": "Especificación Maestra CFDI ERP CajaSys v1",
        "archivo": "Especificacion_Maestra_CFDI_ERP_CajaSys_v1.docx",
    }
}

@bp.before_request
def autorizar():
    if not session.get("usuario_id") or not session.get("empresa_id"):
        abort(401)
    if session.get("rol") != "admin":
        abort(403)

@bp.after_request
def privacidad(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response

def ruta_documento(documento):
    base = Path(current_app.root_path)
    path = base / "docs" / "modulos" / "facturacion_cfdi" / documento["archivo"]
    try:
        for candidate in [path, *path.parents]:
            if candidate == base.parent:
                break
            info = candidate.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return None
        if not path.is_file() or not path.resolve().is_relative_to(base.resolve()):
            return None
    except OSError:
        return None
    return path

@bp.get("")
@require_login
def indice():
    documentos = [
        dict(info, id=identificador, disponible=ruta_documento(info) is not None)
        for identificador, info in DOCUMENTOS.items()
    ]
    return render_template("documentacion_tecnica.html", documentos=documentos)

def contenido_docx(path):
    """Extrae texto y tablas sin ejecutar ni incorporar HTML del documento."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with ZipFile(path) as archivo:
        info = archivo.getinfo("word/document.xml")
        if info.file_size > 16 * 1024 * 1024:
            raise ValueError("Documento demasiado grande")
        xml = archivo.read(info)
    if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
        raise ValueError("Declaraciones XML no admitidas")
    body = ET.fromstring(xml).find("w:body", ns)
    if body is None:
        raise ValueError("Documento sin contenido")

    def texto(elemento):
        partes = []
        for nodo in elemento.iter():
            if nodo.tag == "{" + ns["w"] + "}t":
                partes.append(nodo.text or "")
            elif nodo.tag in ("{" + ns["w"] + "}br", "{" + ns["w"] + "}cr"):
                partes.append("\n")
            elif nodo.tag == "{" + ns["w"] + "}tab":
                partes.append("\t")
        return "".join(partes)

    bloques = []
    for elemento in body:
        if elemento.tag == "{" + ns["w"] + "}p":
            bloques.append({"tipo": "parrafo", "texto": texto(elemento)})
        elif elemento.tag == "{" + ns["w"] + "}tbl":
            filas = [["\n".join(texto(p) for p in celda.findall("w:p", ns))
                      for celda in fila.findall("w:tc", ns)]
                     for fila in elemento.findall("w:tr", ns)]
            bloques.append({"tipo": "tabla", "filas": filas})
    return bloques


@bp.get("/<documento_id>")
@require_login
def consultar(documento_id):
    documento = DOCUMENTOS.get(documento_id)
    if documento is None:
        abort(404)
    path = ruta_documento(documento)
    if path is None:
        abort(404)
    if request.args.get("descargar") == "1":
        return send_file(
            path,
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            as_attachment=True,
            download_name=documento["archivo"],
            conditional=False, etag=False, max_age=0,
        )
    try:
        bloques = contenido_docx(path)
    except (OSError, BadZipFile, KeyError, ET.ParseError, ValueError, RuntimeError, NotImplementedError):
        abort(422, description="No se pudo mostrar el documento. Puede descargar el DOCX desde el listado.")
    return render_template("documentacion_tecnica_consulta.html",
                           documento=documento, documento_id=documento_id, bloques=bloques)
