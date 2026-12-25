import hashlib
from app.services.auth_service import AuthService


def test_password_transition():
    salt = "a" * 32
    legacy = salt + ":" + hashlib.sha256((salt + "example").encode()).hexdigest()
    assert AuthService.verify_password("example", legacy)
    assert AuthService.needs_rehash(legacy)
    current = AuthService.hash_password("example")
    assert current.startswith("$argon2id$")
    assert not AuthService.needs_rehash(current)
    assert AuthService.verify_password("example", current)
    for encoded in (legacy, current, "$argon2id$broken", ""):
        assert not AuthService.verify_password("incorrect", encoded)
