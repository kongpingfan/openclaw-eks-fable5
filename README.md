# OpenClaw + Telegram + Claude Fable 5 (Bedrock) on EKS

在 **AWS EKS** 上部署 [OpenClaw](https://github.com/openclaw/openclaw)（自托管 AI 助手，Telegram 当客户端），底层模型用 **Claude Fable 5**（通过 AWS Bedrock）。

这份 repo 是一次**真实端到端跑通**的完整记录 —— 包含最终可用的 K8s 清单、SigV4 代理源码，以及一路踩到的 5 个坑和它们的根因。文档写的“理论方案”和真实账号跑起来之间的差距，全在下面。

> ⚠️ 本 repo **不含任何密钥**。Telegram Bot Token、Gateway Token 都通过 Kubernetes Secret 注入，从不写进清单。

---

## TL;DR：最终架构

Fable 5 在很多账号上**不能走标准 Bedrock `converse`**（会撞 data-retention 墙），只能走 **Mantle 端点**；而 Mantle 端点只认 **SigV4**（bearer token 会 401）。OpenClaw 的 Mantle provider 只支持 bearer token，所以中间加一个**极小的 SigV4 代理边车**把两者接上：

```
Telegram ─► OpenClaw ─http─► fable5-proxy(SigV4) ─► Bedrock Mantle ─► Fable 5
              └────── 同一 Pod 两容器，共用同一个 IRSA ServiceAccount ──────┘
```

- **认证**：EKS 上用 IRSA（IAM Roles for Service Accounts）→ 代理拿到 SigV4 凭据，无静态 AK/SK。
- **模型 ID**：Mantle 下是 `anthropic.claude-fable-5`（**无** `us.` 前缀）。
- **代理**：`python:3.12-slim` 启动时 pip 装依赖、源码从 ConfigMap 挂入 —— **无需自建镜像 / ECR**。

---

## 文件清单

| 文件 | 作用 |
|---|---|
| [bedrock-invoke.json](bedrock-invoke.json) | IRSA 用的 IAM policy（含 `bedrock:*` **和** `bedrock-mantle:*`） |
| [openclaw-config.yaml](openclaw-config.yaml) | ConfigMap：`openclaw.json`，provider 指向本地代理 |
| [openclaw-deploy.yaml](openclaw-deploy.yaml) | Deployment：主容器 openclaw + 代理边车 + PVC 持久化 |
| [openclaw-pvc.yaml](openclaw-pvc.yaml) | PVC：持久化会话与配对授权（否则重启即丢） |
| [fable5-proxy/app.py](fable5-proxy/app.py) | SigV4 代理：Anthropic-Messages 接口 → `AnthropicBedrockMantle` |
| [fable5-proxy/Dockerfile](fable5-proxy/Dockerfile) | 生产环境打正式镜像用（本 repo 起步用无镜像方案，见下） |
| [fable5-proxy/requirements.txt](fable5-proxy/requirements.txt) | 代理依赖 |

---

## 前置条件

- 一个 EKS 集群（`kubectl` 已连上），已开启 **OIDC provider**（IRSA 需要）。
- 账号已开通 Fable 5。
- 本地装了 `aws` CLI、`eksctl`、`kubectl`。
- 一个 Telegram Bot Token（找 @BotFather 申请）。

贯穿全文的变量（**按你的实际环境改**）：

```bash
export AWS_ACCOUNT_ID=<你的账号ID>
export CLUSTER_NAME=<你的EKS集群名>
export CLUSTER_REGION=us-west-2      # 集群所在区
export BEDROCK_REGION=us-east-1      # Fable 5 Mantle 所在区（见坑 #3）
export NS=openclaw
```

---

## 部署步骤

### 0. 先验证走不走得通 converse（决定要不要代理）

这一步一分钟，直接决定后面走哪条路：

```bash
cat > /tmp/t.json <<'EOF'
{"messages":[{"role":"user","content":[{"text":"say pong"}]}],"inferenceConfig":{"maxTokens":50}}
EOF
aws bedrock-runtime converse --region "$BEDROCK_REGION" \
  --model-id us.anthropic.claude-fable-5 --cli-input-json file:///tmp/t.json
```

- ✅ 正常返回 → 恭喜，你可以走标准 Bedrock `converse`，不需要本 repo 的代理（配置更简单）。
- ❌ `ValidationException: data retention mode 'default' is not available for this model`
  → 你的账号只能走 Mantle，**继续本文**。（我遇到的就是这个。）

### 1. IAM Policy + IRSA ServiceAccount

```bash
# 创建 policy（bedrock-invoke.json 里同时含 bedrock:* 和 bedrock-mantle:*，见坑 #3）
aws iam create-policy --policy-name BedrockInvoke \
  --policy-document file://bedrock-invoke.json

# 幂等关联 OIDC
eksctl utils associate-iam-oidc-provider \
  --cluster "$CLUSTER_NAME" --region "$CLUSTER_REGION" --approve

# 建 namespace + IRSA SA
kubectl create namespace "$NS"
eksctl create iamserviceaccount \
  --name openclaw-sa --namespace "$NS" \
  --cluster "$CLUSTER_NAME" --region "$CLUSTER_REGION" \
  --attach-policy-arn "arn:aws:iam::${AWS_ACCOUNT_ID}:policy/BedrockInvoke" \
  --approve --override-existing-serviceaccounts
```

### 2. Secret（Telegram token —— 唯一的密钥）

```bash
kubectl -n "$NS" create secret generic openclaw-secrets \
  --from-literal=TELEGRAM_BOT_TOKEN='123456:你的BotToken' \
  --from-literal=OPENCLAW_GATEWAY_TOKEN="$(openssl rand -hex 32)"
```

### 3. ConfigMap（含代理源码）

```bash
# openclaw 配置
kubectl apply -f openclaw-config.yaml
# 代理源码做成 ConfigMap（无镜像方案，见坑 #5）
kubectl -n "$NS" create configmap fable5-proxy-src --from-file=app.py=fable5-proxy/app.py
```

> ⚠️ 如果你的 `BEDROCK_REGION` 不是 `us-east-1`，改 `openclaw-deploy.yaml` 里代理容器的 `AWS_REGION`。

### 4. PVC + Deployment

```bash
kubectl apply -f openclaw-pvc.yaml
kubectl apply -f openclaw-deploy.yaml
kubectl -n "$NS" rollout status deploy/openclaw --timeout=240s
```

### 5. 验证 + 配对

```bash
# 代理→Bedrock 直连测（最易错的一环）
POD=$(kubectl -n "$NS" get pod -l app=openclaw -o jsonpath='{.items[0].metadata.name}')
kubectl -n "$NS" exec "$POD" -c fable5-proxy -- python3 -c '
from anthropic import AnthropicBedrockMantle
c = AnthropicBedrockMantle(aws_region="us-east-1")
m = c.messages.create(model="anthropic.claude-fable-5", max_tokens=100,
    messages=[{"role":"user","content":"say pong"}])
print(m.content[0].text)'
```

然后去 Telegram 给 bot 发消息。首次会提示配对码，用返回的命令批准：

```bash
kubectl -n "$NS" exec "$POD" -c openclaw -- openclaw pairing approve telegram <配对码>
```

再发一条消息 → Fable 5 回复。✅ 完成。

---

## 踩过的 5 个坑（真实记录）

### 坑 #1：Fable 5 走 converse 撞 data-retention 墙
`ValidationException: data retention mode 'default' is not available for this model`。
这不是权限问题，是该账号的 Fable 5 **只能走 Mantle 端点**。→ 必须上 SigV4 代理。用上面 §0 一步就能判定。

### 坑 #2：`AWS_BEARER_TOKEN_BEDROCK: ""` 是有害的（最坑的一个）
文档建议“显式清空 bearer token 以防误用”，于是设了 `value: ""`。结果 anthropic SDK 检测到**这个环境变量存在**（哪怕空值），就用它构造 `Authorization: Bearer `（空）头：

```
httpcore.LocalProtocolError: Illegal header value b'Bearer '
```

SigV4 直接不生效。**正解：完全不设这个变量**（从 Deployment env 里删掉，而不是设空）。不设 = 走 AWS SDK 凭据链 = IRSA SigV4。

### 坑 #3：Mantle 用独立的 IAM action 命名空间
以为给了 `bedrock:InvokeModel` 就够了，结果 403：

```
not authorized to perform: bedrock-mantle:CreateInference
```

Mantle 端点的 action 是 **`bedrock-mantle:*`**，跟 `bedrock:*` 是两套。policy 必须加 `bedrock-mantle:CreateInference` 和 `bedrock-mantle:CreateInferenceWithResponseStream`。

### 坑 #4：Fable 5 Mantle 有区域差异
集群在 us-west-2，但 `anthropic.claude-fable-5` 的 Mantle 端点在 us-west-2 报 404「模型不存在」，**只有 us-east-1 能调通**。所以代理容器 `AWS_REGION=us-east-1`，而集群运维仍在 us-west-2。IRSA 凭据是全局的、IAM policy 用 `Resource:"*"`，跨区没问题。（各账号可用区可能不同，用 §0 的方式逐个试。）

### 坑 #5：一堆环境/版本小坑
- **`node:24-slim` 没有 `wget`/`curl`**：等待代理就绪的 `until wget ...` 循环永远失败、卡死启动。改用 node 自带的 `fetch`：`node -e "fetch('http://localhost:8080/healthz')..."`。
- **openclaw 新版要求 `gateway.mode`**：不设会 `Gateway start blocked: existing config is missing gateway.mode`。在 `openclaw.json` 加 `"gateway": {"mode": "local"}`。
- **配对瞬间的 session 抢锁**：`reply session initialization conflicted for agent:main:main`。批准配对的动作会创建一个半初始化 session，如果这时正好有消息进来会撞锁并**无限重试**。处理：清 `sessions/` 目录后重启；批准配对后**稍等几秒**再发消息。
- **`emptyDir` 会丢配对**：会话和配对授权存在 `/root/.openclaw`，用 `emptyDir` 则 Pod 一重启就得重新配对。换成 PVC（`openclaw-pvc.yaml`）持久化，并把 Deployment 的 `strategy` 设为 `Recreate`（PVC 是 RWO，滚动更新会新旧 Pod 抢挂卷）。

---

## 关于代理镜像：无镜像 vs 正式镜像

本 repo 起步用**无镜像方案**：边车用官方 `python:3.12-slim`，启动时 `pip install` 依赖、`app.py` 从 ConfigMap 挂入。好处是**完全不需要 Docker / ECR**，改代码只需更新 ConfigMap。代价是每次 Pod 重启要联网装包（几十秒）。

**生产环境**建议用 [fable5-proxy/Dockerfile](fable5-proxy/Dockerfile) 打正式镜像推到 ECR，把边车 `image` 换成你的镜像、去掉启动时的 pip install。更快更稳、可离线。

---

## 排错速查

| 现象 | 处理 |
|---|---|
| `Illegal header value 'Bearer '` | 删掉 `AWS_BEARER_TOKEN_BEDROCK` 环境变量（别设空字符串）。坑 #2 |
| `bedrock-mantle:CreateInference` 403 | policy 缺 `bedrock-mantle:*` action。坑 #3 |
| Mantle 404 模型不存在 | 换 `BEDROCK_REGION`（试 us-east-1）；ID 必须无 `us.` 前缀。坑 #4 |
| `data retention mode 'default'` | 账号只能走 Mantle，用本 repo 的代理方案。坑 #1 |
| 启动卡在 `waiting for fable5-proxy...` | `node:24-slim` 无 wget。坑 #5 |
| `missing gateway.mode` | config 加 `gateway.mode=local`。坑 #5 |
| `reply session initialization conflicted` | 清 sessions 目录重启；配对后等几秒再发消息。坑 #5 |
| `NoCredentialsError` | IRSA 没生效：查 SA 注解 `eks.amazonaws.com/role-arn`、Pod 是否用 `openclaw-sa`、OIDC 是否关联。 |
