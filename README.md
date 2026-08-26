# Amazon Bedrock AgentCore × Datadog Observability PoV

Amazon Bedrock AgentCore 上で動く非同期チャットエージェントに対して、Datadog による
E2Eオブザーバビリティ（RUM / APM / LLM Observability）を組み込んだサンプル実装です。

- フロントエンド〜API Gateway〜Lambda〜SQS〜AgentCore Runtime までの非同期構成
- Datadog RUM Browser SDK、Datadog Lambda Extension、OpenTelemetry の3点を実際に組み込み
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
        Harness["Harness (BedrockAgentCoreApp)<br/>③ OTel → LLM Observability"]
        LangGraphAgent["LangGraph Agent<br/>(create_react_agent)"]
        Harness --> LangGraphAgent
    end

    Note["⚠️ Harness経由の呼び出しのため、<br/>Worker Lambda(APM)とのトレース連結は未達成<br/>（Harnessを介さない構成での再検証を別途予定）"]

    User -- "HTTPS" --> CF
    User -. "login (PKCE)" .-> Cognito
    CF -- "/api/* (same-origin proxy)" --> APIGW
    APIGW -. "JWT検証" .-> Cognito
    APIGW --> APILambda
    APILambda --> SQS
    APILambda --> DDB
    SQS --> Worker
    Worker -- "invoke_agent_runtime" --> Harness
    Worker --> DDB
    Harness -.-> Note

    classDef note fill:#fff3cd,stroke:#d9822b,color:#664d03,text-align:left;
    class Note note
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
| ③ | AgentCore Runtime のハーネス（LangGraph） | Datadog SDKは使わず、OpenTelemetry SDK（`openinference-instrumentation-langchain`）でLangGraph/LLM呼び出しを自動計装し、Datadog OTLPインテークへ直接送信（[LLM Observability](https://docs.datadoghq.com/llm_observability/)） |

### 動作確認結果

実際にAWSへデプロイし、Datadog MCP（Datadogへのクエリツール）を使って以下を確認済みです。

![verification](docs/datadog-verification-result.png)

- ✅ RUM（session / view / action / resource イベント）がDatadogに到達
- ✅ APM（`agent-api` / `agent-worker` サービス）のLambdaトレースがDatadogに到達
- ✅ LLM Observability（`ky_agentcore_agent` サービス）にLangGraph/LLM呼び出しのスパン（入出力・トークン数含む）が到達
- ✅ RUM ⇔ APM のトレース連結（ブラウザでのAPI呼び出しのtrace_idとLambda側APMトレースのtrace_idが一致）
- ✅ API Lambda ⇔ Worker Lambda のトレース連結（SQS経由のData Streams Monitoring）
- ⚠️ **既知の制約**: Worker Lambda ⇔ AgentCore Runtime 間のトレース連結は未達成です。
  `invoke_agent_runtime` API の `traceParent` パラメータは、AgentCore Runtimeの**Harness（`BedrockAgentCoreApp`）**へ
  リクエストヘッダーとして転送されないため（コントロールプレーン内部で消費される想定）、
  Lambda側のAPMトレースとAgentCore側のLLM Observabilityトレースは別のtrace_idになります。
  双方とも独立してDatadogには届きます。
  本PoVはAgentCore RuntimeのHarnessを利用する構成のため、この制約はHarnessの仕様に起因すると考えています。
  Harnessを使わない構成（別途検証予定）でこの制約が解消されるか、切り分けを行う予定です。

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

### ③ AgentCore Runtime ハーネス — Datadogへのエクスポート設定

Datadog固有の設定は、生成したOTelスパンをDatadog OTLPインテークへ向けるための以下の環境変数のみ
（`agentcore deploy --env KEY=VALUE ...` で指定。デプロイのたびに毎回フルセットで指定する必要がある点に注意）。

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
| AgentCore Runtime (LLM Observability) | dev | 1.0.0 | `<AGENT_NAME>`（`OTEL_RESOURCE_ATTRIBUTES`のservice.name） |

AgentCore側は `OTEL_RESOURCE_ATTRIBUTES` に `deployment.environment.name` / `service.version` を追加することで、
他の計装ポイントとenv/versionを揃えている（Datadog側でspanの `env` / `version` タグとして反映されることを確認済み）。

## デプロイ手順

### 前提条件

- AWS CLI（認証設定済み）、[AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html)
- Python 3.11+
- `pip install bedrock-agentcore-starter-toolkit`（`agentcore` CLI）
- Amazon Bedrock でのモデルアクセス有効化（Claude Haiku）
- Datadog アカウント、APIキー（`DD_API_KEY`）、サイト（`DD_SITE`、例: `datadoghq.com`）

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

# Datadog OTel設定込みでデプロイ（--env は毎回フルセットで指定する必要がある。
# .bedrock_agentcore.yaml には保存されないため、省略すると計装が無効化される）
agentcore deploy \
  --env DISABLE_ADOT_OBSERVABILITY=true \
  --env OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf \
  --env OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://otlp.<DD_SITE>/v1/traces \
  --env "OTEL_EXPORTER_OTLP_TRACES_HEADERS=dd-api-key=${DD_API_KEY},dd-otlp-source=llmobs" \
  --env "OTEL_RESOURCE_ATTRIBUTES=service.name=ky_agentcore_agent,deployment.environment.name=dev,service.version=1.0.0" \
  --env OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental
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

## ディレクトリ構成

```
.
├── agent/                    # AgentCore Runtime にデプロイするLangGraphエージェント
│   ├── agent.py
│   └── requirements.txt
├── functions/
│   ├── api/                  # ジョブ登録・ステータス取得Lambda
│   ├── worker/                # SQS消費 → AgentCore呼び出しLambda
│   └── conversations/         # 会話履歴一覧・取得Lambda
├── frontend/
│   └── index.html            # 静的フロントエンド（RUM組み込み済み）
├── infra/
│   ├── cognito.yaml           # 共有Cognito基盤
│   ├── template.yaml          # SAMテンプレート（API/SQS/Worker/CloudFront/S3）
│   └── samconfig.toml
└── docs/
    └── datadog-verification-result.png
```

## クリーンアップ

```bash
aws cloudformation delete-stack --stack-name <SAM_STACK_NAME>
cd agent && agentcore destroy
aws cloudformation delete-stack --stack-name agentcore-cognito   # 他のPoVと共有していない場合のみ
aws secretsmanager delete-secret --secret-id <STACK_NAME>/datadog-api-key --force-delete-without-recovery
```

## セキュリティに関する注意

- `agent/.bedrock_agentcore.yaml` および `agent/.bedrock_agentcore/` にはAWSアカウントID・IAMロールARN・
  Memory ARN などアカウント固有情報が含まれます（`.gitignore` で除外済み）。外部共有時は含めないでください。
- `frontend/index.html` の RUM `clientToken` はクライアント公開が前提のトークンですが、
  `applicationId` と合わせて環境固有の値のため、フォークして利用する場合は各自のDatadog組織で
  作成し直してください。
- Datadog API Key・AWSアカウントID・Cognito User Pool IDなど環境固有の値は環境変数 / Secrets Manager /
  デプロイ時パラメータで注入する設計とし、コード・テンプレートにはハードコードしていません。

## ライセンス

ベースとした [aws-samples/sample-ai-agent-architectures-agentcore](https://github.com/aws-samples/sample-ai-agent-architectures-agentcore)
は MIT-0 License です。
