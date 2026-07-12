# 在 EKS 上部署 OpenClaw + Telegram，用 Fable 5（Bedrock）当模型

本文档记录如何在 **AWS EKS** 上部署 [OpenClaw](https://github.com/openclaw/openclaw)（自托管 AI 助手，用 Telegram 当客户端），让它使用 **Claude Fable 5**（通过 AWS Bedrock）作为底层模型。

> Telegram Bot Token 的申请（@BotFather）你已经会了，本文只说 token 放哪里，不展开。

---

## 0. 两条路线，先试 A

让 OpenClaw 用 Fable 5 有两条路，**优先走 A**：

| | **方案 A（本文主线）** | **方案 B（兜底，见附录）** |
|---|---|---|
| Provider | OpenClaw 自带 `amazon-bedrock`（标准 `bedrock-converse-stream`） | 自建 SigV4 代理边车 → Mantle |
| 模型 ID | `us.anthropic.claude-fable-5`（`us.` 前缀） | `anthropic.claude-fable-5`（无 `us.`） |
| 认证 | AWS SDK 凭据链 = **SigV4**（EKS 上用 IRSA） | 同样 SigV4，但由代理容器完成 |
| 配置量 | 几行 `openclaw.json` | 额外一个代理镜像 + 边车 |

**为什么先 A**：OpenClaw 源码里**已经内置** Fable 5 走标准 Bedrock converse 的支持（见相关 PR #97262 / #99324 等，模型 ID 用 `us.anthropic.claude-fable-5`，认证走 AWS SDK 凭据链）。所以理论上不需要任何代理，配置即用。

**什么时候才需要 B**：如果你的账号在 converse 路径上撞到
`ValidationException: data retention mode 'default' is not available for this model`
（这是你在 `test_bedrock_fable5.py` 里遇到过的墙），说明该账号的 Fable 5 只能走 **Mantle 端点**，而 OpenClaw 的 Mantle provider 只支持 bearer token（对 Fable 5 会 401）——这时才需要附录 B 的 SigV4 代理。

> ⚠️ **诚实提醒**：OpenClaw 里 Fable 5 走 converse 的支持，多个相关 PR 都注明「**未在真实 AWS 账号端到端验证**」。而你本地验证过 converse 会撞 data-retention 墙。所以 A 能不能通，**取决于你账号/区域的 data retention 配置**——先按本文跑 §6 的验证，一眼就知道走 A 还是 B。

---

## 1. 前置条件

- 一个可用的 EKS 集群（`kubectl` 已连上），且开启了 **OIDC provider**（IRSA 需要）。
- 账号已开通 Fable 5，区域能调 Bedrock（本文用 `us-east-1`，示例账号 `<AWS_ACCOUNT_ID>`）。
- 本地装了 `aws` CLI、`eksctl`。
- 一个 Telegram Bot Token。

设几个贯穿全文的变量：

```bash
export AWS_REGION=us-east-1
export AWS_ACCOUNT_ID=<AWS_ACCOUNT_ID>
export CLUSTER_NAME=<你的EKS集群名>
export NS=openclaw
```

---

## 2. IAM：给 OpenClaw Pod 一个可调 Bedrock 的角色（IRSA）

方案 A 不需要静态 AK/SK —— OpenClaw 的 `amazon-bedrock` provider 走 AWS SDK 默认凭据链，在 EKS 上会自动捡起 IRSA 注入的 web identity token（即 SigV4）。

### 2.1 权限策略

创建 `bedrock-invoke.json`：

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "InvokeBedrock",
      "Effect": "Allow",
      "Action": [
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream"
      ],
      "Resource": "*"
    },
    {
      "Sid": "DiscoverModels",
      "Effect": "Allow",
      "Action": [
        "bedrock:ListFoundationModels",
        "bedrock:ListInferenceProfiles"
      ],
      "Resource": "*"
    }
  ]
}
```

> `ListFoundationModels` / `ListInferenceProfiles` 给 OpenClaw 的模型自动发现用；权限收敛时可去掉。跑通后可把 `InvokeModel` 的 `Resource` 收窄到 Fable 5 的模型/推理档 ARN。

```bash
aws iam create-policy \
  --policy-name BedrockInvoke \
  --policy-document file://bedrock-invoke.json
```

### 2.2 用 eksctl 建 ServiceAccount + IAM Role

```bash
# 确保集群有 OIDC provider（幂等）
eksctl utils associate-iam-oidc-provider \
  --cluster "$CLUSTER_NAME" --region "$AWS_REGION" --approve

