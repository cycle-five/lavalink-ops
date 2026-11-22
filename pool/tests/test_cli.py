from app import cli, db, nodes


def test_node_add_prints_a_token_that_authenticates(tmp_path, capsys):
    path = str(tmp_path / "p.db")
    assert cli.main(["node", "add", "alpha"], db_path=path) == 0
    token = capsys.readouterr().out.strip().splitlines()[-1]
    conn = db.connect(path)
    assert nodes.authenticate(conn, token) is not None


def test_node_list_and_revoke(tmp_path, capsys):
    path = str(tmp_path / "p.db")
    cli.main(["node", "add", "alpha"], db_path=path)
    token = capsys.readouterr().out.strip().splitlines()[-1]
    cli.main(["node", "list"], db_path=path)
    out = capsys.readouterr().out
    assert "alpha" in out and token not in out
    assert cli.main(["node", "revoke", "alpha"], db_path=path) == 0
    assert nodes.authenticate(db.connect(path), token) is None
    assert cli.main(["node", "revoke", "alpha"], db_path=path) == 1


def test_node_add_duplicate_fails(tmp_path, capsys):
    path = str(tmp_path / "p.db")
    assert cli.main(["node", "add", "alpha"], db_path=path) == 0
    capsys.readouterr()
    assert cli.main(["node", "add", "alpha"], db_path=path) == 1
