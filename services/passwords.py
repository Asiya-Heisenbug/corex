import bcrypt
from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError
from zxcvbn import zxcvbn

_PASSWORD_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


def hash_password(password):
    return _PASSWORD_HASHER.hash(password)


def verify_password(password, encoded_hash):
    if not isinstance(password, str) or not isinstance(encoded_hash, str):
        return False, False

    if encoded_hash.startswith("$argon2id$"):
        try:
            _PASSWORD_HASHER.verify(encoded_hash, password)
        except (VerificationError, ValueError, TypeError):
            return False, False
        return True, _PASSWORD_HASHER.check_needs_rehash(encoded_hash)

    if encoded_hash.startswith(("$2a$", "$2b$", "$2y$")):
        try:
            valid = bcrypt.checkpw(password.encode("utf-8"), encoded_hash.encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            return False, False
        return valid, valid

    return False, False


def password_meets_policy(password, user_inputs=()):
    if not isinstance(password, str) or len(password) < 10 or len(password) > 1024:
        return False
    score = zxcvbn(password, user_inputs=list(user_inputs)).get("score", 0)
    return score >= 3