eksctl create iamserviceaccount \
  --name openclaw-sa \
  --namespace "$NS" \
  --cluster "$CLUSTER_NAME" \
  --region "$AWS_REGION" \
  --attach-policy-arn "arn:aws:iam::${AWS_ACCOUNT_ID}:policy/BedrockInvoke" \
  --approve \
  --override-existing-serviceaccounts
```

它会建好 `openclaw` 命名空间里的 `openclaw-sa`，并绑定一个信任集群 OIDC 的 IAM Role。**OpenClaw 容器用这个 SA 就能自动拿到 AWS 凭据。**

---

## 3. Secret：Telegram token

```bash
kubectl -n "$NS" create secret generic openclaw-secrets \
  --from-literal=TELEGRAM_BOT_TOKEN='123456:你的BotToken' \
  --from-literal=OPENCLAW_GATEWAY_TOKEN="$(openssl rand -hex 32)"
```

---

## 4. ConfigMap：`openclaw.json`（方案 A 核心）

用自带的 `amazon-bedrock` provider，`api: bedrock-converse-stream`，`auth: aws-sdk`，模型 ID `us.anthropic.claude-fable-5`。

**关键**：显式给 Fable 5 设 `maxTokens`（如 128000）。否则会落到默认 4096，adaptive thinking 一开，思考块就把预算吃光，回复直接被 `length` 截断（这是 issue #97176 的坑）。

`openclaw-config.yaml`：

```yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: openclaw-config
  namespace: openclaw
data:
  openclaw.json: |
    {
      "channels": { "telegram": { "enabled": true } },
      "models": {
        "providers": {
          "amazon-bedrock": {
            "api": "bedrock-converse-stream",
            "auth": "aws-sdk",
            "baseUrl": "https://bedrock-runtime.us-east-1.amazonaws.com",
            "models": [
              {
                "id": "us.anthropic.claude-fable-5",
                "name": "Claude Fable 5",
                "reasoning": true,
                "input": ["text"],
                "contextWindow": 1000000,
                "maxTokens": 128000
              }
            ]
          }
        }
      },
      "agents": {
        "defaults": {
          "model": { "primary": "amazon-bedrock/us.anthropic.claude-fable-5" }
        }
      }
    }
```

```bash
kubectl apply -f openclaw-config.yaml
```

> - **模型 ID 前缀**：走 converse 用 `us.anthropic.claude-fable-5`（区域推理档）。若报模型不存在，试全局档 `global.anthropic.claude-fable-5` 或纯 `anthropic.claude-fable-5`。这跟 Mantle 端点的 `anthropic.` 规则不同，别混。
> - 不要设 `AWS_BEARER_TOKEN_BEDROCK`——方案 A 走 SDK 凭据链即可；设了反而可能优先用它。

---

## 5. Deployment：OpenClaw gateway

`openclaw-deploy.yaml`：

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: openclaw
  namespace: openclaw
spec:
  replicas: 1
  selector:
    matchLabels: { app: openclaw }
  template:
    metadata:
      labels: { app: openclaw }
    spec:
      serviceAccountName: openclaw-sa   # ← 第 2 步的 IRSA SA
      containers:
        - name: openclaw
          image: node:24-slim
          command: ["/bin/sh", "-c"]
          args:
            - |
              set -e
              npm install -g openclaw@latest
              mkdir -p /root/.openclaw
              cp /config/openclaw.json /root/.openclaw/openclaw.json
              exec openclaw gateway
          env:
            - name: AWS_REGION
              value: us-east-1
            - name: TELEGRAM_BOT_TOKEN
              valueFrom:
                secretKeyRef: { name: openclaw-secrets, key: TELEGRAM_BOT_TOKEN }
            - name: OPENCLAW_GATEWAY_TOKEN
              valueFrom:
                secretKeyRef: { name: openclaw-secrets, key: OPENCLAW_GATEWAY_TOKEN }
          volumeMounts:
            - name: config
              mountPath: /config
            - name: state
              mountPath: /root/.openclaw
          resources:
            requests: { cpu: "250m", memory: "512Mi" }
            limits:   { cpu: "1",    memory: "1Gi" }
      volumes:
        - name: config
          configMap: { name: openclaw-config }
        - name: state
          emptyDir: {}
```

```bash
kubectl apply -f openclaw-deploy.yaml
```

> **生产建议**：
> - `node:24-slim` + 启动 `npm install` 只适合起步；正式环境自建装好 `openclaw` 的镜像，或用官方 `Dockerfile`，避免每次拉起联网装包。
> - `state` 用 `emptyDir`（重启即丢会话）。要持久化换成 PVC。

---

## 6. 验证（决定走 A 还是 B 的关键一步）

