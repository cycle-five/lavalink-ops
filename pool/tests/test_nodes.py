from app import nodes


def test_token_is_stored_hashed(conn):
    token = nodes.create(conn, "alpha", 100)
    dump = " ".join(
        str(v) for row in conn.execute("SELECT * FROM nodes") for v in tuple(row)
    )
    assert token not in dump
    row = conn.execute("SELECT token_hash FROM nodes").fetchone()
    assert len(row["token_hash"]) == 64


def test_authenticate_accepts_only_the_exact_token(conn):
    token = nodes.create(conn, "alpha", 100)
    other = nodes.create(conn, "beta", 100)
    a = nodes.authenticate(conn, token)
    b = nodes.authenticate(conn, other)
    assert a is not None and b is not None and a != b
    assert nodes.authenticate(conn, token + "x") is None
    assert nodes.authenticate(conn, token[:-1]) is None
    assert nodes.authenticate(conn, "") is None


def test_revoked_node_fails_and_revoke_reports(conn):
    token = nodes.create(conn, "alpha", 100)
    assert nodes.revoke(conn, "alpha", 200) is True
    assert nodes.authenticate(conn, token) is None
    assert nodes.revoke(conn, "alpha", 300) is False
    assert nodes.revoke(conn, "nope", 300) is False


def test_duplicate_name_is_rejected(conn):
    import pytest

    nodes.create(conn, "alpha", 1)
    with pytest.raises(nodes.DuplicateNode):
        nodes.create(conn, "alpha", 2)


def test_list_all_never_exposes_the_hash(conn):
    nodes.create(conn, "alpha", 1)
    rows = nodes.list_all(conn)
    assert rows[0]["name"] == "alpha"
    assert "token_hash" not in rows[0].keys()
