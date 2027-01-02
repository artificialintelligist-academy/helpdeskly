"""A fake Anthropic API for the tests, answering Helpdeskly's real client locally."""

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import anthropic
import httpx2
from anthropic.lib.credentials import WorkloadIdentityCredentials
from fake_stripe import FakeStripe

from helpdeskly.agent.client import make_client
from helpdeskly.agent.tools import TOOL_PREFIX, Shop, find_order
from helpdeskly.db import storage
from helpdeskly.shop.payments import StripePayments
from helpdeskly.shop.policy import RETURNS_POLICY_TITLE, returns_policy_document

QUESTION = "Where is my order 1042?"
ANSWER = "A person from the team will check order 1042 and reply by email."
ORDER_ANSWER = "Your order 1042 was shipped. It has 2 bags of coffee and a grinder."
NEW_ADDRESS = "Calle Mayor 5, 28013 Madrid"
HANDOFF_SUMMARY = "Wants the money of order 1044 back; told that a person will reply."
REQUEST_ID = "req_011HelpdesklyTest"
UNOPENED = "Coffee can only be returned in its unopened bag, with the seal intact. "
HYGIENE = (
    "For reasons of hygiene, we cannot take back coffee once its bag has been "
    "opened.\n\n"
)
CITED_ANSWER = "Sorry, opened coffee cannot be returned. A sealed bag can go back."
FIRST_CONTENT = [returns_policy_document(), {"type": "text", "text": QUESTION}]
TICKET = {
    "category": "order",
    "order_numbers": [1042],
    "language": "en",
    "needs_person": True,
    "summary": "Asked where order 1042 is; told a person will reply by email.",
}


def claude_response(
    content, stop_reason="end_turn", stop_details=None, model="claude-sonnet-5-5"
):
    return {
        "id": "msg_01HelpdesklyTest",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": stop_details,
        "usage": {"input_tokens": 120, "output_tokens": 40},
    }


def message_start(message):
    start = {**message, "content": [], "stop_reason": None, "stop_details": None}
    return {"type": "message_start", "message": start}


def stream_events(message):
    """The events the API streams to deliver this message.

    Like the real API, each block starts empty and its content follows in
    deltas: the input of a tool call, the text and its citations, the
    thinking and its signature.
    """
    events = [message_start(message), {"type": "ping"}]
    for index, block in enumerate(message["content"]):
        start, deltas = block_start(block), block_deltas(block)
        events.append(
            {"type": "content_block_start", "index": index, "content_block": start}
        )
        events.extend(
            {"type": "content_block_delta", "index": index, "delta": delta}
            for delta in deltas
        )
        events.append({"type": "content_block_stop", "index": index})
    events.append(
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": message["stop_reason"],
                "stop_sequence": None,
                "stop_details": message["stop_details"],
            },
            "usage": message["usage"],
        }
    )
    events.append({"type": "message_stop"})
    return events


def block_start(block):
    """The block as its content_block_start event carries it, before its content."""
    if block["type"] == "tool_use":
        return {**block, "input": {}}
    if block["type"] == "text":
        return {
            "type": "text",
            "text": "",
            **({"citations": []} if "citations" in block else {}),
        }
    if block["type"] == "thinking":
        return {"type": "thinking", "thinking": "", "signature": ""}
    return block


