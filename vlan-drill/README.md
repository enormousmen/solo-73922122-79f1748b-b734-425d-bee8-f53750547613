# VLAN 换网演练台

一个用 Flask 写的二层交换机演练页，用来观察：**入口端口改 VLAN 时，交换机仍在排队的旧网帧会发生什么**。

预置两个 VLAN：

| 端口 | 初始 VLAN |
|------|-----------|
| 1、2、3 | VLAN 10 |
| 4、5 | VLAN 20 |

每个出口的待发队列上限为 **4 帧**。

## 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

也可本地直接跑：

```bash
python3 -m pip install -r requirements.txt
python3 app.py            # 或 gunicorn -b 0.0.0.0:8000 app:app
```

## 页面能做什么

- **发帧**：选择入口端口、源 MAC、目的 MAC。页面发送时会附带当前渲染的入口 VLAN 作为断言；若端口已在别处被改网，服务端拒绝这帧（400），避免页面停留在旧状态时误发。
- **暂停 / 放行出口**：暂停后该端口的待发帧留在队列里；放行时按入队顺序全部发出。
- **改网**：把任意端口切到任一 VLAN（预置 10 / 20，也可通过 API 切到 1–4094 中任意值）。
- **实际出帧端口**与**丢弃原因**都显示在"出帧与丢弃日志"里；每个端口卡片实时显示队列占用与排队帧。
- **重置演练**：清空学习表、队列、日志，端口回到初始 VLAN。

## 转发规则（实现说明）

1. **按 VLAN 学习**：学习表键是 `(VLAN, MAC)`，值为最近一次学到该 MAC 的入口端口。同一 MAC 出现在同 VLAN 的另一个入口时记录直接迁移（最近一次入口为准）。
2. **同网内转发**：
   - 目的 MAC 在该 VLAN 已学到 → 只发往学习到的端口；
   - 目的地正好是入口本身 → 按 802.1D 过滤，不回发、不泛洪（日志原因 `same_port`）；
   - 未知单播 → 泛洪到同 VLAN 的**其余**端口；
   - 同 VLAN 没有其它端口 → 丢弃（`no_other_port`）。
3. **出口排队**：每个出口最多 4 帧待发。端口未暂停时入队即出；暂停时留在队列。队列满则丢弃并记 `queue_full`。
4. **改网清理**（`Switch.set_vlan`）：
   - 立即废弃所有"学到于该端口"的 MAC 记录；
   - 立即丢弃该端口队列中的全部待发帧（每条待发帧作为 `port_rehomed` 记入丢弃日志），队列名额随之释放；
   - 端口切回原 VLAN 时**不恢复**上述任何状态。
5. **改网复杂度**：每个端口维护自己名下 MAC 记录的索引（`_port_macs`）。改网只遍历被改端口自己的记录与其队列，代价 `O(该口记录数 + 该口排队帧数)`，与其它端口的学习记录总数无关。接口返回 `invalidated_fdb`、`discarded_pending` 和 `work` 三个计数，测试用它在 2000 条他口记录下断言 `work == 该口记录数 + 该口排队帧数`。
6. 改网不会暂停其它端口，也不影响其它端口的队列与学习记录。

## 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/state` | 端口、队列、学习表、日志全量快照 |
| POST | `/api/frames` | `{ingress, src, dst, vlan?}` 发一帧 |
| POST | `/api/ports/<n>/pause` | `{paused: bool}` 暂停 / 放行 |
| POST | `/api/ports/<n>/vlan` | `{vlan: int}` 改网 |
| POST | `/api/reset` | `{}` 或 `{ports: {1:10, ...}}` 重置 |
| GET | `/api/health` | 健康检查（Compose healthcheck 使用） |

错误统一返回 `{"error": "..."}` + 400 / 404 / 405。

## 测试

```bash
python3 -m pytest tests -q
```

- `tests/test_switch.py`：学习、泛洪、同口过滤、队列上限与放行、改网清理、复杂度、参数校验。
- `tests/test_scenarios.py`：完整换网演练（学习 → 暂停塞满队列 → 改网 → 回切）与 2000 条他口记录下的改网工作量断言。
- `tests/test_app.py`：HTTP 层、错误码（400/404/405）、重置行为。

## 文件结构

```
app.py                 Flask 路由与错误处理
switch.py              交换机模型（学习表 / 队列 / 改网）
templates/index.html   演练页
static/app.js          页面交互
static/style.css       样式
tests/                 pytest
Dockerfile             python:3.12-slim + gunicorn
docker-compose.yml     单服务，映射 8000
```
