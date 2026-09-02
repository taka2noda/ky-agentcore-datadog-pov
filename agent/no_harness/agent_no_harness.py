"""AgentCore Runtime agent WITHOUT the bedrock_agentcore Harness (BedrockAgentCoreApp).

Diagnostic-only build. Implements the raw HTTP contract AgentCore Runtime requires
(GET /ping, POST /invocations) directly with Starlette/uvicorn, bypassing
bedrock_agentcore's request-context building entirely. Confirmed empirically that
AgentCore forwards a `traceparent` header at the raw transport level even when
BedrockAgentCoreApp's own header allowlist filters it out of `request_headers`.

Uses ddtrace's LLM Observability SDK (like the reference repo's iteration-1,
https://github.com/taka2noda/sample-ai-agent-architectures-agentcore/blob/main/iteration-1/agent/agent.py)
instead of the raw OpenTelemetry SDK, and manually activates the incoming W3C
traceparent as the current ddtrace trace context before invoking the agent, since
we have direct access to raw headers here (unlike the Harness path).

Also wires up the Datadog MCP Server as an agent tool (SAT bearer auth), same
approach as the reference repo's iteration-1-mcp-datadog,
https://github.com/taka2noda/sample-ai-agent-architectures-agentcore/blob/main/iteration-1-mcp-datadog/agent/agent.py
"""
import json
import logging
import os

from ddtrace.llmobs import LLMObs

LLMObs.enable(
    ml_app=os.environ.get("DD_LLMOBS_ML_APP_NAME", "ky_agentcore_agent_no_harness"),
    api_key=os.environ.get("DD_API_KEY"),
    site=os.environ.get("DD_SITE", "datadoghq.com"),
    agentless_enabled=True,
)

import uvicorn
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import tracer
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from langchain_aws import ChatBedrockConverse
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.prebuilt import create_react_agent

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

AWS_REGION = os.environ.get("AWS_REGION", "us-west-2")
MODEL_ID = "global.anthropic.claude-haiku-4-5-20251001-v1:0"

DD_SITE = os.environ.get("DD_SITE", "datadoghq.com")
DD_MCP_TOKEN = os.environ.get("DD_MCP_TOKEN")
DD_MCP_TOOLSETS = os.environ.get("DD_MCP_TOOLSETS", "core,apm,llmobs")
DD_MCP_URL = f"https://mcp.{DD_SITE}/api/unstable/mcp-server/mcp?toolsets={DD_MCP_TOOLSETS}"

_agent = None


async def _load_datadog_mcp_tools():
    """Connect to the Datadog MCP Server over streamable HTTP, authenticated with a
    Service Account Token (SAT) passed as a bearer token. Returns [] (agent still
    works with no tools) if no token is configured, so the agent doesn't hard-fail
    just because this capability isn't set up yet.
    """
    if not DD_MCP_TOKEN:
        return []
    client = MultiServerMCPClient({
        "datadog": {
            "transport": "streamable_http",
            "url": DD_MCP_URL,
            "headers": {"Authorization": f"Bearer {DD_MCP_TOKEN}"},
        }
    })
    tools = await client.get_tools()

    # A handful of Datadog MCP tools (zero-argument/internal ones, e.g.
    # get_user_config) return a JSON schema with no "properties" key.
    # langchain_core.tools.base.BaseTool.args assumes "properties" always
    # exists and raises KeyError otherwise -- and so does ddtrace's LangGraph
    # integration, which reads the same property to build its LLM
    # Observability tool manifest at create_react_agent() time, crashing
    # every invocation before it even runs. Drop those tools rather than
    # crash agent initialization.
    usable_tools = []
    for tool in tools:
        try:
            tool.args
        except KeyError:
            continue
        usable_tools.append(tool)
    return usable_tools


async def get_agent():
    global _agent
    if _agent is None:
        llm = ChatBedrockConverse(model=MODEL_ID, region_name=AWS_REGION)
        datadog_tools = await _load_datadog_mcp_tools()
        _agent = create_react_agent(llm, datadog_tools)
    return _agent


async def ping(request):
    return JSONResponse({"status": "Healthy", "time_of_last_update": 0})


async def invocations(request):
    raw_headers = dict(request.headers)
    logger.info(f"RAW INCOMING HTTP HEADERS: {json.dumps(raw_headers)}")

    context = HTTPPropagator.extract(raw_headers)
    logger.info(f"Extracted ddtrace context: trace_id={context.trace_id}, span_id={context.span_id}")
    if context.trace_id:
        tracer.context_provider.activate(context)

    payload = await request.json()
    message = payload.get("prompt", "Hello")

    with tracer.trace("agent.invoke"):
        agent = await get_agent()
        result = await agent.ainvoke({"messages": [("human", message)]})

    text = ""
    for msg in reversed(result.get("messages", [])):
        if hasattr(msg, "content") and msg.type == "ai":
            content = msg.content
            text = content if isinstance(content, str) else "".join(
                b.get("text", b) if isinstance(b, dict) else b for b in content
            )
            break

    return JSONResponse({"response": text})


app = Starlette(routes=[
    Route("/ping", ping, methods=["GET"]),
    Route("/invocations", invocations, methods=["POST"]),
])

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8080)
