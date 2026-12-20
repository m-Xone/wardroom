"""What can go wrong, by what the caller should do about it. No message holds a key, a token or any content: they name
table, column and key id, and end up in logs."""
from __future__ import annotations


class CryptoError(Exception):
    """Every error of this package."""


class DecryptError(CryptoError):
    """The value is damaged, was changed, or belongs to another place. Show an error, never the value or an empty one."""


class PlaintextError(DecryptError):
    """Unencrypted text where only ciphertext is accepted: somebody wrote to the database past Wardroom."""


class UnknownKey(DecryptError):
    """Encrypted under a key that this scope does not have: a row moved from another thread, or a key that is gone."""


class NoKeys(CryptoError):
    """This user or thread has no keys, and the caller did not ask for them to be made."""


class KeysNotLoaded(CryptoError):
    """The keys have left memory since the scope was opened (expired or evicted). Open it again."""


class KeysDestroyed(CryptoError):
    """The user's keys were destroyed on purpose. Nothing of theirs can be read again."""


class KeyStoreError(CryptoError):
    """The key store cannot be used as it is. The message is for the operator."""


class KMSError(CryptoError):
    """The organization key could not be used."""


class KMSUnavailable(KMSError):
    """The KMS did not answer, or not usefully. Temporary: pause and try again."""


class KMSRefused(KMSError):
    """The KMS answered no. Trying again will not help; somebody has to change something."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status
