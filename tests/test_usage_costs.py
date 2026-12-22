"""The user's own costs on the AI usage panel: a price per million tokens for any model, or electricity for local
ones (a local model showed "$0 (local)" with no way to add a cost)."""

from __future__ import annotations

import pytest

from app.services.code import usage
from tests.conftest import api_headers


def test_token_prices_and_electricity():
    costs = {"models": {"claude|claude-opus-5-5": {"input": 10, "output": 50, "currency": "EUR"}},
             "electricity": {"per_kwh": 0.5, "watts": 200, "currency": "EUR"}}
    own = usage.custom_cost(costs, "claude", "claude-opus-5-5", 1_000_000, 100_000, 0)
    assert own == (15.0, "EUR", "your price")
    power = usage.custom_cost(costs, "gateway", "gemma", 10, 10, 3600)  # one hour at 200 W
    assert power == (0.1, "EUR", "electricity")
    assert usage.custom_cost({"models": {}, "electricity": None}, "gateway", "gemma", 10, 10, 60) is None


def test_saving_changing_and_clearing_a_cost(auth_client):
    key = "docker_qwen|ai/qwen3-coder"
    r = auth_client.put("/api/code/usage/costs", headers=api_headers(auth_client),
                        json={"key": key, "cost": {"input": 0.2, "output": 0.6, "currency": "USD"}})
    assert r.status_code == 200 and r.json()["costs"]["models"][key]["output"] == 0.6
    r = auth_client.put("/api/code/usage/costs", headers=api_headers(auth_client),
                        json={"electricity": {"per_kwh": 0.3, "watts": 220, "currency": "USD"}})
    assert r.json()["costs"]["electricity"]["watts"] == 220
    data = auth_client.get("/api/code/usage", params={"scope": "all"}).json()
    assert data["electricity"]["per_kwh"] == 0.3 and "currency" in data and data["total_cost"]["currency"]
    auth_client.put("/api/code/usage/costs", headers=api_headers(auth_client), json={"key": key})
    saved = auth_client.put("/api/code/usage/costs", headers=api_headers(auth_client), json={"clear_electricity": True})
    assert saved.json()["costs"] == {"models": {}, "electricity": None}


@pytest.mark.parametrize("body", [{"key": "x|y", "cost": {"input": -1, "output": 0}},
                                  {"electricity": {"per_kwh": 0.3, "watts": 99999}}, {"unknown": 1}])
def test_bad_costs_are_refused(auth_client, body):
    assert auth_client.put("/api/code/usage/costs", headers=api_headers(auth_client), json=body).status_code == 422
