"""The serverless mode: conversations in DynamoDB (simulated by moto) and the Lambda entry point."""

import base64
import json
from datetime import datetime
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

import emporio.web.app as web_app
from emporio.config import load_settings
from emporio.data import load_store_data
from emporio.dynamo import SESSION_SECONDS, DynamoVisitor, over_limit
from emporio.policies import load_policy_sections
from emporio.web.app import WebApp
from emporio.web.aws_lambda import handle_event
from tests.fakes import FakeChatClient, assistant_calls, assistant_text, tool_call

ROOT = Path(__file__).resolve().parents[1]
DATA = load_store_data(ROOT / "data")
POLICIES = load_policy_sections(ROOT / "data" / "políticas_da_loja.pdf")
PUBLIC = "https://melo.example.cloudfront.net"
NOW = datetime(2026, 3, 25, 10, 0)


@pytest.fixture
def table(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "testing")  # never the real account
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    with mock_aws():
        yield boto3.resource("dynamodb", region_name="us-east-2").create_table(
            TableName="melo",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )


def make_app(table, script=()):
    """One running copy of the function; two of them share nothing but the table."""
    env = {"LLM_MODEL": "test/model", "EMPORIO_TODAY": "2026-03-25"}
    client = FakeChatClient(list(script))
    return WebApp(
        load_settings(env),
        client,
        port=0,
        data=DATA,
        policies=POLICIES,
        public_origin=PUBLIC,
        table=table,
    )


def call(app, method, path, payload=None, cookies=(), origin=PUBLIC, encode=False):
    text = json.dumps(payload) if payload is not None else ""
    event = {
        "rawPath": path,
        "headers": {"host": "api.example", "origin": origin, "content-type": "application/json"},
        "cookies": list(cookies),
        "requestContext": {"http": {"method": method}},
        "body": base64.b64encode(text.encode()).decode() if encode else text,
        "isBase64Encoded": encode,
    }
    result = handle_event(app, event)
    return result["statusCode"], json.loads(result["body"]), result["cookies"]


def cookie_of(cookies):
    (value,) = cookies
    assert "HttpOnly" in value and "Secure" in value and "SameSite=Strict" in value
    return [value.split(";")[0]]


def test_a_conversation_continues_in_another_copy_of_the_function(table):
    status, _, cookies = call(
        make_app(table, [assistant_text("Oi, Ana!")]), "POST", "/api/chat", {"text": "Sou a Ana"}
    )
    ana = cookie_of(cookies)
    assert status == 200
    other = make_app(table, [assistant_text("Claro, Ana.")])
    assert call(other, "POST", "/api/chat", {"text": "Lembra?"}, ana)[0] == 200
    sent = [m["content"] for m in other.client.calls[0][0]]
    assert "Sou a Ana" in sent and "Oi, Ana!" in sent
    _, state, again = call(make_app(table), "GET", "/api/state", cookies=ana)
    assert [t["reply"] for t in state["turns"]] == ["Oi, Ana!", "Claro, Ana."]
    assert all(t["metrics"] for t in state["turns"]) and again == []


def test_visitors_never_see_each_other(table):
    app = make_app(table, [assistant_text("Oi!")])
    call(app, "POST", "/api/chat", {"text": "Sou a Ana"})
    _, state, _ = call(app, "GET", "/api/state")
    assert state["turns"] == [] and state["verified"] is None


def test_the_identity_check_is_remembered_and_a_reset_forgets_it(table):
    order = DATA.orders.iloc[0]
    customer = DATA.customers[DATA.customers.customer_id == order.customer_id].iloc[0]
    arguments = {"order_id": int(order.order_id), "contact": customer["email"]}
    script = [assistant_calls(tool_call("c1", "verify_customer", arguments)), assistant_text("Ok")]
    _, reply, cookies = call(make_app(table, script), "POST", "/api/chat", {"text": "Sou eu"})
    ana = cookie_of(cookies)
    assert reply["verified"]
    assert call(make_app(table), "GET", "/api/state", cookies=ana)[1]["verified"]
    assert call(make_app(table), "POST", "/api/reset", {}, ana)[0] == 200
    state = call(make_app(table), "GET", "/api/state", cookies=ana)[1]
    assert state["verified"] is None and state["turns"] == []


def test_three_failed_checks_stay_locked_in_another_copy(table):
    order = DATA.orders.iloc[0]
    customer = DATA.customers[DATA.customers.customer_id == order.customer_id].iloc[0]
    wrong = {"order_id": int(order.order_id), "contact": "errado@example.com"}
    right = {**wrong, "contact": customer["email"]}
    ana = []
    for arguments in (wrong, wrong, wrong, right):
        script = [
            assistant_calls(tool_call("c", "verify_customer", arguments)),
            assistant_text("."),
        ]
        app = make_app(table, script)
        _, reply, cookies = call(app, "POST", "/api/chat", {"text": "x"}, ana)
        ana = ana or cookie_of(cookies)
        assert reply["verified"] is None


