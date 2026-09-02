# Amazon Bedrock AgentCore × Datadog Observability PoV

Amazon Bedrock AgentCore 上で動く非同期チャットエージェントに対して、Datadog による
E2Eオブザーバビリティ（RUM / APM / LLM Observability / MCP連携）を組み込んだサンプル実装です。

- フロントエンド〜API Gateway〜Lambda〜SQS〜AgentCore Runtime までの非同期構成
- Datadog RUM Browser SDK、Datadog Lambda Extension、ddtrace LLM Observability、Datadog MCP Serverの4点を実装
- 実際にAWS上へデプロイし、Datadog MCP経由でDatadog側にデータが到達していることを確認済み

> 本リポジトリは [taka2noda/sample-ai-agent-architectures-agentcore](https://github.com/taka2noda/sample-ai-agent-architectures-agentcore)
> （aws-samples の Bedrock AgentCore アーキテクチャ集）の iteration-0 / iteration-3 をベースに、
> 非同期処理パターン（SQS + Worker Lambda）と CloudFront+S3配信、Datadog連携を追加したものです。

## アーキテクチャ

```mermaid
flowchart LR
    User(["User Browser"])
    Cognito["Amazon Cognito<br/>Hosted UI"]

    subgraph Frontend["静的フロントエンド"]
        CF["CloudFront + S3<br/>① RUM Browser SDK"]
    end

    subgraph Backend["非同期バックエンド"]
        APIGW["API Gateway<br/>Cognito JWT Authorizer"]
        APILambda["API Lambda<br/>② Datadog Extension"]
        SQS[("SQS Queue<br/>+ DLQ")]
        Worker["Worker Lambda<br/>② Datadog Extension"]
        DDB[("DynamoDB<br/>Job Status / Conversations")]
    end

    subgraph AgentCoreRuntime["Amazon Bedrock AgentCore Runtime"]
        Harness["Harness (BedrockAgentCoreApp)<br/>③ ddtrace/LLM Observability"]
        LangGraphAgent["LangGraph Agent<br/>(create_react_agent)"]
        MCP["🐶 Datadog MCP Server<br/>⑤ APM/LLM Obs/Logsをツールとして照会"]
        Harness --> LangGraphAgent
        LangGraphAgent -. "ツール呼び出し" .-> MCP
    end

    User -- "HTTPS" --> CF
    User -. "login (PKCE)" .-> Cognito
    CF -- "/api/* (same-origin proxy)" --> APIGW
    APIGW -. "JWT検証" .-> Cognito
    APIGW --> APILambda
    APILambda --> SQS
    APILambda --> DDB
    SQS --> Worker
    Worker -- "invoke_agent_runtime<br/>(payloadにtrace headers埋め込みでAPMトレース連結)" --> Harness
    Worker --> DDB
```

| コンポーネント | 役割 |
|---|---|
| Amazon Cognito | ユーザー認証（Hosted UI, Authorization Code + PKCE） |
| CloudFront + S3 | 静的フロントエンド配信（`/api/*` はAPI Gatewayへプロキシし同一オリジン化） |
| API Gateway (Cognito JWT Authorizer) | フロントエンドからのリクエストを受け付け |
| API Lambda | ジョブ登録（`POST /api/agent`）とステータス取得（`GET /api/agent/{job_id}`） |
| SQS（+ DLQ） | 非同期ジョブキュー |
| Worker Lambda | キューを消費し、AgentCore Runtime を呼び出す（timeout 14分） |
| Amazon Bedrock AgentCore Runtime | LangGraph エージェント（`create_react_agent`）を実行。Datadog MCP Serverをツールとして利用可能 |
| DynamoDB | ジョブステータス（TTL 24h）と会話メタデータ |

`AgentCoreRuntimeArn`パラメータ（`infra/samconfig.toml` / `sam deploy --parameter-overrides`）で、
Worker Lambdaが呼び出すAgentCore Runtimeを以下の2種類から選択できます。

| Runtime | エントリーポイント | Harness | Memory | Datadog MCP |
|---|---|---|---|---|
| `ky_agentcore_agent`（本番） | `agent/agent.py` | あり（`BedrockAgentCoreApp`） | あり（`AgentCoreMemorySaver`、会話履歴を`ConversationMetadataTable`に記録） | なし |
| `ky_agentcore_agent_no_harness`（診断用） | `agent/no_harness/agent_no_harness.py` | なし（生Starlette実装） | なし | あり |

いずれも`/invocations`が`{"prompt": ...}`を受けて`{"response": ...}`を返す共通の契約を持つため、
Worker Lambda・API Gateway・フロントエンドは変更なしにどちらのRuntimeにも接続できます。

## Datadog連携ポイント

| # | 対象 | 内容 |
|---|---|---|
| ① | 静的フロントエンド | [Datadog RUM Browser SDK](https://docs.datadoghq.com/real_user_monitoring/browser/)（CDN経由）。`allowedTracingUrls` によりAPM/LLM Observabilityとトレースを接続 |
| ② | API Lambda / Worker Lambda | [Datadog Lambda Extension](https://docs.datadoghq.com/serverless/aws_lambda/) + Pythonランタイム Layer。ハンドラを `datadog_lambda.handler.handler` にリダイレクトし、APMトレース・ログ・Data Streams Monitoringを有効化 |
| ③ | AgentCore Runtime のハーネス（LangGraph） | [`ddtrace` の LLM Observability SDK](https://docs.datadoghq.com/llm_observability/)（`LLMObs.enable(...)`）でLangGraph/Bedrock呼び出しを自動計装し、Datadogへ直接送信 |
| ④ | Worker Lambda ⇔ AgentCore Runtime | SigV4署名APIでは付与できないトレースヘッダーをJSONペイロードに埋め込み、Lambda側とAgentCore側のトレースを連結 |
| ⑤ | AgentCore Runtime（no_harness） | [Datadog MCP Server](https://docs.datadoghq.com/bits_ai/mcp_server/setup/)をエージェントのツールとして接続し、APM/LLM Observability/ログを照会 |

## Datadog設定リファレンス（設定箇所と設定内容）

実際にリポジトリ内へ組み込んだDatadog関連設定を、ファイル単位で一覧化したものです。

### ① 静的フロントエンド — RUM Browser SDK

**設定箇所**: `frontend/index.html`（`<head>` 内、CDNスクリプト + `DD_RUM.init()`）

```javascript
window.DD_RUM.init({
  applicationId: '<YOUR_RUM_APPLICATION_ID>',
  clientToken: '<YOUR_RUM_CLIENT_TOKEN>',
  site: 'datadoghq.com',
  service: 'agent-frontend',
  env: 'dev',
  version: '1.0.0',
  sessionSampleRate: 100,
  sessionReplaySampleRate: 20,
  trackUserInteractions: true,
  trackResources: true,
  trackLongTasks: true,
  defaultPrivacyLevel: 'mask-user-input',
  allowedTracingUrls: [
    { match: window.location.origin, propagatorTypes: ["datadog", "tracecontext"] }
  ]
})
```

| 設定項目 | 値 | 目的 |
|---|---|---|
| `applicationId` / `clientToken` | Datadog RUM Application作成時に払い出される値 | RUM送信先の識別 |
| `site` | `datadoghq.com` | Datadogサイト（DD_SITEと合わせる） |
| `service` / `env` / `version` | `agent-frontend` / `dev` / `1.0.0` | Unified Service Tagging（APM/Lambda側と同じenv/versionで揃える） |
| `sessionReplaySampleRate` | `20` | セッションリプレイを20%サンプリングで有効化 |
| `allowedTracingUrls` | 現在のオリジン（CloudFrontドメイン）に `datadog,tracecontext` 形式を許可 | RUM↔APMのトレース接続。Lambda側の`DD_TRACE_PROPAGATION_STYLE=datadog,tracecontext`と対応させる |

RUM Applicationの作成（Datadog Public API）:

```bash
curl -X POST "https://api.datadoghq.com/api/v2/rum/applications" \
  -H "DD-API-KEY: ${DD_API_KEY}" \
  -H "DD-APPLICATION-KEY: ${DD_APP_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"data": {"type": "rum_application_create", "attributes": {"name": "<PROJECT_NAME>", "type": "browser"}}}'
```

### ② API Lambda / Worker Lambda — Datadog Lambda Extension

**設定箇所**: `infra/template.yaml`（`ApiFunction` / `WorkerFunction` リソース）

```yaml
Handler: datadog_lambda.handler.handler   # 元のハンドラをリダイレクト
Layers:
  - arn:aws:lambda:${AWS::Region}:464622532012:layer:Datadog-Python311:127   # ランタイムLayer
  - arn:aws:lambda:${AWS::Region}:464622532012:layer:Datadog-Extension:99    # Extension
Environment:
  Variables:
    DD_LAMBDA_HANDLER: app.lambda_handler          # リダイレクト元の実ハンドラ
    DD_API_KEY_SECRET_ARN: !Ref DatadogApiKeySecretArn
    DD_SITE: datadoghq.com
    DD_TRACE_ENABLED: 'true'
    DD_SERVERLESS_LOGS_ENABLED: 'true'
    DD_ENV: dev
    DD_SERVICE: agent-api      # WorkerFunctionは agent-worker
    DD_VERSION: '1.0.0'
    DD_DATA_STREAMS_ENABLED: 'true'                 # SQS経由のproducer/consumer連結
    DD_TRACE_PROPAGATION_STYLE: 'datadog,tracecontext'
```

IAMには `secretsmanager:GetSecretValue`（`DatadogApiKeySecretArn`向け）を追加済み。

**APIキーの格納箇所**: Secrets Manager シークレット（`<STACK_NAME>/datadog-api-key`）に `DD_API_KEY` の値をそのまま保存し、上記 `DD_API_KEY_SECRET_ARN` で参照。

### ③ AgentCore Runtime（本番）— ddtrace / LLM Observability

**設定箇所**: `agent/agent.py`（モジュール読み込み時に実行する `LLMObs.enable(...)`）

```python
from ddtrace.llmobs import LLMObs

LLMObs.enable(
    ml_app=os.environ.get("DD_LLMOBS_ML_APP_NAME", "ky_agentcore_agent"),
    api_key=os.environ.get("DD_API_KEY"),
    site=os.environ.get("DD_SITE", "datadoghq.com"),
    agentless_enabled=True,
)
```

`ddtrace` はLangGraph/LangChain/Bedrock呼び出しをこの1回の `enable()` 呼び出しだけで自動計装します。
`agent.py` には、Worker LambdaとのAPMトレース連結専用に `tracer.start_span("agent.invoke", ...)` という
手動スパンを1箇所だけ追加しています（詳細は「④ トレース連結」参照）。

環境変数は `agentcore deploy --env KEY=VALUE ...` で指定します。`.bedrock_agentcore.yaml` には保存されないため、
デプロイのたびに毎回フルセットで指定する必要があります。

```bash
agentcore deploy \
  --env "DD_API_KEY=${DD_API_KEY}" \
  --env "DD_SITE=datadoghq.com" \
  --env "DD_LLMOBS_ML_APP_NAME=ky_agentcore_agent" \
  --env "DD_TRACE_PROPAGATION_STYLE=datadog,tracecontext" \
  --env "DD_ENV=dev" \
  --env "DD_VERSION=1.0.0"
```

| 環境変数 | 値 | 目的 |
|---|---|---|
| `DD_API_KEY` | Datadog APIキー | 認証（Agentless送信のため直接指定） |
| `DD_SITE` | `datadoghq.com` | Datadogサイト |
| `DD_LLMOBS_ML_APP_NAME` | `ky_agentcore_agent` | LLM Observability上のML App名（サービス識別） |
| `DD_TRACE_PROPAGATION_STYLE` | `datadog,tracecontext` | RUM/Lambda側と揃えるトレースコンテキスト形式 |
| `DD_ENV` / `DD_VERSION` | `dev` / `1.0.0` | Unified Service Tagging |

`DISABLE_ADOT_OBSERVABILITY` は設定していません。AWS標準のADOT計装（X-Ray/CloudWatch向け）と
`ddtrace`（Datadog向け）は独立した計装であり、競合しません。

### ④ Worker Lambda → AgentCore Runtime — トレース連結（JSONペイロード経由）

**設定箇所**: `functions/worker/services/agent_service.py`（`_current_trace_headers()`）、
`agent/agent.py`（`_extract_incoming_trace_context()`）

`invoke_agent_runtime` はSigV4署名されたAWS API呼び出しであり、任意のHTTPヘッダーを付与できないため、
ddtraceのトレースヘッダーをJSONペイロード自体に埋め込んで受け渡します
（[taka2noda/sample-ai-agent-architectures-agentcore](https://github.com/taka2noda/sample-ai-agent-architectures-agentcore) の iteration-2 と同じ方式）。

**送信側（Worker Lambda）**:

```python
def _current_trace_headers():
    from ddtrace.trace import tracer
    from ddtrace.propagation.http import HTTPPropagator

    context = tracer.current_trace_context()
    if context is None:
        return None
    headers = {}
    HTTPPropagator.inject(context, headers)
    return headers


def invoke_agent(message: str, session_id: str, actor_id: str) -> str:
    payload = {"prompt": message, "session_id": session_id, "actor_id": actor_id}
    trace_headers = _current_trace_headers()
    if trace_headers:
        payload["_datadog_trace_headers"] = trace_headers

    response = client.invoke_agent_runtime(
        agentRuntimeArn=AGENTCORE_RUNTIME_ARN,
        qualifier="DEFAULT",
        payload=json.dumps(payload)
    )
    ...
```

**受信側（AgentCore Runtime）**: `payload` から `_datadog_trace_headers` を取り出して抽出する。LangGraphの
Pregelランタイムはノード実行に`concurrent.futures.ThreadPoolExecutor`を使い、ddtraceのfutures連携はアクティブな
**スパン**しかスレッド間で伝播しないため、`Context`をactivateするだけでなく`tracer.start_span(child_of=...)`で
実スパンを作ってから`agent.invoke()`を呼ぶ。

```python
def _extract_incoming_trace_context(payload):
    headers = payload.get("_datadog_trace_headers") if payload else None
    if not headers:
        return None
    return HTTPPropagator.extract(headers)


@app.entrypoint
def invoke(payload, context=None):
    ...
    trace_context = _extract_incoming_trace_context(payload)
    span_ctx = (
        tracer.start_span("agent.invoke", child_of=trace_context, activate=True)
        if trace_context and trace_context.trace_id
        else contextlib.nullcontext()
    )
    with span_ctx:
        result = agent.invoke({"messages": [("human", message)]}, config=config)
    ...
```

このコードはトレース連結専用でエージェントのコアロジックとは独立しています。不要な場合はこれらの関数呼び出しを
削除するだけで、Lambda側とAgentCore側が独立してDatadogに届く元の状態に戻せます。トレードオフとして、AWSネイティブの
`traceParent`パラメータを使わないため、AWS X-Ray側のtrace_idはDatadogのtrace_idと相関しません
（本PoVはDatadog観測が主目的のため実害はありません）。

### ⑤ AgentCore Runtime（no_harness）— Datadog MCP Server連携

**設定箇所**: `agent/no_harness/agent_no_harness.py`、`agent/no_harness/requirements.txt`（`langchain-mcp-adapters` 追加）

`bedrock_agentcore`のHarnessを使わない生Starlette実装（`agent/no_harness/agent_no_harness.py`）に、
エージェント自身が[Datadog MCP Server](https://docs.datadoghq.com/bits_ai/mcp_server/setup/)経由で
DatadogのAPM/LLM Observability/ログを**照会するツール**として利用できる構成を追加しています。

**環境変数の読み込みとMCP接続URL組み立て**:

```python
DD_SITE = os.environ.get("DD_SITE", "datadoghq.com")
DD_MCP_TOKEN = os.environ.get("DD_MCP_TOKEN")
DD_MCP_TOOLSETS = os.environ.get("DD_MCP_TOOLSETS", "core,apm,llmobs")
DD_MCP_URL = f"https://mcp.{DD_SITE}/api/unstable/mcp-server/mcp?toolsets={DD_MCP_TOOLSETS}"
```

**MCP接続・ツール取得**（`_load_datadog_mcp_tools()`）— `DD_MCP_TOKEN`未設定時は空リストを返し、ローカルツールなしで
動作するフォールバックを持つ。JSON Schemaに`properties`キーを持たない一部のDatadog MCPツール
（`get_user_config`など内部用の引数なしツール）は、`langchain_core`側の`BaseTool.args`実装が`KeyError`を
送出するため事前に除外している:

```python
async def _load_datadog_mcp_tools():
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

    usable_tools = []
    for tool in tools:
        try:
            tool.args
        except KeyError:
            continue
        usable_tools.append(tool)
    return usable_tools
```

**エージェント初期化とエントリーポイント**（`get_agent()` / `invocations()`）— `langchain-mcp-adapters`の
MCPツールは非同期の`_arun`のみ実装しているため、エントリーポイントは`await agent.ainvoke(...)`を使用する:

```python
async def get_agent():
    global _agent
    if _agent is None:
        llm = ChatBedrockConverse(model=MODEL_ID, region_name=AWS_REGION)
        datadog_tools = await _load_datadog_mcp_tools()
        _agent = create_react_agent(llm, datadog_tools)
    return _agent


async def invocations(request):
    ...
    with tracer.trace("agent.invoke"):
        agent = await get_agent()
        result = await agent.ainvoke({"messages": [("human", message)]})
    ...
```

**デプロイ時の環境変数**（`agentcore deploy --env`、他の`DD_*`環境変数と合わせてフルセットで指定）:

```bash
agentcore deploy --agent ky_agentcore_agent_no_harness \
  --env "DD_API_KEY=${DD_API_KEY}" \
  --env "DD_SITE=datadoghq.com" \
  --env "DD_LLMOBS_ML_APP_NAME=ky_agentcore_agent_no_harness" \
  --env "DD_TRACE_PROPAGATION_STYLE=datadog,tracecontext" \
  --env "DD_TRACE_SAMPLE_RATE=1" \
  --env "DD_TRACE_LANGCHAIN_ENABLED=false" \
  --env "DD_MCP_TOKEN=${DD_MCP_TOKEN}" \
  --env "DD_MCP_TOOLSETS=core,apm,llmobs"
```

| 環境変数 | 値 | 目的 |
|---|---|---|
| `DD_MCP_TOKEN` | Datadog Service Account Token（SAT） | MCP ServerへのBearer認証 |
| `DD_MCP_TOOLSETS` | `core,apm,llmobs` | 有効化するtoolset。`core`がログ/メトリクス/トレース（serverless相当を含む）、`apm`がAPMトレース詳細分析、`llmobs`がLLM/Agent Observability。専用の「serverless」toolsetは存在しないため`core`で代替 |
| `DD_TRACE_LANGCHAIN_ENABLED` | `false` | [dd-trace-py#18561](https://github.com/DataDog/dd-trace-py/issues/18561)の回避策として必須 |
| `DD_TRACE_SAMPLE_RATE` | `1` | APMトレースを100%サンプリング（診断用エージェントのため） |

**SATの発行**: Datadog Organization Settings → Service Accounts → Access Tokens → New Token（スコープは
使用するtoolsetに必要な最小権限に絞る）。詳細は[Service Access Tokensのドキュメント](https://docs.datadoghq.com/account_management/service-access-tokens/)を参照。

**SATの保管方法**（macOSキーチェーン、既存の`DD_API_KEY`等と同じ方式）:

```bash
security add-generic-password -a "$USER" -s "DD_MCP_TOKEN" -w "<SAT値>"
# ~/.zshrc に追記
export DD_MCP_TOKEN=$(security find-generic-password -a "$USER" -s "DD_MCP_TOKEN" -w 2>/dev/null)
```

**動作確認方法**: Cognitoテストユーザーで認証しAPI経由（またはCLIで`agentcore invoke`）でDatadogツールの
利用を促すプロンプトを送ると、実データに基づく回答が返る。Datadog側では`service:ky_agentcore_agent_no_harness.default`の
`agent.invoke`スパン配下に、ddtraceのMCPクライアント自動計装（[MCP auto instrumentation](https://docs.datadoghq.com/llm_observability/instrument/auto_instrumentation/?tab=python)）
による以下のスパンツリーが単一トレースとして記録され、Agent Obs UI上でもLangGraphのエージェントスパンの
子として`client_tool_call`（実際のツール呼び出し）が同一トレース内に表示される。

```
POST /invocations → agent.invoke → langgraph...LangGraph → RunnableSeq.tools → ClientSession → client_tool_call
```

**既知の制約**:

- `no_harness`はMemory非対応・`ConversationMetadataTable`への書き込みも行わないため、本番フロントエンドの
  「会話一覧」サイドバーは空のままになる（チャット単体の送受信は問題なく動作）。
- `toolsets=all`を指定すると362個のツール定義がBedrockへのプロンプトに含まれ
  `ValidationException: prompt is too long`で初回呼び出しから失敗する。必要なtoolsetのみを
  `DD_MCP_TOOLSETS`で明示的に絞り込むこと。

### （参考）計装方式比較エージェント（`agent_otel/`）のDatadog固有設定

`agent_otel/agent.py`（OTel/openinference版、詳細は後述「計装方式の比較」）で、生成したOTelスパンを
Datadogへ送るために必要な設定はこの2つのみです（他のOTel関連コード・環境変数はDatadog固有ではないため対象外）。

| 環境変数 | 値 | 目的 |
|---|---|---|
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | `https://otlp.<DD_SITE>/v1/traces` | Datadog OTLPインテークへの直接送信先 |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS` | `dd-api-key=<DD_API_KEY>,dd-otlp-source=llmobs` | 認証キーと、LLM Observability向けルーティング指定 |

### 環境変数の対応関係（Unified Service Tagging）

`env` / `version` は各計装ポイントで揃え、Datadog上で同一デプロイのデータとして横断的に見られるようにしている。`service`名のみ、AWS側のリソース単位（Lambda関数ごと、AgentCore Runtimeごと）で分けている。

| | env | version | service |
|---|---|---|---|
| フロントエンド (RUM) | dev | 1.0.0 | agent-frontend |
| API Lambda (APM) | dev | 1.0.0 | agent-api |
| Worker Lambda (APM) | dev | 1.0.0 | agent-worker |
| AgentCore Runtime 本番 (LLM Observability) | dev | 1.0.0 | `ky_agentcore_agent`（`DD_LLMOBS_ML_APP_NAME`） |
| AgentCore Runtime no_harness (LLM Observability + MCP) | dev | 1.0.0 | `ky_agentcore_agent_no_harness`（`DD_LLMOBS_ML_APP_NAME`） |

## デプロイ手順

### 前提条件

- AWS CLI（認証設定済み）、[AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
- Python 3.11+
- `pip install bedrock-agentcore-starter-toolkit`（`agentcore` CLI）
- Amazon Bedrock でのモデルアクセス有効化（Claude Haiku）
- Datadog アカウント、APIキー（`DD_API_KEY`）、アプリケーションキー（`DD_APP_KEY`、RUM Application作成に必要）、
  サイト（`DD_SITE`、例: `datadoghq.com`）
- （no_harnessのDatadog MCP連携を使う場合）Datadog Service Account Token（`DD_MCP_TOKEN`）

### 1. Cognito（共有基盤）のデプロイ

```bash
aws cloudformation deploy \
  --template-file infra/cognito.yaml \
  --stack-name agentcore-cognito \
  --capabilities CAPABILITY_NAMED_IAM \
  --region <REGION>
```

テストユーザーの作成:

```bash
USER_POOL_ID=$(aws cloudformation describe-stacks --stack-name agentcore-cognito \
  --query 'Stacks[0].Outputs[?OutputKey==`UserPoolId`].OutputValue' --output text)

aws cognito-idp admin-create-user --user-pool-id "$USER_POOL_ID" \
  --username <YOUR_EMAIL> --temporary-password <TEMP_PASSWORD> --message-action SUPPRESS
aws cognito-idp admin-set-user-password --user-pool-id "$USER_POOL_ID" \
  --username <YOUR_EMAIL> --password <PASSWORD> --permanent
```

### 2. AgentCore Runtime のデプロイ

**本番エージェント（`ky_agentcore_agent`、Harnessあり）**:

```bash
cd agent
EXECUTION_ROLE_ARN=$(aws cloudformation describe-stacks --stack-name agentcore-cognito \
  --query 'Stacks[0].Outputs[?OutputKey==`AgentCoreExecutionRoleArn`].OutputValue' --output text)

agentcore configure \
  --entrypoint agent.py \
  --name ky_agentcore_agent \
  --execution-role "$EXECUTION_ROLE_ARN" \
  --deployment-type direct_code_deploy \
  --runtime PYTHON_3_11 \
  --region <REGION> \
  --non-interactive

agentcore deploy \
  --env "DD_API_KEY=${DD_API_KEY}" \
  --env "DD_SITE=<DD_SITE>" \
  --env "DD_LLMOBS_ML_APP_NAME=ky_agentcore_agent" \
  --env "DD_TRACE_PROPAGATION_STYLE=datadog,tracecontext" \
  --env "DD_ENV=dev" \
  --env "DD_VERSION=1.0.0"
```

**診断用エージェント（`ky_agentcore_agent_no_harness`、Datadog MCP連携）**（任意、同じ`agent/`ディレクトリの
`.bedrock_agentcore.yaml`に追加登録する）:

```bash
cd agent
agentcore configure \
  --entrypoint no_harness/agent_no_harness.py \
  --name ky_agentcore_agent_no_harness \
  --execution-role "$EXECUTION_ROLE_ARN" \
  --deployment-type direct_code_deploy \
  --runtime PYTHON_3_11 \
  --region <REGION> \
  --non-interactive

agentcore deploy --agent ky_agentcore_agent_no_harness \
  --env "DD_API_KEY=${DD_API_KEY}" \
  --env "DD_SITE=<DD_SITE>" \
  --env "DD_LLMOBS_ML_APP_NAME=ky_agentcore_agent_no_harness" \
  --env "DD_TRACE_PROPAGATION_STYLE=datadog,tracecontext" \
  --env "DD_TRACE_SAMPLE_RATE=1" \
  --env "DD_TRACE_LANGCHAIN_ENABLED=false" \
  --env "DD_MCP_TOKEN=${DD_MCP_TOKEN}" \
  --env "DD_MCP_TOOLSETS=core,apm,llmobs"
```

`--env`は`.bedrock_agentcore.yaml`に保存されないため、`agentcore deploy`を実行するたびに毎回フルセットで
指定する必要があります。

デプロイ後に出力される本番エージェントのAgent ARN / Memory IDを、Memory機能用にSSMパラメータへ保存します。

```bash
aws ssm put-parameter --name /agentcore/memory-id --value "<MEMORY_ID>" --type String --overwrite
aws ssm put-parameter --name /dynamo/conversation-table --value "<STACK_NAME>-conversations" --type String --overwrite
```

### 3. Datadog API Key を Secrets Manager に格納

```bash
aws secretsmanager create-secret \
  --name <STACK_NAME>/datadog-api-key \
  --secret-string "$DD_API_KEY"
```

### 4. SAMスタック（API/SQS/Worker/CloudFront）のデプロイ

`AgentCoreRuntimeArn`に、接続したいAgentCore Runtime（本番または`no_harness`のいずれか）のARNを指定します。

```bash
cd infra
sam build

sam deploy \
  --parameter-overrides \
    "AgentCoreRuntimeArn=<AGENT_ARN>" \
    "AgentCoreMemoryId=<MEMORY_ID>" \
    "CognitoUserPoolArn=<COGNITO_USER_POOL_ARN>" \
    "DatadogApiKeySecretArn=<SECRETS_MANAGER_ARN>"
```

デプロイ結果の `CloudFrontDomain` 出力値が、アプリケーションのURLです。接続先のRuntimeを切り替える場合は、
`AgentCoreRuntimeArn`パラメータを変更して`sam deploy`を再実行します。

### 5. フロントエンドの反映

`frontend/index.html` の `CONFIG`（`cognitoDomain` / `clientId`）と RUM初期化の
`applicationId` / `clientToken` を実際の値に置き換えたうえでS3へアップロードします。
RUM Applicationは [Datadog API](https://docs.datadoghq.com/api/latest/rum/#create-a-rum-application) で作成できます。

```bash
aws s3 cp frontend/index.html s3://<FRONTEND_BUCKET>/index.html --content-type text/html
aws cloudfront create-invalidation --distribution-id <DISTRIBUTION_ID> --paths "/*"
```

Cognito の CallbackURL/LogoutURL にCloudFrontドメインを追加するため、`infra/cognito.yaml` を
`FrontendUrl` パラメータ付きで再デプロイしてください。

```bash
aws cloudformation deploy \
  --template-file infra/cognito.yaml \
  --stack-name agentcore-cognito \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides FrontendUrl=https://<CLOUDFRONT_DOMAIN>
```

### 6.（オプション）計装方式比較用エージェント（`agent_otel`）のデプロイ

`agent/agent.py`（ddtrace版）との比較検証用に、OTel/openinference版のエージェントを別のAgentCore Runtimeとして
デプロイできます。本番の実行ロールとは分離した専用ロールを使うため、まずロールを作成します。

```bash
aws iam create-role --role-name <OTEL_TEST_ROLE_NAME> \
  --assume-role-policy-document '{
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"}, "Action": "sts:AssumeRole"}]
  }'

# infra/cognito.yaml の AgentCoreExecutionRole と同内容のインラインポリシーを付与
# （S3リソースパスのみ bedrock-agentcore-*/<AGENT_NAME>/* に変更）
aws iam put-role-policy --role-name <OTEL_TEST_ROLE_NAME> \
  --policy-name AgentCoreRuntimePolicy --policy-document file://otel-test-policy.json
```

`agentcore configure` はプロジェクトディレクトリ外のエントリポイントを許可しないため、`agent_otel/` を
カレントディレクトリにして構成します（`agent/`とは別の `.bedrock_agentcore.yaml` になります）。

```bash
cd agent_otel
agentcore configure \
  --entrypoint agent.py \
  --name ky_agentcore_agent_otel \
  --execution-role "$(aws iam get-role --role-name <OTEL_TEST_ROLE_NAME> --query 'Role.Arn' --output text)" \
  --deployment-type direct_code_deploy \
  --runtime PYTHON_3_11 \
  --region <REGION> \
  --non-interactive

agentcore launch --agent ky_agentcore_agent_otel \
  --env DISABLE_ADOT_OBSERVABILITY=true \
  --env OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf \
  --env OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://otlp.<DD_SITE>/v1/traces \
  --env "OTEL_EXPORTER_OTLP_TRACES_HEADERS=dd-api-key=${DD_API_KEY},dd-otlp-source=llmobs" \
  --env "OTEL_RESOURCE_ATTRIBUTES=service.name=ky_agentcore_agent_otel,deployment.environment.name=dev,service.version=1.0.0" \
  --env OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental
```

`agent_otel/agent.py` は本番と同じSSMパラメータ（`/agentcore/memory-id` / `/dynamo/conversation-table`）を
参照するため、事前に手順2・4を完了させておく必要があります。

## ディレクトリ構成

```
.
├── agent/                    # AgentCore Runtime にデプロイするLangGraphエージェント（本番、ddtrace採用）
│   ├── agent.py
│   ├── requirements.txt
│   └── no_harness/            # Harnessを使わない生Starlette実装 + Datadog MCP Server連携
├── agent_otel/                # 計装方式比較用: OTel/openinference版のエージェント実装
│   ├── agent.py
│   └── requirements.txt
├── functions/
│   ├── api/                  # ジョブ登録・ステータス取得Lambda
│   ├── worker/                # SQS消費 → AgentCore呼び出しLambda
│   └── conversations/         # 会話履歴一覧・取得Lambda
├── frontend/
│   └── index.html            # 静的フロントエンド（RUM組み込み済み）
└── infra/
    ├── cognito.yaml           # 共有Cognito基盤
    ├── template.yaml          # SAMテンプレート（API/SQS/Worker/CloudFront/S3）
    └── samconfig.toml
```

## 計装方式の比較（ddtrace vs OTel）

本番の`agent/agent.py`は`ddtrace`のLLM Observability SDKを採用していますが、比較検証のため
OpenTelemetry SDK + `openinference-instrumentation-langchain`版の実装を`agent_otel/agent.py`として
別途AgentCore Runtimeにデプロイし、両方が実際にDatadogへスパンを送信することを確認しています。

| | `agent/agent.py`（ddtrace） | `agent_otel/agent.py`（OTel/openinference） |
|---|---|---|
| 計装コード | `LLMObs.enable(...)` の1回呼び出しのみ | `TracerProvider` + `BatchSpanProcessor` + `OTLPSpanExporter` + `LangChainInstrumentor().instrument(...)` の組み立てが必要 |
| Datadogへの送信経路 | Agentless（`DD_API_KEY`を直接指定） | Datadog OTLPインテークへの直接送信（`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`） |
| スパンの粒度 | starlette.request → agent.invoke → langgraph.request → langchain.request → bedrock_runtime.command → urllib3.request まで詳細に分解 | LangGraph実行・LLM呼び出し単位（`operationname: Internal`、`resourcename: LangGraph` / `ChatBedrockConverse`） |
| ADOTとの関係 | 独立（`DISABLE_ADOT_OBSERVABILITY`不要） | 独立（`DISABLE_ADOT_OBSERVABILITY=true`でAWS標準のADOT自動計装と分離） |

`agent/no_harness/`は、`bedrock_agentcore`のHarnessを使わない生Starlette実装です。生のHTTPヘッダーへ直接
アクセスできるため、Harnessを介さない計装の挙動確認や、Datadog MCP Server連携の実装先として使用しています。

## クリーンアップ

```bash
aws cloudformation delete-stack --stack-name <SAM_STACK_NAME>
cd agent && agentcore destroy --dry-run   # 削除対象を確認してから実行すること
cd agent && agentcore destroy
cd agent_otel && agentcore destroy --dry-run
cd agent_otel && agentcore destroy         # 比較検証用エージェント。専用の実行ロールも合わせて削除される
aws cloudformation delete-stack --stack-name agentcore-cognito   # 他のPoVと共有していない場合のみ
aws secretsmanager delete-secret --secret-id <STACK_NAME>/datadog-api-key --force-delete-without-recovery
```

> ⚠️ `agentcore destroy` は、実行ロールが同じ `.bedrock_agentcore.yaml` 内の他エージェントに
> 使われていない場合のみ実行ロールも削除します。共有ロールを使うエージェントを追加する場合は、
> 必ず同じディレクトリ（同じ設定ファイル）内で `agentcore configure` してください
> （別ディレクトリで設定すると、共有ロールの誤削除を防げません）。

## セキュリティに関する注意

- `agent/.bedrock_agentcore.yaml` および `agent/.bedrock_agentcore/` にはAWSアカウントID・IAMロールARN・
  Memory ARN などアカウント固有情報が含まれます（`.gitignore` で除外済み）。外部共有時は含めないでください。
- `frontend/index.html` の RUM `clientToken` はクライアント公開が前提のトークンですが、
  `applicationId` と合わせて環境固有の値のため、フォークして利用する場合は各自のDatadog組織で
  作成し直してください。
- Datadog API Key・AWSアカウントID・Cognito User Pool ID・Datadog SATなど環境固有の値は環境変数 /
  Secrets Manager / macOSキーチェーン / デプロイ時パラメータで注入する設計とし、コード・テンプレートには
  ハードコードしていません。

## ライセンス

本リポジトリ自体にはLICENSEファイルを設けていません（検証用サンプルとしての公開）。
ベースとした [aws-samples/sample-ai-agent-architectures-agentcore](https://github.com/aws-samples/sample-ai-agent-architectures-agentcore)
は MIT-0 License です。
