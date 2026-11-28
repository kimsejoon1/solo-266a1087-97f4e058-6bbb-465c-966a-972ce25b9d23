# Env 归属演练 API

同一个 Kubernetes Deployment 的 env 往往被多个工具（Helm、Kustomize、
Argo、CI 脚本……）分别管理。本服务是一个本地演练 API：每个工具对每个容器
提交**完整的 env 字面值声明**，服务记录"哪个值由哪些工具共同管理"，并在
改变他人管理的值时要求显式接管。

## 运行

```bash
docker compose up --build
# API: http://localhost:8000  (Swagger: /docs)
```

数据落在 Docker volume `env-data` 的 SQLite 文件里。本地不用容器时：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

测试：`pip install pytest httpx && pytest`

## 规则

| 情况 | 结果 |
| --- | --- |
| 提交的值与现有值相同 | 提交方加入共同管理（`join`），值不变 |
| 省略了原本由自己管理的变量 | 该工具退出管理（`release`） |
| 退出后已无管理方 | 删除该变量（`delete`） |
| 修改**仅自己**管理的值 | 直接更新（`update`） |
| 修改**他方也参与管理**的值，且 `takeovers` 列出该变量 | 接管成功（`takeover`），提交方成为唯一管理方 |
| 修改他方管理的值但未逐项接管 | 冲突，**整次提交不生效**，返回冲突变量及其他方管理方 |

> 值的字面量即使相同，也可以在 `takeovers` 中显式列出以直接成为唯一管理方
> （之后其他工具不能再改它而不先接管）。

`takeovers` 必须逐项列出变量名，并且这些变量必须同时出现在 `env` 中。
只要还存在未接管的冲突，整次提交就完全不写入——不会出现"一部分生效"。

## 接口

所有提交都作用于一个容器：`deployment` 默认 `demo-app`，`container`
默认 `app`；不同容器互不影响。

### `POST /submissions` — 直接提交

```json
{
  "tool": "helm",
  "env": {"LOG_LEVEL": "info", "PORT": "8080"},
  "takeovers": ["PORT"],
  "deployment": "demo-app",
  "container": "app"
}
```

* 200：已应用。返回 `applied`、逐项 `changes`（动作、旧值/新值、旧/新管理方）
  和生效后的 `state`。
* 409：仍有冲突。返回 `applied: false` 和 `conflicts: [{variable, managers}]`，
  数据库未被修改。

### `POST /previews` — 预览

请求体同上。按**当前**的值与归属计算，返回 `preview_id` 及拟变更的
`changes` / `conflicts`，**不写入任何状态**，也不锁定任何变量；期间其他工具
照常提交。`applicable` 表示此刻是否可整体应用。

### `POST /previews/{id}/confirm` — 确认

按确认**当时**的值与归属重新计算（不是照搬预览结果）：

* 200：已应用，返回生效的 `changes` 与 `state`（含每个变量的管理方）。
* 409：此刻存在冲突，返回最新 `conflicts`，不写入；预览保持 `pending`，
  可在其他工具释放/调整后重试。
* 已确认/已取消的预览再确认返回 409。

### 其他

* `GET /previews/{id}`：查看预览内容与状态（`pending` / `confirmed` /
  `cancelled`）。
* `DELETE /previews/{id}`：取消待确认的预览。
* `GET /state?deployment=…&container=…`：查看当前值与管理方。
* `GET /health`。

## 并发

写入使用 SQLite `BEGIN IMMEDIATE` 事务：读取归属快照与写入结果在同一把写锁
内完成，其他工具的提交会被串行化。测试覆盖并发相同值合并、并发改值只有一方
成功等情况。

## 结构

```
app/models.py   请求模型与校验
app/engine.py   纯归属/合并逻辑，无数据库依赖
app/db.py       SQLite 表结构与事务
app/main.py     FastAPI 路由
tests/          API 行为与并发测试
```
