"""Refresh-token handling: a wrapper that cannot print, and sealing at rest."""

from dataclasses import dataclass

from cryptography.fernet import Fernet


@dataclass(frozen=True, repr=False)
class Token:
    """A secret string. Only ``reveal()`` returns the value; repr/str never do."""

    value: str

    def reveal(self) -> str:
        return self.value

    def __repr__(self) -> str:
        return "<token>"

    __str__ = __repr__


class TokenBox:
    def __init__(self, key: str) -> None:
        self._fernet = Fernet(key.encode())

    def seal(self, token: Token) -> bytes:
        return self._fernet.encrypt(token.reveal().encode())

    def open(self, blob: bytes) -> Token:
        # Fernet's InvalidToken carries no plaintext; chain suppressed anyway
        # so a traceback never shows more than the failure.
        try:
            return Token(self._fernet.decrypt(blob).decode())
        except Exception:
            raise ValueError("cannot open sealed token") from None


def generate_key() -> str:
    return Fernet.generate_key().decode()
