import hmac
import secrets
from unittest.mock import MagicMock

import pytest

import make_video_links


@pytest.fixture
def db():
    conn = MagicMock()
    return conn, conn.cursor.return_value.__enter__.return_value


def test_generate_company_link(db):
    conn, cur = db
    cur.fetchall.return_value = [(123,)]
    secret = secrets.token_hex(32)
    links = make_video_links.generate_links(conn, secret, "https://example.org/", "ACME")
    token = hmac.new(secret.encode(), b"123", "sha256").hexdigest()
    assert links == [f"https://example.org/watch?id={token}"]
    select, update = cur.execute.call_args_list
    assert "JOIN videos" in select.args[0] and "link_token IS NULL" in select.args[0]
    assert select.args[1] == (False, "ACME", "ACME")
    assert update.args[1] == (token, 123)


def test_no_eligible_videos(db):
    conn, cur = db
    cur.fetchall.return_value = []
    assert make_video_links.generate_links(conn, secrets.token_hex(), "http://localhost") == []
    cur.execute.assert_called_once()


def test_cli_force_and_base_url(db, monkeypatch, capsys):
    conn, cur = db
    cur.fetchall.return_value = [(1,), (2,)]
    monkeypatch.setattr(make_video_links, "get_connection", lambda: conn)
    monkeypatch.setenv("VIDEO_LINK_SECRET", secrets.token_hex())
    monkeypatch.setenv("VIDEO_BASE_URL", "https://example.org")
    monkeypatch.setattr("sys.argv", ["make_video_links.py", "--force"])
    make_video_links.main()
    urls = capsys.readouterr().out.splitlines()
    assert len(set(urls)) == 2
    assert all(url.startswith("https://example.org/watch?id=") for url in urls)
    assert cur.execute.call_args_list[0].args[1] == (True, None, None)


def test_cli_requires_secret(monkeypatch, capsys):
    monkeypatch.setenv("VIDEO_LINK_SECRET", "")
    monkeypatch.setattr("sys.argv", ["make_video_links.py"])
    with pytest.raises(SystemExit):
        make_video_links.main()
    assert "VIDEO_LINK_SECRET" in capsys.readouterr().err
