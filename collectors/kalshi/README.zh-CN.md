# Kalshi 数据 agent

Team 4 套利检测流程中 Kalshi 这一端的数据入口。每运行一次，会做这几件事：
- 拉取 Kalshi 上所有开放中的市场；
- 过滤出值得拿去匹配的那部分；
- 附上订单簿；
- 把每个市场整理成一条扁平记录；
- 在交给下游之前做数据完整性检查。

[English](README.md)

```
Kalshi 公开 API ─► 拉取 ─► 过滤漏斗 ─► 订单簿 ─► 统一格式（bid 换算成 ask）─► 完整性检查 ─► JSON
                                                                                    │
                                                                                    ▼
                                         语义匹配（Jingwen）· 套利计算（Bill）· 风险验证 + Langflow（Sirius）
```

- **不需要账号或 API key**：Kalshi 的行情数据是公开的。
- **只读**：不会下任何单。
- **负责人**：David（Xiaowen Zhu）。Polymarket 那边是另一个模块。

## 快速开始

需要 Python 3.10 以上（开发环境：Python 3.12.4、requests 2.34、pandas 3.0、pytest 9.1）。以下命令都在 `collectors/kalshi/` 文件夹里运行。

```bash
cd collectors/kalshi
pip install -r requirements.txt
python scripts/fetch_kalshi.py          # 完整拉取一次，约 35 秒、230 次请求
python -m pytest -q                     # 9 个离线测试，不联网
```

| 参数 | 默认值 | 含义 |
|---|---|---|
| `--max-days` | 180 | 只保留 N 天内停止交易的市场 |
| `--min-volume` | 100 | 累计成交量至少 N 张 |
| `--depth` | 20 | 每边保留几档订单簿，`0` 表示全部保留 |
| `--include-sports` | 关 | 保留体育类（默认排除） |
| `--out` | `data/` | 输出目录 |

在代码里调用（Langflow 自定义组件包的就是这个函数）：

```python
from kalshi_agent import run

result = run({"max_days_to_close": 90, "min_volume": 500})   # 输入 dict
records, report = result["records"], result["report"]          # 输出 dict，可以直接存成 JSON
```

配置里写了不认识的参数名会直接报错，防止拼错之后悄悄用了默认值。全部参数见 [`kalshi_agent/config.py`](kalshi_agent/config.py)。

## 输出文件

| 文件 | 内容 |
|---|---|
| `data/kalshi_markets_<TS>.json` | **主数据**：一个 JSON 数组，一个市场占一行，`json.load` 可以直接读 |
| `data/kalshi_markets_<TS>.csv` | 表格版，不含订单簿档位，方便直接看 |
| `data/kalshi_report_<TS>.json` | 过滤漏斗、缺失率、完整性检查、HTTP 统计 |
| `data/watchlist.txt` | 过滤后剩下的 ticker |
| `samples/kalshi_sample.json` | 交易量最高的 100 条，带缩进 |

`<TS>` 是这次运行开始时的 UTC 时间。`data/` 不提交到仓库，因为一次完整拉取约 41MB。仓库里有两份小样本：
- [`samples/kalshi_one_market_sample.json`](samples/kalshi_one_market_sample.json)：一条完整记录（`KXFEDDECISION-26DEC-H25`：美联储 2026 年 12 月加息超过 25 个基点）。想看数据长什么样，先看这个。
- [`samples/kalshi_sample.json`](samples/kalshi_sample.json)：2026-12-01 21:10 UTC 那次拉取中交易量最高的 100 条。

## 字段（每个市场 41 个）

