"""Password storage and login regression tests, isolated from real databases."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

import database
import main
import password_security
from password_security import PREFIX, authenticate_user, hash_password, verify_password


@pytest.fixture
def auth_db(tmp_path, monkeypatch):
    path = str(tmp_path / "auth.db")
    conn = sqlite3.connect(path)
    database.init_db_tables(conn)
    conn.close()
    monkeypatch.setattr(database, "get_db_path", lambda: path)
    return path


def add_user(path, username, stored, role="student"):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO users (name, username, password, role, class_name) VALUES (?, ?, ?, ?, ?)",
            ("Test user", username, stored, role, "10A"),
        )


def stored_password(path, username):
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT password FROM users WHERE username = ?", (username,)).fetchone()[0]


def test_hash_has_unique_salt_and_verifies_unicode():
    password = "test-كلمة-🔐"
    first, second = hash_password(password), hash_password(password)
    assert first != second
    assert first.startswith(PREFIX)
    assert password not in first
    assert verify_password(password, first)
    assert not verify_password("incorrect", first)


@pytest.mark.parametrize("stored", [
    "plain-text", "pbkdf2_sha256$broken", "pbkdf2_sha256$999999999999$aa$bb",
    "pbkdf2_sha256$600000$not-hex$not-hex", "pbkdf2_sha256$600000$aa$bb", "", None,
])
def test_malformed_hashes_fail_closed(stored):
    assert not verify_password("test", stored)


def test_login_route_uses_hashes(auth_db):
    add_user(auth_db, "new_user", hash_password("new-password"))
    with TestClient(main.app) as client:
        good = client.post("/login", data={"username": "new_user", "password": "new-password"}, follow_redirects=False)
        assert good.status_code == 303
        assert good.headers["location"] == "/student/dashboard"
        assert good.cookies.get("user_id")
        bad = client.post("/login", data={"username": "new_user", "password": "wrong"})
        assert bad.status_code == 400
        assert "user_id" not in bad.cookies


def test_only_one_login_route_is_registered():
    routes = [r for r in main.app.routes if getattr(r, "path", "") == "/login"]
    methods = [getattr(r, "methods", set()) or set() for r in routes]
    assert sum(1 for m in methods if "POST" in m) == 1
    assert sum(1 for m in methods if "GET" in m) == 1


def test_legacy_login_upgrades_only_after_success(auth_db):
    add_user(auth_db, "legacy", "old-password")
    with TestClient(main.app) as client:
        failed = client.post("/login", data={"username": "legacy", "password": "wrong"})
        assert failed.status_code == 400
        assert stored_password(auth_db, "legacy") == "old-password"
        for _ in range(2):
            response = client.post("/login", data={"username": " legacy ", "password": " old-password "}, follow_redirects=False)
            assert response.status_code == 303
            upgraded = stored_password(auth_db, "legacy")
            assert upgraded.startswith(PREFIX)
            assert verify_password("old-password", upgraded)
        assert stored_password(auth_db, "legacy") == upgraded


def test_unknown_user_and_malformed_hash_rejected(auth_db):
    add_user(auth_db, "broken", "pbkdf2_sha256$broken")
    conn = database.get_db()
    try:
        assert authenticate_user(conn, "missing", "whatever") is None
        assert authenticate_user(conn, "broken", "pbkdf2_sha256$broken") is None
    finally:
        conn.close()


def test_seeded_accounts_hashed_without_replacing_existing(auth_db):
    add_user(auth_db, "custom_user", "keep-this-legacy-value")
    conn = database.get_db()
    database.seed_initial_data(conn)
    rows = conn.execute("SELECT username, password, role FROM users WHERE username != 'custom_user'").fetchall()
    assert len(rows) == 64  # custom_user already occupies the admin's seed id.
    for row in rows:
        expected = "teacher123" if row["role"] == "teacher" else "student123"
        assert row["password"].startswith(PREFIX)
        assert verify_password(expected, row["password"])
    assert stored_password(auth_db, "custom_user") == "keep-this-legacy-value"
    before = {row["username"]: row["password"] for row in rows}
    database.seed_initial_data(conn)
    after = dict(conn.execute("SELECT username, password FROM users WHERE username != 'custom_user'").fetchall())
    assert before == after
    conn.close()


def test_fresh_seed_admin_and_all_roles(auth_db):
    conn = database.get_db()
    database.seed_initial_data(conn)
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 65
    for username, password in [("nour_admin", "admin123"), ("t_ahmad", "teacher123"), ("std_10a_01", "student123")]:
        assert verify_password(password, stored_password(auth_db, username))
        assert authenticate_user(conn, username, password) is not None
    # Every new seed gets an independent salt, even for shared demo passwords.
    assert conn.execute("SELECT COUNT(DISTINCT password) FROM users").fetchone()[0] == 65
    conn.close()


def test_login_route_upgrades_legacy_teacher(auth_db):
    add_user(auth_db, "legacy_teacher", "legacy-password", "teacher")
    with TestClient(main.app) as client:
        response = client.post(
            "/login",
            data={"username": "legacy_teacher", "password": "legacy-password"},
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/teacher/dashboard"
    assert verify_password("legacy-password", stored_password(auth_db, "legacy_teacher"))


def test_every_rejection_spends_a_password_verification(auth_db, monkeypatch):
    """A rejected login costs the same work whether or not the username exists."""
    add_user(auth_db, "legacy_timing", "plain-timing")
    calls = []
    real_pbkdf2 = password_security.hashlib.pbkdf2_hmac

    def counting_pbkdf2(*args, **kwargs):
        calls.append(1)
        return real_pbkdf2(*args, **kwargs)

    monkeypatch.setattr(password_security.hashlib, "pbkdf2_hmac", counting_pbkdf2)
    conn = database.get_db()
    try:
        calls.clear()
        assert authenticate_user(conn, "no_such_user", "whatever") is None
        assert calls, "unknown username answered without a password verification"
        calls.clear()
        assert authenticate_user(conn, "legacy_timing", "wrong-password") is None
        assert calls, "legacy rejection answered without a password verification"
        calls.clear()
        assert authenticate_user(conn, "legacy_timing", "plain-timing") is not None
        assert calls, "legacy upgrade stored a hash without hashing"
    finally:
        conn.close()
