# Amazon Bedrock AgentCore × Datadog Observability PoV

Amazon Bedrock AgentCore 上で動く非同期チャットエージェントに対して、Datadog による
E2Eオブザーバビリティ（RUM / APM / LLM Observability）を組み込んだサンプル実装です。

- フロントエンド〜API Gateway〜Lambda〜SQS〜AgentCore Runtime までの非同期構成
- Datadog RUM Browser SDK、Datadog Lambda Extension、ddtrace LLM Observability の3点を実際に組み込み
- 実際にAWS上へデプロイし、Datadogにデータが到達することをMCP経由で検証済み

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
        Harness --> LangGraphAgent
    end

    User -- "HTTPS" --> CF
    User -. "login (PKCE)" .-> Cognito
    CF -- "/api/* (same-origin proxy)" --> APIGW
    APIGW -. "JWT検証" .-> Cognito
    APIGW --> APILambda
    APILambda --> SQS
    APILambda --> DDB
    SQS --> Worker
    Worker -- "invoke_agent_runtime<br/>(traceParent付与でAPMトレース連結)" --> Harness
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
| Amazon Bedrock AgentCore Runtime | **Harness（`BedrockAgentCoreApp`）経由で** LangGraph エージェント（`create_react_agent` + AgentCore Memory）を実行 |
| DynamoDB | ジョブステータス（TTL 24h）と会話メタデータ |

## Datadog連携ポイント

構成図中の3箇所にDatadogの計装を追加しています。

