"""The BRB tester login from .env at API start (app/brb_setup.py ▸ ensure_tester_login, BRB_TESTER_EMAIL /
BRB_TESTER_PASSWORD): created when missing, signs in, keeps Agent studio edits, follows a new password, and leaves
an address of another company alone."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app import brb_setup
from tests.test_system import _seed_user

BACKEND = Path(__file__).resolve().parents[1]
PASSWORD = "Tester-pass-2026"


@pytest.fixture
def migrated(data_dir, sql) -> Path:  # noqa: ANN001
    _seed_user(sql)  # another company, with aziz@example.uz
    config = Config(str(BACKEND / "alembic.ini"))
    command.stamp(config, "0001_baseline")
    command.upgrade(config, "head")
    return data_dir


@pytest.fixture
def api(migrated) -> TestClient:  # noqa: ANN001, ARG001
    from app.main import create_app

    return TestClient(create_app())


def _sign_in(api: TestClient, email: str, password: str) -> dict:
    return api.post("/actions/signInAction", json={"email": email, "password": password}).json()


def test_nothing_without_both_settings(migrated, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001, ARG001
    monkeypatch.delenv("BRB_TESTER_EMAIL", raising=False)
    monkeypatch.setenv("BRB_TESTER_PASSWORD", PASSWORD)
    assert brb_setup.tester_from_env() is None


def test_created_and_signs_in(api: TestClient, sql, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("BRB_TESTER_EMAIL", "  Tester@BRB.uz ")
    monkeypatch.setenv("BRB_TESTER_PASSWORD", PASSWORD)
    done = brb_setup.tester_from_env()
    assert done == {
        "tenant": "created",
        "login": "created tester@brb.uz",
        "agents": "created agt_brb_info, agt_brb_loanapp",
    }
    assert sql("SELECT tenant_id, name, role, status FROM users WHERE email = 'tester@brb.uz'") == [
        (brb_setup.TENANT_ID, "BRB tester", "owner", "active")
    ]
    assert sql("SELECT id FROM agents WHERE tenant_id = ? ORDER BY id", brb_setup.TENANT_ID) == [
        ("agt_brb_info",),
        ("agt_brb_loanapp",),
    ]
    # Sign-in lowercases what is typed; the stored address is lower case, so any spelling of it works.
    assert _sign_in(api, "TESTER@brb.uz", PASSWORD).get("redirect") == "/app"
    assert _sign_in(api, "tester@brb.uz", "wrong").get("errorKey") == "auth.err.credentials"


def test_again_keeps_edits_and_follows_a_new_password(api: TestClient, sql, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("BRB_TESTER_EMAIL", "tester@brb.uz")
    monkeypatch.setenv("BRB_TESTER_PASSWORD", PASSWORD)
    brb_setup.tester_from_env()
    sql("UPDATE agents SET instructions = 'edited in Agent studio' WHERE id = 'agt_brb_info'")
    assert brb_setup.tester_from_env() == {
        "tenant": "exists",
        "login": "exists tester@brb.uz",
        "agents": "exist (left as they are)",
    }
    assert sql("SELECT instructions FROM agents WHERE id = 'agt_brb_info'") == [("edited in Agent studio",)]

    monkeypatch.setenv("BRB_TESTER_PASSWORD", "New-pass-2027")
    assert brb_setup.tester_from_env()["login"] == "password set from .env for tester@brb.uz"
    assert _sign_in(api, "tester@brb.uz", PASSWORD).get("errorKey") == "auth.err.credentials"
    assert _sign_in(api, "tester@brb.uz", "New-pass-2027").get("redirect") == "/app"


def test_an_address_of_another_company_is_left_alone(migrated, sql, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001, ARG001
    monkeypatch.setenv("BRB_TESTER_EMAIL", "aziz@example.uz")
    monkeypatch.setenv("BRB_TESTER_PASSWORD", PASSWORD)
    assert brb_setup.tester_from_env()["login"] == "skipped: aziz@example.uz belongs to another company"
    assert sql("SELECT tenant_id, password_hash FROM users WHERE email = 'aziz@example.uz'") == [
        ("ten_test000000000001", "x")
    ]