def block_deltas(block):
    """The deltas that carry the content of the block."""
    if block["type"] == "tool_use":
        return [
            {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        ]
    if block["type"] == "text":
        return [{"type": "text_delta", "text": block["text"]}] + [
            {"type": "citations_delta", "citation": citation}
            for citation in block.get("citations") or []
        ]
    if block["type"] == "thinking":
        return [
            {"type": "thinking_delta", "thinking": block["thinking"]},
            {"type": "signature_delta", "signature": block["signature"]},
        ]
    return []


def ticket_response(
    ticket=TICKET, stop_reason="end_turn", content=None, model="claude-haiku-5-5"
):
    """Claude's answer to the request that files the ticket, which is not streamed."""
    if content is None:
        content = [{"type": "text", "text": json.dumps(ticket)}]
    return httpx2.Response(
        200,
        json=claude_response(content, stop_reason=stop_reason, model=model),
        headers={"request-id": REQUEST_ID},
    )


def conversation_for_ticket(key, *turns):
    """The conversation as the ticket request sends it, between tags with the key."""
    return "\n\n".join(
        f"<customer-{key}>\n{question}\n</customer-{key}>\n\n"
        f"<reply-{key}>\n{reply}\n</reply-{key}>"
        for question, reply in turns
    )


def verdict_response(verdict="pass", explanation="It follows the rule."):
    """The judge's answer about one rule, which is not streamed."""
    answer = {"explanation": explanation, "verdict": verdict}
    content = [{"type": "text", "text": json.dumps(answer)}]
    return ticket_response(content=content, model="claude-opus-5-5")


def api_error(status, error_type, message):
    """An error response as the API sends it, asking to retry after 1 ms."""
    return httpx2.Response(
        status,
        json={
            "type": "error",
            "error": {"type": error_type, "message": message},
            "request_id": REQUEST_ID,
        },
        headers={"request-id": REQUEST_ID, "retry-after-ms": "1"},
    )


def fake_client(responses, requests):
    """Helpdeskly's real client whose HTTP calls are answered locally, in order."""
    pending = list(responses)

    def handler(request):
        requests.append(request)
        response = pending.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    return make_client(
        http_client=anthropic.DefaultHttpxClient(
            transport=httpx2.MockTransport(handler)
        )
    )


def refused_identity_client(requests):
    """A client signing in with a job's identity, which Anthropic refuses.

    The SDK trades the identity for a token before the first request, so
    the refusal arrives before any request reaches the API.
    """

    def token_endpoint(request):
        return httpx2.Response(
            401,
            json={
                "error": "invalid_grant",
                "error_description": "Authentication failed",
            },
            headers={"request-id": REQUEST_ID},
        )

    def api(request):
        requests.append(request)
        raise AssertionError("no request should reach the API")

    credentials = WorkloadIdentityCredentials(
        identity_token_provider=lambda: "eyJhbGciOiJSUzI1NiJ9.e30.c2lnbmF0dXJl",
        federation_rule_id="fdrl_01HelpdesklyCi",
        organization_id="5f0c6a3e-2b1d-4c8e-9a7f-1d2e3f4a5b6c",
        workspace_id="wrkspc_01HelpdesklyCi",
        http_client=httpx2.Client(transport=httpx2.MockTransport(token_endpoint)),
    )
    return anthropic.Anthropic(
        credentials=credentials,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(api)),
    )


def find_order_call(tool_use_id, order_number, email="lucia.martin@example.com"):
    return {
        "type": "tool_use",
        "id": tool_use_id,
        "name": "find_order",
        "input": {"order_number": order_number, "email": email},
    }


def track_shipment_call(tool_use_id, order_number):
    return {**find_order_call(tool_use_id, order_number), "name": "track_shipment"}


def refund_order_call(tool_use_id, order_number, email="marco.rossi@example.com"):
    call = find_order_call(tool_use_id, order_number, email)
    return {**call, "name": "refund_order"}


def change_address_call(
    tool_use_id, order_number=1044, email="marco.rossi@example.com"
):
    return {
        "type": "tool_use",
        "id": tool_use_id,
        "name": "change_delivery_address",
        "input": {
            "order_number": order_number,
            "email": email,
            "address": NEW_ADDRESS,
        },
    }


def hand_off_call(tool_use_id, order_number=None, reply_to="marco.rossi@example.com"):
    tool_input = {"reply_to": reply_to, "summary": HANDOFF_SUMMARY}
    if order_number is not None:
        tool_input["order_number"] = order_number
    return {
        "type": "tool_use",
        "id": tool_use_id,
        "name": "hand_off_to_team",
        "input": tool_input,
    }


def shop_call(call):
    """The tool call as Claude makes it through the Agent SDK, by its full name."""
    return {**call, "name": TOOL_PREFIX + call["name"]}