| # | 対象 | 内容 |
|---|---|---|
| ① | 静的フロントエンド | [Datadog RUM Browser SDK](https://docs.datadoghq.com/real_user_monitoring/browser/)（CDN経由）。`allowedTracingUrls` によりAPM/LLM Observabilityとトレースを接続 |
| ② | API Lambda / Worker Lambda | [Datadog Lambda Extension](https://docs.datadoghq.com/serverless/aws_lambda/) + Pythonランタイム Layer。ハンドラを `datadog_lambda.handler.handler` にリダイレクトし、APMトレース・ログ・Data Streams Monitoringを有効化 |
| ③ | AgentCore Runtime のハーネス（LangGraph） | [`ddtrace` の LLM Observability SDK](https://docs.datadoghq.com/llm_observability/)（`LLMObs.enable(...)`）でLangGraph/Bedrock呼び出しを自動計装し、Datadogへ直接送信 |

### 動作確認結果

実際にAWSへデプロイし、Datadog MCP（Datadogへのクエリツール）を使って以下を確認済みです（2026-08-26時点 / `us-west-2` / `ky-agentcore-pov` スタック）。

| Datadog計装ポイント | 確認内容 | 状態 |
|---|---|---|
| ① RUM | `application: ky-agentcore-pov`。session / view / action / resource イベントの到達 | ✅ 到達確認済み |
| ② APM (Lambda) | `service: agent-api` / `agent-worker`。`env:dev`, `version:1.0.0` | ✅ 到達確認済み |
| ③ LLM Observability | `service: ky_agentcore_agent`。LangGraph / ChatBedrockConverse スパン（入出力・トークン数含む） | ✅ 到達確認済み |

| トレース連結 | 確認内容 | 状態 |
|---|---|---|
| ① RUM ⇔ APM | RUMのresourceイベント（`fetch /api/agent`）のtrace_idが、Worker LambdaのAPMトレースと一致することを確認 | ✅ 連結確認済み |
| ② API Lambda ⇔ Worker Lambda | SQS経由でDatadog Data Streams Monitoring（`DD_DATA_STREAMS_ENABLED`）によりtrace_id連結 | ✅ 連結確認済み |
| ③ Worker Lambda ⇔ AgentCore | `invoke_agent_runtime` の `traceParent` パラメータ経由でtrace_id連結（詳細は「Datadog設定リファレンス」④） | ✅ 連結確認済み |
| — 計装方式比較 | ddtrace版（本番）とOTel/openinference版（`agent_otel/`）の両方でLLM Observabilityスパンの到達を個別に確認 | ✅ 両方式で確認済み |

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

RUM Applicationの作成（Datadog Public API、MCPに専用ツールがないためAPI直叩き）:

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

### ③ AgentCore Runtime ハーネス — ddtrace / LLM Observability

**設定箇所**: `agent/agent.py`（モジュール読み込み時に実行する `LLMObs.enable(...)`）

```python
from ddtrace.llmobs import LLMObs

LLMObs.enable(
    agent_service=os.environ.get("DD_LLMOBS_ML_APP_NAME", "ky_agentcore_agent"),
    api_key=os.environ.get("DD_API_KEY"),
    site=os.environ.get("DD_SITE", "datadoghq.com"),
    agentless_enabled=True,
)
```

`ddtrace` はLangGraph/LangChain/Bedrock呼び出しをこの1回の `enable()` 呼び出しだけで自動計装します
（このスパンツリー自体を作るための手動コードは不要。ただし `agent.py` には後述のトレース連結専用に
`with tracer.trace("agent.invoke"):` という手動スパンを1箇所だけ追加しています）。環境変数は
`agentcore deploy --env KEY=VALUE ...` で指定します（`.bedrock_agentcore.yaml` には保存されないため、
デプロイのたびに毎回フルセットで指定する必要がある点に注意）。

| 環境変数 | 値 | 目的 |
|---|---|---|
| `DD_API_KEY` | Datadog APIキー | 認証（Agentless送信のため直接指定） |
| `DD_SITE` | `datadoghq.com` | Datadogサイト |
| `DD_LLMOBS_ML_APP_NAME` | `ky_agentcore_agent` | LLM Observability上のML App名（サービス識別） |
| `DD_TRACE_PROPAGATION_STYLE` | `datadog,tracecontext` | RUM/Lambda側と揃えるトレースコンテキスト形式 |
| `DD_ENV` / `DD_VERSION` | `dev` / `1.0.0` | Unified Service Tagging |

なお `DISABLE_ADOT_OBSERVABILITY` は設定していません。AWS標準のADOT計装（X-Ray/CloudWatch向け）と
`ddtrace`（Datadog向け）は独立した計装であり、競合しません。

### ④ Worker Lambda → AgentCore Runtime — トレース連結（`_X_AMZN_TRACE_ID`回避）

**設定箇所**: `functions/worker/services/agent_service.py`（`_current_traceparent()` と呼び出し部分）、
`agent/agent.py`（`_activate_incoming_trace_context()` と連結先の `tracer.trace("agent.invoke")`）

`invoke_agent_runtime` の `traceParent` パラメータ自体はAgentCoreのハーネスへ正しく転送されますが、
**AWS Lambda環境が常に設定する `_X_AMZN_TRACE_ID` が存在すると、AgentCore側はそちらを優先して
`traceParent` を無視します**（Harnessの仕様ではなく、この環境変数との干渉が原因）。そこで
`invoke_agent_runtime` 呼び出しの直前だけ `_X_AMZN_TRACE_ID` を除去し、呼び出し後に復元しています。
除去してもAWS側は `traceParent` からX-Rayコンテキストを再生成するため、X-Rayの可視性は失われません。

**送信側（Worker Lambda）**: 現在アクティブなddtraceのトレースコンテキストからW3C `traceparent` 文字列を
組み立て、`invoke_agent_runtime` 呼び出しの直前だけ `_X_AMZN_TRACE_ID` を退避・削除し、`finally` で復元する。

```python
def _current_traceparent():
    from ddtrace.trace import tracer
    from ddtrace.propagation.http import HTTPPropagator

    context = tracer.current_trace_context()
    if context is None:
        return None
    carrier = {}
    HTTPPropagator.inject(context, carrier)
    return carrier.get("traceparent")


def invoke_agent(message: str, session_id: str, actor_id: str) -> str:
    kwargs = {}
    traceparent = _current_traceparent()
    if traceparent:
        kwargs["traceParent"] = traceparent

    saved_xray_trace_id = os.environ.pop("_X_AMZN_TRACE_ID", None)
    try:
        response = client.invoke_agent_runtime(
            agentRuntimeArn=AGENTCORE_RUNTIME_ARN,
            qualifier="DEFAULT",
            payload=json.dumps({"prompt": message, "session_id": session_id, "actor_id": actor_id}),
            **kwargs
        )
    finally:
        if saved_xray_trace_id is not None:
            os.environ["_X_AMZN_TRACE_ID"] = saved_xray_trace_id
    ...
```

**受信側（AgentCore Runtime）**: `BedrockAgentCoreApp` が組み立てる `context.request_headers` は
`traceparent` をフィルタして除外してしまうため、フィルタされていない生のStarlette `Request`
（`context.request`）から直接ヘッダーを読み、ddtraceのアクティブなトレースコンテキストとして設定する。
`activate()` はコンテキストを設定するだけでスパンは作らないため、連結先として `tracer.trace("agent.invoke")`
で実際のスパンを作る。

```python
def _activate_incoming_trace_context(context):
    request = getattr(context, "request", None)
    headers = dict(request.headers) if request is not None else {}
    try:
        trace_context = HTTPPropagator.extract(headers)
        if trace_context.trace_id:
            tracer.context_provider.activate(trace_context)
    except Exception:
        logger.warning("Could not activate incoming trace context", exc_info=True)


@app.entrypoint
def invoke(payload, context=None):
    ...
    _activate_incoming_trace_context(context)
    ...
    with tracer.trace("agent.invoke"):
        result = agent.invoke({"messages": [("human", message)]}, config=config)
    ...
```

このコードは**トレース連結専用でエージェントのコアロジックとは独立**しています。不要なら削除するだけで
元の（Lambda側とAgentCore側が独立してDatadogに届く）状態に戻せます。

### （参考）計装方式比較エージェント（`agent_otel/`）のDatadog固有設定

`agent_otel/agent.py`（OTel/openinference版、詳細は後述「計装方式の比較」）で、生成したOTelスパンを
Datadogへ送るために必要な設定はこの2つのみです（他のOTel関連コード・環境変数はDatadog固有ではないため対象外）。

| 環境変数 | 値 | 目的 |
|---|---|---|
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | `https://otlp.<DD_SITE>/v1/traces` | Datadog OTLPインテークへの直接送信先 |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS` | `dd-api-key=<DD_API_KEY>,dd-otlp-source=llmobs` | 認証キーと、LLM Observability向けルーティング指定 |

### 環境変数の対応関係（Unified Service Tagging）

`env` / `version` は3つの計装ポイントすべてで揃え、Datadog上で同一デプロイのデータとして横断的に見られるようにしている。`service`名のみ、AWS側のリソース単位（Lambda関数ごと、AgentCore Runtimeごと）で分けている。

| | env | version | service |
|---|---|---|---|
| フロントエンド (RUM) | dev | 1.0.0 | agent-frontend |
| API Lambda (APM) | dev | 1.0.0 | agent-api |
| Worker Lambda (APM) | dev | 1.0.0 | agent-worker |
| AgentCore Runtime (LLM Observability) | dev | 1.0.0 | `ky_agentcore_agent`（`DD_LLMOBS_ML_APP_NAME`） |

AgentCore側は `DD_ENV` / `DD_VERSION` 環境変数で、他の計装ポイントとenv/versionを揃えている。

## デプロイ手順

### 前提条件

- AWS CLI（認証設定済み）、[AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
- Python 3.11+
- `pip install bedrock-agentcore-starter-toolkit`（`agentcore` CLI）
- Amazon Bedrock でのモデルアクセス有効化（Claude Haiku）
- Datadog アカウント、APIキー（`DD_API_KEY`）、アプリケーションキー（`DD_APP_KEY`、RUM Application作成に必要）、
  サイト（`DD_SITE`、例: `datadoghq.com`）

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

# Datadog ddtrace設定込みでデプロイ（--env は毎回フルセットで指定する必要がある。
# .bedrock_agentcore.yaml には保存されないため、省略すると計装が無効化される）
agentcore deploy \
  --env DD_API_KEY="${DD_API_KEY}" \
  --env DD_SITE=<DD_SITE> \
  --env DD_LLMOBS_ML_APP_NAME=ky_agentcore_agent \
  --env DD_TRACE_PROPAGATION_STYLE=datadog,tracecontext \
  --env DD_ENV=dev \
  --env DD_VERSION=1.0.0
```

デプロイ後に出力される Agent ARN / Memory ID を、Memory機能用にSSMパラメータへ保存します。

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

デプロイ結果の `CloudFrontDomain` 出力値が、アプリケーションのURLです。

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
│   └── no_harness/            # 診断用: Harnessを使わない生Starlette実装（下記「計装方式の比較」参照）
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

`agent/no_harness/`は、Worker Lambda ⇔ AgentCore Runtime間のトレース連結問題（後述）の原因切り分けのために
作成した、`BedrockAgentCoreApp`のHarnessを使わない生Starlette実装です。この実装により生のHTTPヘッダーを
直接確認でき、AgentCore自体は`traceParent`パラメータを正しく転送していること（Harnessは無関係だったこと）の
特定に使いました。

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
- Datadog API Key・AWSアカウントID・Cognito User Pool IDなど環境固有の値は環境変数 / Secrets Manager /
  デプロイ時パラメータで注入する設計とし、コード・テンプレートにはハードコードしていません。

## ライセンス

本リポジトリ自体にはLICENSEファイルを設けていません（検証用サンプルとしての公開）。
ベースとした [aws-samples/sample-ai-agent-architectures-agentcore](https://github.com/aws-samples/sample-ai-agent-architectures-agentcore)
は MIT-0 License です。