```bash
# 1) Pod 起来了吗
kubectl -n "$NS" get pods -l app=openclaw

# 2) 看日志：模型是否加载、Telegram 是否连上、有没有 Bedrock 报错
kubectl -n "$NS" logs deploy/openclaw -f

# 3) 确认 Fable 5 已注册
kubectl -n "$NS" exec deploy/openclaw -- openclaw models list | grep -i fable

# 4) 端到端：在 Telegram 给 Bot 发 "ping"，应得到 Fable 5 回复
```

**看日志时重点盯这条**：

- ✅ 正常回复 → 方案 A 通了，收工。
- ❌ 出现 `ValidationException: data retention mode 'default' is not available for this model`
  → 你的账号 Fable 5 **不能走 converse**，只能走 Mantle。**转附录 B。**

---

## 7. 排错速查

| 现象 | 原因 / 处理 |
|---|---|
| `NoCredentialsError` / `Unable to locate credentials` | IRSA 没生效。查 `kubectl -n $NS describe sa openclaw-sa` 有无 `eks.amazonaws.com/role-arn` 注解；Pod 是否 `serviceAccountName: openclaw-sa`；OIDC provider 是否已关联。 |
| `AccessDeniedException` | IAM 策略没覆盖该模型，或账号未开通 Fable 5。先放宽 `Resource: "*"`，再收窄。 |
| 回复被 `length` 截断 / 空回复 | `maxTokens` 落到默认 4096 被 thinking 吃光。确认 §4 里显式设了 `maxTokens: 128000`（issue #97176）。 |
| 模型不存在 / 404 | 换模型 ID 前缀：`us.` → `global.` → 纯 `anthropic.`。 |
| **`data retention mode 'default' ...`** | **账号 Fable 5 只能走 Mantle → 转附录 B。** |

---

## 附录 A：用静态 AWS 凭据代替 IRSA（仅测试）

```bash
kubectl -n "$NS" create secret generic aws-creds \
  --from-literal=AWS_ACCESS_KEY_ID=AKIA... \
  --from-literal=AWS_SECRET_ACCESS_KEY=...
```

在 openclaw 容器 `env` 里用 `secretKeyRef` 注入这两个变量即可。生产优先 IRSA，避免长期密钥落盘。

---

## 附录 B：兜底方案 —— SigV4 代理边车走 Mantle

**仅当 §6 撞到 data-retention 墙时才需要。** 原理：OpenClaw 的 Mantle provider 只支持 bearer token，而 Fable 5 的 Mantle 端点只认 SigV4（bearer → 401，你已验证）。所以加一个极小代理，把 `AnthropicBedrockMantle`（SigV4）包成 Anthropic-Messages HTTP 服务，OpenClaw 指向它。

```
Telegram ─► OpenClaw ─http─► fable5-proxy(SigV4) ─► Bedrock Mantle ─► Fable 5
              └────── 同一 Pod 两容器，代理用同一个 IRSA SA ──────┘
```

### B.1 代理源码 `fable5-proxy/app.py`

```python
#!/usr/bin/env python3
"""Fable 5 SigV4 代理：对内暴露 Anthropic Messages 接口，对外用
AnthropicBedrockMantle(SigV4) 转发到 Bedrock Mantle。
- 认证走 AWS 默认凭据链（EKS = IRSA）。绝不要设 AWS_BEARER_TOKEN_BEDROCK（Mantle 会 401）。
- 模型强制 anthropic.claude-fable-5（无 us. 前缀）。thinking 常开，disabled 会被剥离。"""
import os
from anthropic import AnthropicBedrockMantle, APIStatusError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

REGION = os.getenv("AWS_REGION", "us-east-1")
MODEL = os.getenv("MANTLE_MODEL", "anthropic.claude-fable-5")
KNOWN = {"messages", "system", "max_tokens", "metadata", "stop_sequences",
         "temperature", "top_p", "top_k", "tools", "tool_choice", "thinking"}

app = FastAPI()
client = AnthropicBedrockMantle(aws_region=REGION)


@app.get("/healthz")
def healthz():
    return {"ok": True, "model": MODEL, "region": REGION}


def _split(payload: dict):
    payload.pop("model", None)
    payload.pop("stream", None)
    th = payload.get("thinking")
    if isinstance(th, dict) and th.get("type") == "disabled":
        payload.pop("thinking")
    kwargs = {k: v for k, v in payload.items() if k in KNOWN}
    extra = {k: v for k, v in payload.items() if k not in KNOWN}
    return kwargs, extra


@app.post("/{path:path}")
async def messages(path: str, request: Request):
    if not path.rstrip("/").endswith("messages"):
        return JSONResponse({"error": f"unsupported path: /{path}"}, status_code=404)
    payload = await request.json()
    is_stream = bool(payload.get("stream", False))
    kwargs, extra = _split(payload)
    try:
        if is_stream:
            def gen():
                with client.messages.stream(model=MODEL, extra_body=extra, **kwargs) as s:
                    for event in s:
                        yield f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        msg = client.messages.create(model=MODEL, extra_body=extra, **kwargs)
        return Response(content=msg.model_dump_json(), media_type="application/json")
    except APIStatusError as e:
        return Response(content=e.response.text, status_code=e.status_code,
                        media_type="application/json")
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": type(e).__name__, "detail": str(e)}, status_code=500)
```