def tool_result(tool_use_id, text):
    """The result of a tool call, as Claude Code sends it back to Claude."""
    return {
        "tool_use_id": tool_use_id,
        "type": "tool_result",
        "content": [{"type": "text", "text": text}],
    }


def payments(stripe=None):
    """Helpdeskly's payments in a fake Stripe, a new one unless given one."""
    return StripePayments((stripe or FakeStripe()).client())


def fake_shop(conn, stripe=None):
    """The shop the tools work with, with its payments in a fake Stripe."""
    return Shop(conn, payments(stripe), "conversation-1")


def order_1042():
    """What find_order returns for order 1042 of the test shop."""
    with storage.open_database() as db:
        return find_order(fake_shop(db), 1042, "lucia.martin@example.com")


def without_cache_control(blocks):
    """The blocks without the cache marks Claude Code adds where it likes."""
    return [
        {key: value for key, value in block.items() if key != "cache_control"}
        for block in blocks
    ]


def logged_requests(caplog):
    """The requests Helpdeskly logged, with their time replaced by 0.0 s."""
    return [re.sub(r"\d+\.\d s$", "0.0 s", message) for message in caplog.messages]


def policy_citation(cited_text):
    """A citation of a passage of the returns policy, as the API sends it."""
    start = returns_policy_document()["source"]["data"].index(cited_text)
    return {
        "type": "char_location",
        "cited_text": cited_text,
        "document_index": 0,
        "document_title": RETURNS_POLICY_TITLE,
        "start_char_index": start,
        "end_char_index": start + len(cited_text),
    }


def cited_reply():
    """A reply that cites two passages of the policy, one of them twice."""
    return claude_response(
        [
            {"type": "text", "text": "Sorry, "},
            {
                "type": "text",
                "text": "opened coffee cannot be returned",
                "citations": [policy_citation(UNOPENED), policy_citation(HYGIENE)],
            },
            {"type": "text", "text": ". "},
            {
                "type": "text",
                "text": "A sealed bag can go back",
                "citations": [policy_citation(UNOPENED)],
            },
            {"type": "text", "text": "."},
        ]
    )


BATCH_ID = "msgbatch_01HelpdesklyTest"
BATCH_RESULTS_URL = f"https://api.anthropic.com/v1/messages/batches/{BATCH_ID}/results"


def batch_response(status="ended", processing=0, succeeded=0):
    """The API's description of the test batch, with its counts of requests."""
    return httpx2.Response(
        200,
        json={
            "id": BATCH_ID,
            "type": "message_batch",
            "processing_status": status,
            "request_counts": {
                "processing": processing,
                "succeeded": succeeded,
                "errored": 0,
                "canceled": 0,
                "expired": 0,
            },
            "created_at": "2026-12-15T16:00:00Z",
            "expires_at": "2026-12-16T16:00:00Z",
            "ended_at": "2026-12-15T16:05:00Z" if status == "ended" else None,
            "archived_at": None,
            "cancel_initiated_at": None,
            "results_url": BATCH_RESULTS_URL if status == "ended" else None,
        },
        headers={"request-id": REQUEST_ID},
    )


def batch_ticket(custom_id, ticket=TICKET, stop_reason="end_turn"):
    """The result of a request of the batch that answered with this ticket."""
    message = claude_response(
        [{"type": "text", "text": json.dumps(ticket)}],
        stop_reason=stop_reason,
        model="claude-haiku-5-5",
    )
    message["usage"] = {
        "input_tokens": 600,
        "output_tokens": 300,
        "service_tier": "batch",
    }
    return {"custom_id": custom_id, "result": {"type": "succeeded", "message": message}}


def batch_results(*results):
    """The results of the batch, as the JSON Lines file the API streams."""
    return httpx2.Response(
        200,
        text="".join(json.dumps(result) + "\n" for result in results),
        headers={"content-type": "application/binary", "request-id": REQUEST_ID},
    )


def all_at_once(calls):
    """Run each call in its own thread, all at the same moment, and give the results."""
    start = threading.Barrier(len(calls))

    def run(call):
        start.wait()
        return call()

    with ThreadPoolExecutor(len(calls)) as threads:
        return list(threads.map(run, calls))