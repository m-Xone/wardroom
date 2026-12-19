"""Encryption of what users write, with a key of its own for every thread.

    organization key    in a KMS (kms.py: a local file; vault.py: HashiCorp Vault). Never seen here
      wraps user key        one per user, in the key store (keystore.py), unwrapped into memory for a short time
        wraps thread keys       one per thread, and one "personal" key per user for memory and settings
          encrypt content           values.py

A `Keyring` (keyring.py) opens a thread or a user's personal part and hands out a `Scope`, which encrypts and decrypts
without waiting. The other keyed operations (looking up a short string by its keyed hash, naming a blob) are on the
scope as well. This package knows nothing of the main database: what a value belongs to is passed in with it.
"""
from .errors import (CryptoError, DecryptError, KeysDestroyed, KeysNotLoaded, KeyStoreError, KMSError, KMSRefused,
                     KMSUnavailable, NoKeys, PlaintextError, UnknownKey)
from .keyring import Keyring, Mode, Scope
from .keystore import KeyStore
from .kms import KMS, LocalKeyFile
from .values import protect_plain, reserved
from .vault import VaultTransit

__all__ = ["CryptoError", "DecryptError", "KMS", "KMSError", "KMSRefused", "KMSUnavailable", "KeyStore", "KeyStoreError",
           "KeysDestroyed", "KeysNotLoaded", "Keyring", "LocalKeyFile", "Mode", "NoKeys", "PlaintextError", "Scope",
           "UnknownKey", "VaultTransit", "protect_plain", "reserved"]
