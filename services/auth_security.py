from services.passwords import password_meets_policy as _password_meets_policy


def password_meets_policy(password, user_inputs=()):
    return _password_meets_policy(password, user_inputs)


def next_token_version(user):
    return current_token_version(user) + 1


def current_token_version(user):
    return int(user.get("token_version", user.get("tokenVersion", 0)))