| 分组 | 字段 | 数据级别 |
|---|---|---|
| 身份 | `venue`、`market_id`（ticker）、`event_id`、`series_id` | 参考数据 |
| 文本和规则 | `title`、`subtitle`、`event_title`、`rules_primary`、`rules_secondary`、`rules_text`（两段拼接，不截断）、`resolution_source`（`[{name, url}]`）、`category`、`tags` | 参考数据 |
| 时间和状态 | `close_time_utc`（停止交易）、`expected_expiration_utc`（预计结算）、`can_close_early`、`status`、`market_type` | 参考数据 |
| 最优价 | `yes_bid`、`yes_ask`、`no_bid`、`no_ask` | L1 |
| 最优价上的挂单量 | `yes_bid_size`、`yes_ask_size`、`no_bid_size`、`no_ask_size` | L1 |
| 多档深度 | `orderbook_yes`、`orderbook_no`（原始 bids）、`asks_yes`、`asks_no`（换算出的 asks），格式 `[[price, size], ...]`，最优价在前 | L2 |
| 交叉核对 | `market_yes_bid`、`market_yes_ask`、`market_yes_bid_size`、`market_yes_ask_size`（market 对象自己报的值，比订单簿早几秒拉取） | L1 |
| 成交统计 | `last_price`、`volume`（累计）、`volume_24h`、`open_interest` | L1 |
| 手续费 | `fee_type`、`fee_multiplier`（Kalshi 原样返回的值，公式在套利计算那一步用） | 参考数据 |
| 时间戳 | `fetched_at_utc`（订单簿拉完的时间） | 元数据 |

约定：
- 价格是 0–1 之间的小数，一张合约到期最多付 1 美元。数量的单位是张，可以有小数。
- 所有时间都是 UTC，ISO 8601 格式。
- 没有报价时为 `null`，订单簿某一边为空时为 `[]`。
- **算套利要用 `asks_*`，不能用 `last_price`**：沿着 `asks_yes` / `asks_no` 逐档吃单，才能算出成本和能成交多少张。
- 这里的 L2 是每个价位上的合计挂单量。Kalshi 公开接口不提供逐笔挂单（L3），也不提供历史深度。
- 规则原文和 Kalshi 网站上的一字不差，原文里的错字也保留。

### ask 是怎么来的
Kalshi 的订单簿**只给买单（bids）**，YES 和 NO 各一份，按价格从低到高排。以 `p` 卖出 NO，等于以 `1 − p` 买入 YES，所以：
```
asks_yes = [(1 − p, q) 对每个 NO bid (p, q)]     # 最低价在前
asks_no  = [(1 − p, q) 对每个 YES bid (p, q)]
```
这个换算只写在 [`normalize.py`](kalshi_agent/normalize.py) 一个地方。每次运行都会拿换算结果和 market 对象自己报的 `yes_ask` 核对一遍。

## 过滤漏斗
默认规则（都可以调）：
1. 状态为 active；
2. 排除体育类（类别取自 series）；
3. 180 天内停止交易；
4. 累计成交量 ≥ 100 张；
5. 订单簿每边保留 20 档。

2026-12-01 21:10 UTC（美东时间下午 4:10）那次运行的结果：

| 步骤 | 剩下的市场数 |
|---|---:|
| 开放 event 里的全部市场 | 164,386 |
| 状态为 active | 161,064 |
| 排除体育类 | 76,096 |
| 180 天内停止交易 | 36,433 |
| 成交量 ≥ 100 | **12,727** |

保留下来的市场按类别：金融 3,158、娱乐 2,652、经济 2,009、政治 1,629、气候与天气 810、Mentions 641、加密货币 579、科技 496，其余是更小的类别。

## 完整性检查（同一次运行）
| 检查项 | 结果 |
|---|---|
| 价格超出 0–1 | 0 |
| 交叉盘（bid > ask） | 0 |
| 订单簿形态 | 双边 9,240 · 单边 3,386 · 空 101 |
| `rules_primary` / `resolution_source` 缺失 | 0% / 0% |
| `rules_secondary` 为空 | 11.9% |
| 订单簿算出的 ask ≠ market 对象报的 ask | 166 个市场（1.4%），两次请求之间报价变了 |
| 结算来源是没填完的模板 | 2 个市场 |
| HTTP | 230 次请求，5 次被限流后重试成功，0 次失败 |

