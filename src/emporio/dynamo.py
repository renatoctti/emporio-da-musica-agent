"""DynamoDB storage for the serverless web chat: one visitor's conversation, plus shared counters.

It answers the same calls as `SessionStore` and `HandoffStore` in `db.py`, limited to one visitor.
One table, with these keys (every item but the ticket counter expires through `expires_at`):

    pk                  sk              what
    VISITOR#<hash>      CURRENT         the visitor's current session and identity state
    SESSION#<id>        TURN#00000      the messages and the metrics of one turn
    SESSION#<id>        FEEDBACK#00000  the rating of one answer
    SESSION#<id>        TICKET#00000001 a handoff ticket
    LIMIT#<period>      CHATS           model calls of all visitors in that minute or day
    COUNTER             TICKET          the last ticket number
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any

from emporio.db import HANDOFF_CATEGORIES, Handoff
from emporio.metrics import TurnMetrics
from emporio.session import SessionState

SESSION_SECONDS = 7 * 86400  # a conversation holds personal data, so it is not kept for long


def _int(value: Any) -> int | None:
    """DynamoDB returns Decimal and refuses numpy integers, so numbers cross as plain int."""
    return None if value is None else int(value)


class DynamoVisitor:
    """The stored conversation of one visitor; `session_id` is None until there is one."""

    def __init__(
        self, table: Any, visitor_key: str, clock: Callable[[], float] = time.time
    ) -> None:
        self._table = table
        self._clock = clock
        # Only a hash is stored: reading the table does not give anyone a usable cookie.
        digest = hashlib.sha256(visitor_key.encode()).hexdigest()
        self._visitor = {"pk": f"VISITOR#{digest}", "sk": "CURRENT"}
        item = table.get_item(Key=self._visitor, ConsistentRead=True).get("Item")
        if item and item["expires_at"] <= clock():  # DynamoDB can take days to delete it
            item = None
        self.session_id: str | None = item["session_id"] if item else None
        self._expires_at = _int(item["expires_at"]) if item else None
        self.state = (
            SessionState(_int(item.get("customer_id")), int(item["failed"]))
            if item
            else SessionState()
        )

    def save_state(self, state: SessionState) -> None:
        self._table.put_item(
            Item={
                **self._visitor,
                "session_id": self.session_id,
                "customer_id": _int(state.verified_customer_id),
                "failed": state.failed_verifications,
                "expires_at": self._expires_at,
            }
        )

    def _put(self, sk: str, values: dict[str, Any], **condition: Any) -> None:
        key = {"pk": f"SESSION#{self.session_id}", "sk": sk}
        self._table.put_item(Item={**key, **values, "expires_at": self._expires_at}, **condition)

    def _items(self, prefix: str) -> list[dict[str, Any]]:
        query: dict[str, Any] = {
            "KeyConditionExpression": "pk = :pk AND begins_with(sk, :prefix)",
            "ExpressionAttributeValues": {":pk": f"SESSION#{self.session_id}", ":prefix": prefix},
            "ConsistentRead": True,
        }
        items: list[dict[str, Any]] = []
        while True:  # a page holds at most 1 MB
            page = self._table.query(**query)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return items
            query["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    # --- the calls of SessionStore that the web chat makes

    def create_session(self, model: str, reference_date: date | None, now: datetime) -> str:
        self.session_id = secrets.token_hex(8)
        self._expires_at = int(self._clock()) + SESSION_SECONDS
        self.save_state(SessionState())
        return self.session_id

    def append_messages(
        self,
        session_id: str,
        messages: Sequence[dict[str, Any]],
        now: datetime,
        metrics: TurnMetrics | None = None,
    ) -> None:
        """Store a whole turn as one item: every message (and its metrics) or none."""
        turn = {
            "messages": json.dumps(list(messages), ensure_ascii=False),
            "metrics": json.dumps(asdict(metrics)) if metrics else None,
            "created_at": now.isoformat(timespec="seconds"),
        }
        index = len(self._items("TURN#"))
        while True:  # two tabs can finish together: the second one takes the next number
            try:
                self._put(f"TURN#{index:05d}", turn, ConditionExpression="attribute_not_exists(pk)")
                return
            except self._table.meta.client.exceptions.ConditionalCheckFailedException:
                index += 1

    def load_messages(self, session_id: str) -> list[dict[str, Any]]:
        return [m for item in self._items("TURN#") for m in json.loads(item["messages"])]

    def load_turn_metrics(self, session_id: str) -> dict[int, TurnMetrics]:
        return {
            index: TurnMetrics(**json.loads(item["metrics"]))
            for index, item in enumerate(self._items("TURN#"))
            if item["metrics"]
        }

    def save_feedback(
        self,
        session_id: str,
        turn_index: int,
        rating: str | None,
        comment: str | None,
        now: datetime,
    ) -> None:
        sk = f"FEEDBACK#{turn_index:05d}"
        if rating is None:
            self._table.delete_item(Key={"pk": f"SESSION#{session_id}", "sk": sk})
            return
        self._put(sk, {"turn_index": turn_index, "rating": rating, "comment": comment})

    def load_feedback(self, session_id: str) -> dict[int, tuple[str, str | None]]:
        return {
            int(item["turn_index"]): (item["rating"], item["comment"])
            for item in self._items("FEEDBACK#")
        }

    # --- the calls of HandoffStore

    def create(
        self,
        *,
        category: str,
        summary: str,
        customer_id: int | None,
        order_id: int | None,
        session_id: str | None,
        created_at: datetime,
        due_at: datetime,
    ) -> Handoff:
        if category not in HANDOFF_CATEGORIES:
            raise ValueError(f"category must be one of {', '.join(HANDOFF_CATEGORIES)}")
        number = _add_one(self._table, {"pk": "COUNTER", "sk": "TICKET"})
        ticket = {
            "id": number,
            "protocol": f"EMP-{created_at:%Y%m%d}-{number:04d}",
            "category": category,
            "summary": summary,
            "customer_id": _int(customer_id),
            "order_id": _int(order_id),
            "session_id": session_id,
            "created_at": created_at.isoformat(timespec="seconds"),
            "due_at": due_at.isoformat(timespec="seconds"),
            "status": "open",
        }
        self._put(f"TICKET#{number:08d}", ticket)
        return _handoff(ticket)

    def list_open(self) -> list[Handoff]:
        if self.session_id is None:
            return []
        return [_handoff(i) for i in self._items("TICKET#") if i["status"] == "open"]

    def find_open(self, order_id: int, category: str) -> Handoff | None:
        for ticket in self.list_open():
            if (ticket.order_id, ticket.category) == (order_id, category):
                return ticket
        return None


def _handoff(item: dict[str, Any]) -> Handoff:
    return Handoff(
        id=int(item["id"]),
        protocol=item["protocol"],
        category=item["category"],
        summary=item["summary"],
        customer_id=_int(item["customer_id"]),
        order_id=_int(item["order_id"]),
        session_id=item["session_id"],
        created_at=datetime.fromisoformat(item["created_at"]),
        due_at=datetime.fromisoformat(item["due_at"]),
        status=item["status"],
    )


def _add_one(table: Any, key: dict[str, str]) -> int:
    """Atomic: two functions running at once never get the same number."""
    result = table.update_item(
        Key=key,
        UpdateExpression="ADD n :one",
        ExpressionAttributeValues={":one": 1},
        ReturnValues="UPDATED_NEW",
    )
    return int(result["Attributes"]["n"])


def over_limit(table: Any, per_minute: int, per_day: int, now: float) -> bool:
    """Count one model call, or return True when the minute or the day (UTC) is already full."""
    moment = datetime.fromtimestamp(now, UTC)
    for period, limit in (
        (f"{moment:%Y-%m-%dT%H:%M}", per_minute),
        (f"{moment:%Y-%m-%d}", per_day),
    ):
        try:
            table.update_item(
                Key={"pk": f"LIMIT#{period}", "sk": "CHATS"},
                UpdateExpression="ADD n :one SET expires_at = :expires",
                ConditionExpression="attribute_not_exists(n) OR n < :limit",
                ExpressionAttributeValues={
                    ":one": 1,
                    ":limit": limit,
                    ":expires": int(now) + 2 * 86400,
                },
            )
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            return True
    return False
