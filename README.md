# 双上联边界路由器 · BGP 平滑重启演练

一个 Flask 演练页：内置 6 条 IPv4 前缀和两侧（A/B）上联优先级，页面实时显示每条
前缀选中的出口或“不可达”。可以模拟 A 侧邻居重启、重连、逐条重报、报齐，宽限期内
再次掉线、迟到消息，也可以随时改 B 侧通告或推进逻辑时钟。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

本地不带 Docker 时：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q                     # 单元 + 接口测试
python tests/drill_scenarios.py         # 端到端演练场景（自起临时服务）
flask --app app run --port 8000
```

Docker Compose 用单 worker（状态在内存里，必须所有请求共享同一份状态），
线程数 4 足够页面轮询；`GRACE_SECONDS` 默认 30。

## 模型与规则

- **选路**：同一前缀在两侧通告中选优先级最高者；优先级相同取 A。优先比较
  “是否正常通告”：**同前缀正常通告优先于旧通告**，旧通告只在没有正常通告可用时
  继续转发（重启时链路仍通、转发不中断，但不会盖住对端仍然正常的通告）。
- **重启**：A 的会话结束，此前通告全部标为旧通告并保留转发；宽限期从**首次重启**
  起算 30 秒。重启本身会把这批前缀重选一次（可能改走 B 的正常通告），但不会撤销
  任何路由。
- **重报**：重连后的新会话逐条重报；同侧同前缀的正常通告直接替换旧条目（即使优先级
  更低）。不填优先级时沿用该前缀此前通告过的值，没有旧条目则用内置值。
- **再次掉线**：报齐前会话又断，上一会话的通告全部重新变旧，必须由下一会话重报；
  **宽限期不延长**，仍从首次重启计时。带已结束会话号的迟到消息被拒绝并计数。
- **报齐 / 到期**：整批撤下该侧仍未重报的旧路由，并按一个批次只重选受影响的前缀；
  到期时若会话在线则回到正常、离线则记为 DOWN。
- **B 侧**：通告/撤销随时生效，也在同一批重选范围内。
- **一致性**：所有修改在一把锁内完成，先算完整批次再整体替换已发布快照；
  查询只读快照，看不到撤到一半的表。每次成功动作和每次被拒绝的动作都会发布新快照。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 当前快照（`no-store`） |
| GET | `/api/config` | 宽限期、内置前缀/优先级 |
| POST | `/api/action` | `{"type": ...}`，见下 |
| POST | `/api/reset` | 重置 |
| GET | `/healthz` | 健康检查 |

动作类型：`restart` / `reconnect` / `drop`（`side`）、`readvertise`
（`side`、`prefix`、可选 `priority`、可选 `session_id`）、`complete`、
`advertise`（`side`、`prefix`、可选 `priority`；不带 `priority` 即撤销）、
`advance`（`seconds`）、`reset`。被业务规则拒绝返回 409 + `code`，并附带当前快照。

## 文件

- `engine.py`：状态机与选路（无 Flask 依赖，便于单测）
- `app.py`：Flask 页面/API
- `templates/index.html`、`static/app.js`、`static/style.css`：演练页
- `tests/test_engine.py`、`tests/test_api.py`：pytest
- `tests/drill_scenarios.py`：端到端场景（重连再掉线、交错更新、快照原子性）
