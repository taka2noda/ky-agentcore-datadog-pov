"""Agent service - invokes AgentCore Runtime."""
import boto3
import json
import logging
import os

logger = logging.getLogger()

AGENTCORE_RUNTIME_ARN = os.environ.get("AGENTCORE_RUNTIME_ARN", "")
AWS_REGION = os.environ.get("AWS_REGION", "us-west-2")

_client = None


def _get_client():
    global _client
    if _client is None:
        _client = boto3.client("bedrock-agentcore", region_name=AWS_REGION)
    return _client


def _current_trace_headers():
    """Datadog trace propagation headers for the active ddtrace span, so the AgentCore
    Runtime's ddtrace spans (see agent/agent.py) can join this Lambda's trace.

    invoke_agent_runtime is a SigV4-signed AWS API call, not a plain HTTP request we
    control headers on, so there's no traceparent header to inject here -- the headers
    are carried inside the JSON payload instead, and extracted on the AgentCore side."""
    try:
        from ddtrace.trace import tracer
        from ddtrace.propagation.http import HTTPPropagator

        context = tracer.current_trace_context()
        if context is None:
            return None
        headers = {}
        HTTPPropagator.inject(context, headers)
        return headers
    except Exception:
        logger.warning("Could not build ddtrace trace headers", exc_info=True)
        return None


def invoke_agent(message: str, session_id: str, actor_id: str) -> str:
    """Invoke AgentCore Runtime and return response."""
    if not AGENTCORE_RUNTIME_ARN:
        raise ValueError("AGENTCORE_RUNTIME_ARN not configured")

    logger.info(f"Invoking agent for session {session_id}, actor {actor_id}")

    payload = {
        "prompt": message,
        "session_id": session_id,
        "actor_id": actor_id
    }
    trace_headers = _current_trace_headers()
    if trace_headers:
        payload["_datadog_trace_headers"] = trace_headers

    client = _get_client()
    response = client.invoke_agent_runtime(
        agentRuntimeArn=AGENTCORE_RUNTIME_ARN,
        qualifier="DEFAULT",
        payload=json.dumps(payload)
    )

    response_body = response["response"].read().decode("utf-8")
    result = json.loads(response_body)
    return result.get("response", response_body)
