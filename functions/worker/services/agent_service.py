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


def _current_traceparent():
    """W3C traceparent for the active ddtrace span, so the AgentCore Runtime's ddtrace
    spans (see agent/agent.py) link into the same trace as this Lambda's APM span.

    AgentCore does NOT auto-populate a W3C traceparent header for invoke_agent_runtime
    calls on its own -- confirmed empirically that omitting this leaves only AWS's own
    x-amzn-trace-id header, which our extractor doesn't recognize. We must pass it
    explicitly via the `traceParent` API param, which AgentCore does forward to the
    harness container as a raw HTTP header (also confirmed empirically)."""
    try:
        from ddtrace.trace import tracer
        from ddtrace.propagation.http import HTTPPropagator

        context = tracer.current_trace_context()
        if context is None:
            return None
        carrier = {}
        HTTPPropagator.inject(context, carrier)
        return carrier.get("traceparent")
    except Exception:
        logger.warning("Could not extract ddtrace traceparent", exc_info=True)
        return None


def invoke_agent(message: str, session_id: str, actor_id: str) -> str:
    """Invoke AgentCore Runtime and return response."""
    if not AGENTCORE_RUNTIME_ARN:
        raise ValueError("AGENTCORE_RUNTIME_ARN not configured")

    logger.info(f"Invoking agent for session {session_id}, actor {actor_id}")

    kwargs = {}
    traceparent = _current_traceparent()
    if traceparent:
        kwargs["traceParent"] = traceparent

    # Lambda always sets _X_AMZN_TRACE_ID for its own X-Ray segment. When present,
    # AgentCore derives the harness's traceparent from that ambient AWS trace context
    # instead of our explicit traceParent kwarg, silently discarding it (confirmed
    # empirically). Unset it for this call so our traceParent actually propagates --
    # AWS then derives its own x-amzn-trace-id from traceParent instead, so X-Ray
    # ends up correlated with the same trace_id rather than losing correlation.
    saved_xray_trace_id = os.environ.pop("_X_AMZN_TRACE_ID", None)
    try:
        client = _get_client()
        response = client.invoke_agent_runtime(
            agentRuntimeArn=AGENTCORE_RUNTIME_ARN,
            qualifier="DEFAULT",
            payload=json.dumps({
                "prompt": message,
                "session_id": session_id,
                "actor_id": actor_id
            }),
            **kwargs
        )
    finally:
        if saved_xray_trace_id is not None:
            os.environ["_X_AMZN_TRACE_ID"] = saved_xray_trace_id

    response_body = response["response"].read().decode("utf-8")
    result = json.loads(response_body)
    return result.get("response", response_body)