## 实时订单簿录制器（REST 轮询或 WebSocket → SQL 数据库）
录美联储话题的市场（series `KXFEDDECISION`、`KXFED`，过滤条件和上面一样：成交量和截止天数），写进 SQL 数据库。**按时钟每秒一轮**：每轮都在整秒（:00.000、:01.000……）开始，Polymarket 那边按同样的节奏录，两边就能对齐。只写有变化的订单簿，不需要 API key。
```bash
python scripts/run_live.py                         # 一直录到 Ctrl-C；默认存在 data/kalshi_live.sqlite
python scripts/run_live.py --duration 15m          # 也可以写 900、2h
python scripts/run_live.py --tickers KXFEDDECISION-26DEC-H25,KXFEDDECISION-26DEC-H0 --interval 0.5
python scripts/live_report.py                      # 覆盖率、缺口、变化频率、示例订单簿
```
要写进 Postgres，就在 `.env` 或环境变量里设置 `DATABASE_URL`（也可以用 `--db-url`），例如 `postgresql+psycopg://user:pw@host:5432/db`。市场列表每 30 分钟重新读一次（`--refresh-min`），新开的合约会加进来，结算的会去掉，每次变动都有记录。

数据表（完整说明和要和 Polymarket 那边商量的问题见 [`docs/live_schema.md`](docs/live_schema.md)）：

| 表 | 一行代表 |
|---|---|
| `orderbook_ticks` | 某个市场的某个结果（YES / NO）的订单簿变了一次：L1 列加上 JSON 字符串格式的完整档位，以及 `recv_ts_ms`、`round_ts_ms` |
| `poll_rounds` | 一轮轮询，没有任何变化的轮次也会记，包括耗时、请求次数、错误、跳过的轮次 |
| `feed_events` | 启动、停止、出错、市场列表变动 |

两种数据源写进同样的表、同样的行格式，用 `source` 列区分：

| `--source` | `source` 列 | 一行代表 | 需要 |
|---|---|---|---|
| `rest`（默认） | `kalshi_rest` | 某次轮询时的完整订单簿，每个订单簿每秒最多一行 | 不需要 key（没配 key 时的备用方案，也用来核对 WebSocket 拼出的订单簿） |
| `ws` | `kalshi_ws` | 每变一次之后的完整订单簿（逐笔），`source_ts_ms` 是 Kalshi 给的时间 | Kalshi API key（只读权限就够） |

**REST 是每秒一张的快照，不是逐笔数据。** 两次轮询之间出现又消失的变化看不到，变化时间只能精确到秒。

**WebSocket（逐笔）。** Kalshi 先给每个市场推一张完整订单簿（`orderbook_snapshot`），之后每变一次推一条增量（`orderbook_delta`），带顺序号 `seq`。录制器按顺序把增量加到订单簿上，每条之后写一行变化后的完整订单簿，格式和 REST 完全一样（`round_ts_ms` 为空，不用 `poll_rounds`）。顺序号断了就记一条 `seq_gap`，然后重连、从新的完整订单簿开始；连接和断开都记在 `feed_events`。
```bash
# .env 里要有 KALSHI_API_KEY_ID 和 KALSHI_PRIVATE_KEY_PATH（见 .env.example）
python scripts/run_live.py --source ws --duration 1m
python scripts/live_report.py --source kalshi_ws
```
2026-12-04 美东 12:40:55–12:41:55，两个录制器同时录同样 98 个 Fed 市场做了核对：REST 的 592 行，每一行的订单簿都在 WebSocket 数据里出现过；在 REST 收到数据的时刻，11,564 个订单簿状态里 11,506 个（99.5%）和 WebSocket 完全一样，其余 58 个在前后 1 秒内对得上。WebSocket 写了 1,572 次变化，REST 是 396 次；786 次 YES 变化里有 592 次和同一订单簿的上一次变化在同一秒内，每秒轮询会把它们合并。从 Kalshi 时间戳到我们收到，中位数 21 毫秒，95% 分位 99 毫秒。样本：`samples/live/kalshi_ws_1min_20261204T174054.sqlite`。

