import pytest

from app.crypto import Token, TokenBox, generate_key


def test_round_trip(box):
    assert box.open(box.seal(Token("1//secret"))).reveal() == "1//secret"


def test_sealed_blob_does_not_contain_the_token(box):
    assert b"1//secret" not in box.seal(Token("1//secret"))


def test_token_never_prints():
    t = Token("1//secret")
    assert "secret" not in repr(t) and "secret" not in str(t) and "secret" not in f"{t}"


def test_wrong_key_cannot_open(box):
    other = TokenBox(generate_key())
    with pytest.raises(Exception):
        other.open(box.seal(Token("x")))


def test_failed_open_does_not_leak_the_token(box):
    blob = box.seal(Token("1//secret"))
    with pytest.raises(Exception) as exc:
        TokenBox(generate_key()).open(blob)
    assert "secret" not in str(exc.value) and "secret" not in repr(exc.value)
