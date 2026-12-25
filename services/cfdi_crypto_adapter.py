"""RSA-SHA256 aislado, sin carga de archivos, contraseñas ni persistencia."""
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa


class AdaptadorRSA:
    """Consume una referencia RSA en memoria; liberar() invalida el adaptador.

    El llamador debe transferir la propiedad y descartar sus propias referencias.
    Liberar referencias no garantiza sobrescribir memoria administrada por OpenSSL.
    """

    def __init__(self, clave):
        if not isinstance(clave, rsa.RSAPrivateKey) or clave.key_size < 2048:
            raise ValueError('LLAVE_RSA_INVALIDA')
        self._clave = clave

    def firmar(self, contenido):
        if self._clave is None:
            raise ValueError('ADAPTADOR_LIBERADO')
        return self._clave.sign(contenido, padding.PKCS1v15(), hashes.SHA256())

    def liberar(self):
        self._clave = None