## 已知的坑（failure analysis）
| 坑 | 现象 | 怎么处理的 |
|---|---|---|
| 批量订单簿的 ticker 写法 | `tickers=A,B` 会被当成一个不存在的 ticker，**返回 200 和空订单簿，不报错** | 用重复参数 `tickers=A&tickers=B`，每次最多 100 个 |
| 不存在的 ticker | 返回 200 和空数组，不是 404 | 在订单簿形态检查里算作"空" |
| 限流 | 返回 429 时不带 `Retry-After` 头（Basic 档约 20 次请求/秒） | 节流到约 16 次/秒，失败后指数退避，加随机抖动 |
| 数据分散在三层 | 类别、标签、结算来源、手续费在 **series** 上；规则、价格、时间在 **market** 上 | 按 series → event → market 合并，event 级别有覆盖值时用 event 的 |
| 报价错位 | market 对象和订单簿是隔几秒的两次请求 | 以订单簿为准，对不上的数量写进报告 |
| 没有报价 | market 对象把"没有 bid"写成 `0`、"没有 ask"写成 `1` | 转成 `null` |
| 规则原文有缺字 | 例如 `KXFEDDECISION-26DEC-H25` 写的是 "Hike   25 bps"，按上下文推断应为 "Hike >25 bps" | 原样保留；匹配时不要依赖单个字符 |
| 快照有缺口 | 电脑休眠或断网会漏掉轮次 | 在 `rounds.jsonl` 里标出来 |
| 用笔记本跑实时录制 | 2026-12-02 试跑时合上盖子，Mac 休眠了 195 秒（漏掉 224 个每秒轮次）；醒来后第一次请求又卡满了当时 30 秒的超时 | 每一轮都记在 `poll_rounds`，严重延迟另外记进 `feed_events`（`late_round`）；实时请求的超时改成 5 秒。正式录制要放在一直开着的服务器上 |

## 和其他模块对接
- Bill 的套利计算 adapter（`find_arb` 分支上的 `demo/backend/src/arbscan/payoff/adapters.py`）直接读取这些字段：`asks_yes` / `asks_no`（没有时退回用 bids）、`fee_type` / `fee_multiplier`、`close_time_utc` / `expected_expiration_utc`、`fetched_at_utc`、`status`。
- `demo/backend/src/arbscan/contracts.py` 要求价格和数量用 **Decimal 字符串**，venue 写成 `"KALSHI"`。这里输出的是 float 和 `"kalshi"`，接入时要转换一下。
- 做评估用的数据，Kalshi 和 Polymarket 要**同时拉取**（误差在一两分钟内），否则大部分价差都是时间差造成的假象。12/1 这份数据适合开发和演示，不能单独作为最终评估数据。
- 这里不计算手续费，只把 Kalshi 返回的 `fee_type` 和 `fee_multiplier` 原样传下去，具体公式要对照 Kalshi 最新的费率表。

## 目录
```
collectors/kalshi/
  kalshi_agent/   config.py client.py fetch.py filters.py normalize.py quality.py agent.py
  kalshi_live/    book.py（订单簿 → YES/NO 两行） db.py（数据表） rest_source.py（每秒轮询） ws_source.py（WebSocket 逐笔） watchlist.py（Fed 市场） report.py（录制统计）
  scripts/        fetch_kalshi.py（完整拉取一次） run_live.py（实时录制，--source rest 或 ws） live_report.py（录制统计）
  docs/           live_schema.md（实时数据表结构草案）
  tests/          离线测试；fixtures 是 2026-12-01 保存的真实 API 返回
  samples/        提交到仓库的小样本
```

API 相关的事实在 2026-12-01 对照 docs.kalshi.com 和实际返回核实过。Base URL：`https://external-api.kalshi.com/trade-api/v2`。
