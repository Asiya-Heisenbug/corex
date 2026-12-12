import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

_argon = PasswordHasher()


def verify_password(stored_hash, password):
    if not stored_hash or not password:
        return False
    if stored_hash.startswith("$argon2"):
        try:
            return _argon.verify(stored_hash, password)
        except (VerifyMismatchError, InvalidHashError):
            return False
    if stored_hash.startswith("$2"):
        return bcrypt.checkpw(password.encode(), stored_hash.encode())
    return False