def test_tickets_are_numbered_once_and_seen_only_by_their_visitor(table):
    ticket = tool_call("c1", "open_handoff", {"category": "complaint", "summary": "Atraso"})
    seen = []
    for _ in range(2):
        script = [assistant_calls(ticket), assistant_text("Aberto.")]
        _, reply, cookies = call(make_app(table, script), "POST", "/api/chat", {"text": "Reclamo"})
        assert reply["handoffs_open"] == 1
        found = call(make_app(table), "GET", "/api/handoffs", cookies=cookie_of(cookies))[1]
        seen += [t["protocol"] for t in found["tickets"]]
    assert seen == ["EMP-20260325-0001", "EMP-20260325-0002"]
    assert call(make_app(table), "GET", "/api/handoffs")[1]["tickets"] == []


def test_an_open_ticket_for_the_same_order_is_found_again(table):
    visitor = DynamoVisitor(table, "a" * 32)
    session = visitor.create_session("m", None, NOW)
    values = {"summary": "s", "customer_id": 1, "session_id": session}
    made = visitor.create(
        category="defect",
        order_id=DATA.orders.order_id.iloc[0],
        created_at=NOW,
        due_at=NOW,
        **values,
    )
    again = DynamoVisitor(table, "a" * 32)
    assert again.find_open(made.order_id, "defect") == made
    assert again.find_open(made.order_id, "complaint") is None


def test_feedback_is_replaced_and_removed(table):
    app = make_app(table, [assistant_text("Oi")])
    ana = cookie_of(call(app, "POST", "/api/chat", {"text": "Oi"})[2])
    for rating in ("up", "down", None):
        payload = {"turn_index": 0, "rating": rating}
        assert call(app, "POST", "/api/feedback", payload, ana)[0] == 200
        assert call(app, "GET", "/api/state", cookies=ana)[1]["turns"][0]["feedback"] == rating


def test_two_turns_that_finish_together_are_both_kept(table, monkeypatch):
    visitor = DynamoVisitor(table, "a" * 32)
    session = visitor.create_session("m", None, NOW)
    monkeypatch.setattr(visitor, "_items", lambda prefix: [])  # both read before either wrote
    visitor.append_messages(session, [{"role": "user", "content": "1"}], NOW)
    visitor.append_messages(session, [{"role": "user", "content": "2"}], NOW)
    stored = DynamoVisitor(table, "a" * 32).load_messages(session)
    assert [m["content"] for m in stored] == ["1", "2"]


def test_an_expired_conversation_is_gone_and_every_item_expires(table):
    now = [1_000_000.0]
    visitor = DynamoVisitor(table, "a" * 32, lambda: now[0])
    session = visitor.create_session("m", None, NOW)
    visitor.append_messages(session, [{"role": "user", "content": "1"}], NOW)
    items = table.scan()["Items"]
    assert {int(i["expires_at"]) for i in items} == {1_000_000 + SESSION_SECONDS}
    assert not any("a" * 32 in i["pk"] for i in items)  # the cookie itself is not stored
    now[0] += SESSION_SECONDS
    assert DynamoVisitor(table, "a" * 32, lambda: now[0]).session_id is None


def test_the_limit_is_shared_and_opens_again_in_the_next_period(table):
    assert [over_limit(table, 2, 3, 0.0) for _ in range(3)] == [False, False, True]
    assert [over_limit(table, 2, 3, 60.0) for _ in range(2)] == [False, True]  # the day is full
    assert over_limit(table, 2, 3, 86400.0) is False


def test_the_chat_answers_429_when_the_limit_is_reached(table, monkeypatch):
    monkeypatch.setattr(web_app, "CHATS_PER_DAY", 1)
    assert (
        call(make_app(table, [assistant_text("a")]), "POST", "/api/chat", {"text": "1"})[0] == 200
    )
    assert call(make_app(table), "POST", "/api/chat", {"text": "2"})[0] == 429


def test_the_event_keeps_the_origin_rule_and_decodes_the_body(table):
    app = make_app(table, [assistant_text("Olá, João")])
    assert call(app, "POST", "/api/reset", {}, origin="https://evil.example")[0] == 403
    status, reply, _ = call(app, "POST", "/api/chat", {"text": "Sou o João"}, encode=True)
    assert (status, reply["reply"]) == (200, "Olá, João")


def test_a_table_without_a_public_origin_is_refused():
    with pytest.raises(ValueError, match="public_origin"):
        WebApp(load_settings({}), FakeChatClient([]), port=0, table=object())
