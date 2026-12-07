import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_auth import register_and_login, unique_email


@pytest.mark.asyncio
async def test_session_list_and_revoke(client: AsyncClient, db_session: AsyncSession):
    email = unique_email("sess")
    password = "TestPassword123!"
    token1 = await register_and_login(client, db_session, email, password)

    # Second login creates a second session
    login_res = await client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": password},
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) Chrome/120.0"},
    )
    assert login_res.status_code == 200
    token2 = login_res.json()["access_token"]

    # List sessions using token2
    list_res = await client.get(
        "/api/v1/auth/sessions",
        headers={"Authorization": f"Bearer {token2}"},
    )
    assert list_res.status_code == 200
    sessions = list_res.json()
    assert len(sessions) == 2
    current_sessions = [s for s in sessions if s["is_current"]]
    other_sessions = [s for s in sessions if not s["is_current"]]
    assert len(current_sessions) == 1
    assert len(other_sessions) == 1

    # Revoke session 1 using token2
    other_id = other_sessions[0]["id"]
    del_res = await client.delete(
        f"/api/v1/auth/sessions/{other_id}",
        headers={"Authorization": f"Bearer {token2}"},
    )
    assert del_res.status_code == 200
    assert del_res.json()["success"] is True

    # Token1 should now be rejected
    me_res1 = await client.get(
        "/api/v1/auth/profile",
        headers={"Authorization": f"Bearer {token1}"},
    )
    assert me_res1.status_code == 401

    # Token2 should still work
    me_res2 = await client.get(
        "/api/v1/auth/profile",
        headers={"Authorization": f"Bearer {token2}"},
    )
    assert me_res2.status_code == 200
