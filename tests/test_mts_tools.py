"""Security and request-shape checks for the privileged MTS integration."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import agent as agent_module
from agent import DefaultAgent, OperatorAgent
from mts_api import MTSAPIError, api_base_url


@pytest.fixture(autouse=True)
def portal_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MTS_API_BASE_URL", "https://portal.example.com")


class FakeAPI:
    def __init__(self, customer_email: str = "alex@example.com") -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.customer_email = customer_email

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append((method, path, kwargs))
        if method == "GET" and path.endswith("/42"):
            return {"id": 42, "email": self.customer_email}
        if path == "/api/agent/customers" and method == "GET":
            return [{"id": 42, "email": self.customer_email}]
        return {"ok": True}


@pytest.mark.asyncio
async def test_unbound_session_cannot_read_customer_data() -> None:
    agent = DefaultAgent()
    api = FakeAPI()
    agent.api = api
    result = await agent.get_me._func(agent)
    assert "error" in result
    with pytest.raises(MTSAPIError, match="No verified customer"):
        await agent.read_mts_page._func(agent, "orders")
    assert api.calls == []


@pytest.mark.asyncio
async def test_dispatch_email_must_match_api_profile() -> None:
    agent = DefaultAgent(42, "wrong@example.com")
    api = FakeAPI()
    agent.api = api
    with pytest.raises(MTSAPIError, match="did not match"):
        await agent.read_mts_page._func(agent, "tickets")
    assert api.calls == [("GET", "/api/agent/customers/42", {})]


@pytest.mark.asyncio
async def test_scoped_ticket_and_monthly_service_calls() -> None:
    agent = DefaultAgent(42, "alex@example.com")
    api = FakeAPI()
    agent.api = api
    with pytest.raises(MTSAPIError, match="Monthly charge confirmation"):
        await agent.order_mts_service._func(agent, "voip-ext")
    assert api.calls == []
    await agent.create_mts_ticket._func(agent, "Internet issue", "Office is offline")
    await agent.order_mts_service._func(
        agent, "voip-ext", confirm_monthly=True, recipient_email="alex@example.com"
    )
    assert api.calls[1] == (
        "POST",
        "/api/agent/customers/42/tickets",
        {"body": {"subject": "Internet issue", "body": "Office is offline"}},
    )
    assert api.calls[2][2]["body"] == {
        "offering": "voip-ext",
        "recipientEmail": "alex@example.com",
        "confirmMonthly": True,
    }


@pytest.mark.asyncio
async def test_equipment_order_uses_the_confirmed_sku() -> None:
    agent = DefaultAgent(42, "alex@example.com")
    api = FakeAPI()
    agent.api = api
    agent._verified_customer = {"id": 42, "email": "alex@example.com"}
    await agent.place_mts_equipment_order._func(agent, "MT-M27", 1)
    assert api.calls[-1][0] == "POST"
    assert api.calls[-1][1] == "/api/agent/customers/42/orders"
    assert api.calls[-1][2]["body"]["items"] == [{"sku": "MT-M27", "quantity": 1}]



@pytest.mark.asyncio
async def test_operator_must_search_before_selecting_customer() -> None:
    agent = OperatorAgent(email="ops@example.com", operator=True)
    api = FakeAPI()
    agent.api = api
    with pytest.raises(MTSAPIError, match="Search"):
        await agent.select_mts_customer._func(agent, 42)
    await agent.find_mts_customers._func(agent, "alex@example.com")
    record = await agent.select_mts_customer._func(agent, 42)
    assert record["email"] == "alex@example.com"
    await agent.read_mts_page._func(agent, "billing")
    assert api.calls[-1][1] == "/api/agent/customers/42/billing"


@pytest.mark.asyncio
async def test_customer_delete_requires_frontend_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = OperatorAgent(email="ops@example.com", operator=True)
    api = FakeAPI()
    agent.api = api
    await agent.find_mts_customers._func(agent, "alex@example.com")
    await agent.select_mts_customer._func(agent, 42)
    monkeypatch.setattr(
        agent_module,
        "get_job_context",
        lambda: SimpleNamespace(room=SimpleNamespace(remote_participants={})),
    )
    with pytest.raises(MTSAPIError, match="requires staff confirmation"):
        await agent.delete_mts_customer._func(agent)
    assert not any(method == "DELETE" for method, _, _ in api.calls)


@pytest.mark.parametrize("value", ["", "http://portal.example.com"])
def test_api_address_is_required_and_https(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MTS_API_BASE_URL", value)
    with pytest.raises(MTSAPIError, match="MTS_API_BASE_URL"):
        api_base_url()


def test_worker_registers_the_name_the_portal_dispatches() -> None:
    assert agent_module.AGENT_NAME == "mts-agent"
    assert agent_module.server._agent_name == "mts-agent"


def test_voice_model_is_gemini_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    options = agent_module.voice_model()._opts
    assert (options.model, options.voice) == ("gemini-live-1", "Nyla")
    assert options.api_version == "v1beta"
    assert options.thinking_config.thinking_level == "HIGH"


@pytest.mark.parametrize(("setting", "expected"), [("", False), ("true", True)])
def test_web_search_is_opt_in(
    setting: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_WEB_SEARCH", setting)
    names = {getattr(tool, "id", "") for tool in DefaultAgent().tools}
    assert ("gemini_google_search" in names) is expected
    assert "create_mts_ticket" in names


def test_customer_call_never_uses_the_operator_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MTS_SUPER_ADMIN_KEY", "mts_operator_key")
    with_key = DefaultAgent(42, "dana@example.com", call_key="mtscall_abc.def")
    without_key = DefaultAgent(42, "dana@example.com")
    assert with_key.api.key == "mtscall_abc.def"
    assert without_key.api.key == ""
    with pytest.raises(MTSAPIError, match="not configured"):
        asyncio.run(without_key.api.request("GET", "/api/agent/customers/42"))


def test_instructions_name_the_caller() -> None:
    text = agent_module.build_csr_instructions(
        42, "dana@example.com", False, "Dana Cruz", "Acme Clinic"
    )
    assert "The caller is name Dana Cruz; email dana@example.com; company Acme Clinic; customer id 42." in text
    assert "{caller}" not in text


def test_screen_tools_are_registered() -> None:
    names = {getattr(tool, "id", "") for tool in DefaultAgent().tools}
    for tool in ("read_screen", "go_to_page", "point_at", "click", "type_text", "search_page", "scroll_page"):
        assert tool in names
    assert "open_mts_website" not in names


def test_control_tools_are_registered() -> None:
    names = {getattr(tool, "id", "") for tool in DefaultAgent().tools}
    for tool in ("take_control", "report_progress", "pause_control", "finish_task", "give_back_control"):
        assert tool in names


def test_caller_identity_matches_the_portal() -> None:
    assert agent_module.caller_identity(42) == "customer-42"
    assert agent_module.caller_identity(None) is None
    assert agent_module.REJOIN_SECONDS >= 60
