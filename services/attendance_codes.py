import secrets

CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_DIGITS = "0123456789"
CODE_LETTER_COUNT = 4
CODE_DIGIT_COUNT = 7
CODE_LENGTH = CODE_LETTER_COUNT + CODE_DIGIT_COUNT


def generate_attendance_code():
    letters = "".join(secrets.choice(CODE_LETTERS) for _ in range(CODE_LETTER_COUNT))
    digits = "".join(secrets.choice(CODE_DIGITS) for _ in range(CODE_DIGIT_COUNT))
    return letters + digits


def normalize_attendance_code(raw):
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())