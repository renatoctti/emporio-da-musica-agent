"""AWS Lambda entry point: turns an API Gateway (HTTP API) event into a `WebApp` request.

Environment: `MELO_TABLE`, `MELO_PUBLIC_ORIGIN`, `LLM_API_KEY_SECRET` (the secret's name or ARN) and
any setting of `config.py`. `EMPORIO_DB_PATH` must be under `/tmp`, the only writable folder.
"""

from __future__ import annotations

import base64
import os
from functools import cache
from typing import Any

import boto3

from emporio.config import load_settings
from emporio.llm import OpenAIChatClient
from emporio.web.app import WebApp


@cache  # built once per running copy of the function; later calls reuse it
def _app() -> WebApp:
    secret = boto3.client("secretsmanager").get_secret_value(
        SecretId=os.environ["LLM_API_KEY_SECRET"]
    )
    settings = load_settings({**os.environ, "LLM_API_KEY": secret["SecretString"]})
    return WebApp(
        settings,
        OpenAIChatClient(settings),
        port=0,
        public_origin=os.environ["MELO_PUBLIC_ORIGIN"],
        table=boto3.resource("dynamodb").Table(os.environ["MELO_TABLE"]),
    )


def handle_event(app: WebApp, event: dict[str, Any]) -> dict[str, Any]:
    body = event.get("body") or ""
    raw = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode()
    # API Gateway takes the cookies out of the headers, in both directions.
    headers = {**event.get("headers", {}), "cookie": "; ".join(event.get("cookies", []))}
    method = event["requestContext"]["http"]["method"]
    response = app.handle(method, event["rawPath"], headers, raw)
    return {
        "statusCode": response.status,
        "headers": {
            "Content-Type": response.content_type,
            **{k: v for k, v in response.headers if k != "Set-Cookie"},
        },
        "cookies": [v for k, v in response.headers if k == "Set-Cookie"],
        "body": response.body.decode(),  # every route and static file is text
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return handle_event(_app(), event)