`fable5-proxy/requirements.txt`：

```
anthropic[bedrock]==0.116.0
fastapi==0.115.6
uvicorn[standard]==0.34.0
```

`fable5-proxy/Dockerfile`：

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
EXPOSE 8080
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
```

构建并推 ECR（Apple Silicon 上务必 `--platform linux/amd64`）：

```bash
export ECR_REPO=fable5-proxy
aws ecr create-repository --repository-name "$ECR_REPO" --region "$AWS_REGION" || true
aws ecr get-login-password --region "$AWS_REGION" \
  | docker login --username AWS --password-stdin \
    "${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
IMG="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/${ECR_REPO}:v1"
docker buildx build --platform linux/amd64 -t "$IMG" --push ./fable5-proxy
```

### B.2 改 ConfigMap：换成自定义 provider 指向代理

把 §4 的 `models.providers` 块换成：

```json5
"providers": {
  "fable5-mantle": {
    "baseUrl": "http://localhost:8080/v1",
    "api": "anthropic-messages",
    "auth": "api-key",
    "apiKey": "env:PROXY_DUMMY_KEY",
    "models": [
      {
        "id": "anthropic.claude-fable-5",
        "name": "Claude Fable 5",
        "api": "anthropic-messages",
        "reasoning": true,
        "input": ["text"],
        "contextWindow": 200000,
        "maxTokens": 8192
      }
    ]
  }
}
```

并把 `agents.defaults.model.primary` 改成 `fable5-mantle/anthropic.claude-fable-5`。

> 代理用 `/{path:path}` 通配、只要路径以 `messages` 结尾就接，`/v1/messages`、`/anthropic/v1/messages` 都能命中，避免 OpenClaw 不同版本的 URL 拼接差异踩坑。`apiKey` 是占位符，代理会忽略。

### B.3 Deployment 加边车容器

在 §5 的 `containers:` 里，**主容器前**加一个边车，并给主容器加个 `PROXY_DUMMY_KEY` env、启动时等代理就绪：

```yaml
        - name: fable5-proxy
          image: <IMG>            # ← B.1 推的镜像
          ports:
            - containerPort: 8080
          env:
            - name: AWS_REGION
              value: us-east-1
            - name: MANTLE_MODEL
              value: anthropic.claude-fable-5
            - name: AWS_BEARER_TOKEN_BEDROCK   # 显式清空，杜绝误用 bearer
              value: ""
          readinessProbe:
            httpGet: { path: /healthz, port: 8080 }
            initialDelaySeconds: 5
            periodSeconds: 10
          resources:
            requests: { cpu: "100m", memory: "256Mi" }
            limits:   { cpu: "500m", memory: "512Mi" }
```

主容器 `env` 里加：

```yaml
            - name: PROXY_DUMMY_KEY
              value: "not-used-by-proxy"
```

主容器启动脚本里，`exec openclaw gateway` 前加一句等待：

```sh
until wget -qO- http://localhost:8080/healthz >/dev/null 2>&1; do
  echo "waiting for fable5-proxy..."; sleep 2;
done
```

边车和主容器**共用同一个 `openclaw-sa`**（IRSA），代理即可拿到 SigV4 凭据。

### B.4 附录 B 排错

| 现象 | 处理 |
|---|---|
| 代理日志 `401 Unauthorized` | 走了 bearer。确认 Pod 里 `AWS_BEARER_TOKEN_BEDROCK` 为空、SA 是 `openclaw-sa`、IRSA 生效。 |
| 代理 `NoCredentialsError` | IRSA 没生效，同 §7 对应项排查。 |
| `404` / `us.` 前缀报错 | Mantle 下模型 ID 必须 `anthropic.claude-fable-5`（**无** `us.`）。 |
| thinking `400` | 别传 `thinking:{type:"disabled"}`；代理已自动剥离。控深度用 `output_config:{effort:"high"}`（透传 `extra_body`）。 |
