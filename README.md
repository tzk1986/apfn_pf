# apfn_pf —— 食堂收银/支付链路 Locust 压测项目

针对 apfn 食堂系统（收银机点餐支付主链）的 locust 性能测试工程：压测脚本、测试数据生成工具、历次瓶颈分析报告。当前主线是 **150 服务器（10.50.11.150）支付链路瓶颈定位**。

## 1. 环境准备

```bash
cd D:\tangzk\apfn_pf          # 必须在项目根目录运行（脚本按相对路径读 ./data）
pip install -r requirements.txt   # locust==2.16.0、locust-plugins==0.10.0
# 仓库内已有 .venv 可直接使用
```

被测链路：收银机 → operating-manage:8090 → data-restaurant:8081 →（Redis 账户锁）→ ups-server:11000 → 达梦 DM8:5236。

## 2. 目录结构

| 路径 | 说明 |
|---|---|
| `Pay5.py` / `Pay5_ramp.py` | **150 环境支付压测（当前主线）**，见 §3 |
| `Pay.py` ~ `Pay4.py`、`apfn01*.py`、`locustfile.py`、`fastlocust.py` | 历史脚本（120/22 环境），保留备查 |
| `locustfile22.py` | 22 环境脚本，**UTF-16 LE 编码**（Windows 下 locust 直接跑会出错，需转 UTF-8 另存） |
| `testdata.py` | faker 生成测试用户 CSV（`./data/*.csv`） |
| `tools/` | 辅助模块：`loader.py` / `csvreader_cn.py`（CSV 读取）、`data_factory.py`（注册数据）、`bandwidth.py`（带宽统计） |
| `data/` | 测试数据与运行产物：**输入数据（*.csv）与基线/核查文档（*.md）已入库**，克隆即用；日志与大体量产物仍被 .gitignore 忽略 |
| `reports/` | locust HTML 报告输出目录 |
| `Pay5瓶颈分析报告_*.md` | 历次压测分析报告（12-16、12-17 上午、12-17 优化对比） |

## 3. 150 环境支付压测（主线）

两个脚本共用同一套报文与判定逻辑，模拟收银机 `/machine/goodsPayRequest` 刷卡支付 0.01 元（商户 2026112301 梁峰美食，设备 148D002006400033）：

| 脚本 | 曲线 | 用途 |
|---|---|---|
| `Pay5.py` | 20→40→60→100→150→200 users/IPS，每档 30s | 粗阶梯，整链路冒烟/复测 |
| `Pay5_ramp.py` | 1→100 IPS 共 22 档（1–5 每档 30s、6–100 每档 20s，共 490s） | **精细定位吞吐拐点**（本轮报告用它） |

公共机制：

- 速率控制：`users = min(ips×40, 2000)`，`wait = users/目标IPS`（仿 constant_total_ips，全局发起速率钳制到档位 IPS；饱和后实际发起率以 locust CSV 为准）
- token：写死初值 + 检测到登录态失效自动重登（5s 限频），账号参数见脚本 `LOGIN_PAYLOAD`
- 判定：`errCode==0 且 message==调用成功` 记成功，其余记失败并写入明细 CSV（`utf-8-sig`）
- 结果聚合：`quitting` 事件打印"状态|errCode|message"计数

### 3.1 数据文件（已入库，克隆即用）

| 文件 | 格式 | 说明 |
|---|---|---|
| `data/cardnum_150.csv` | 一行一个卡号，无表头 | 150 环境储值卡号段 4507076001–4507076205（205 张）；**卡少于 ~10 张会同卡锁串行，数据失真**（脚本会告警） |
| `data/store_food_data_150.csv` | 表头 `storeId,storeName,foodId,foodName,price,vipPrice` | 每行一个菜品，循环取用；称重菜 foodId 留空 |
| `data/card_emp_mapping_150.csv` | 卡号↔用户映射 | 对账辅助（余额/流水按卡号段关联） |

> 不同环境数据**必须分文件**（`_150` 后缀），不要与 22/120 环境旧 CSV 混用。

### 3.2 运行

```bash
cd D:\tangzk\apfn_pf

# Web 模式（http://localhost:8089；脚本带 LoadTestShape 时表单用户数被忽略，直接 Start）
locust -f Pay5_ramp.py

# headless + CSV 产物（推荐，报告数据从这里来）
locust -f Pay5_ramp.py --headless --csv data/pay5_ramp_YYYYMMDD --csv-full-history

# 冒烟（3 秒自动停）；Pay5.py 同理
PAY5_SECONDS=3 locust -f Pay5_ramp.py --headless

# 指定明细 CSV 路径
PAY5_DETAIL=./data/my_detail.csv locust -f Pay5.py --headless
```

注意：**定义了 LoadTestShape 时 locust 的 `-t` 参数不生效**，总时长由曲线决定（跑完最后一档自动停），临时截断用 `PAY5_SECONDS`。

### 3.3 标准跑测流程（历轮口径，复测请保持一致）

1. **跑前基线**（存 `data/pay5_baseline_*.md`）：DB 与主机时钟、本批卡上次 PAY 时间、商户当日订单、余额合计、V$SESSIONS、各服务日志行数水位
2. 运行阶梯压测，记录点 Start 的时刻（档位切换打印墙钟，便于与服务端日志对齐）
3. **等排空**：客户端停止后轮询本批卡 PAY 最新时间戳，连续 3 分钟无新增才开始分析
4. DB 对账（全部带过滤 `MERCHANT_ID='2026112301'` + 卡号段）：建单/扣款分钟分布、状态分布（未闭环）、重复扣款、扣款-订单关联、余额恒等式（前值 − 笔数×0.01）
5. 服务端交叉取证：ups error.log 池报错计数、data-restaurant `query dsp user fail`、ups debug.log 按分钟行数（含 `zcat` 归档）、OM 日志 AOP `cost=` 统计（其时间戳是 `[方括号]` 格式）
6. 出报告：只写有凭证的数据

## 4. 产物文件

| 产物 | 说明 |
|---|---|
| `data/pay5*_detail_*.csv` | 逐请求明细（utf-8-sig，含状态/errCode/卡号/订单号；Pay5_ramp 多一列档位 IPS）。**有写缓冲：运行中可能 0 字节，进程结束后落盘** |
| `*_stats.csv` / `*_stats_history.csv` / `*_failures.csv` | locust CSV，**GBK 编码**（Python 读：`open(p,'rb').read().decode('gbk')`）；history 的 Timestamp 为 epoch 秒，用户数列名 `User Count` |
| 报告 | 根目录 `Pay5瓶颈分析报告_*.md`；核查过程 `data/优化参数核查_开发定位_*.md` |

## 5. 环境信息速查（150）

| 项 | 值 | 取证位置（150 主机） |
|---|---|---|
| 收银入口 | `http://10.50.11.150:8090` | operating-manage |
| 支付接口 | `POST /machine/goodsPayRequest` | 前厅 `DrPayController.goodsPay` |
| 收银登录 | `POST /cashRegister/login` | — |
| 前厅日志 | — | `/ifood/data-restaurant/log/data-restaurant-120_<日期>.log` |
| 入口日志 | — | `/ifood-web/ifood-operating-manage/log/ifood-operating-manage-120_<日期>.log` |
| ups 日志 | — | `/logs/ups/debug.log`、`/logs/ups/error.log`（月归档 `2026-12/debug.*.log.gz`） |
| ups 配置 | Nacos `dataId=ups-dev.yaml, group=DEFAULT_GROUP, tenant=dm`（本地 `bootstrap.yaml` 只有 Nacos 接入信息） | 改后**必须重启**（refresh-enabled=false） |
| 数据库 | 达梦 DM8:5236；`V$DM_INI` 查参数；dm.ini 在 `/proc/<dmserver pid>/root/dmdata/data/DAMENG/` | UPS schema：`PAY_ORDER`/`PAY_ACCOUNT`/`USER_CARD`；IFOOD schema 订单表 `TS_2021040701_ORDER` |

## 6. 已知坑（务必读）

1. **工作目录**：相对路径 `./data`，跑错目录数据加载静默失败、走兜底 2 张卡。
2. **配置文件真实源是 Nacos**，本地 yaml 没有 ≠ 没配置；且**自定义 DataSource Bean 会无视 `spring.datasource.hikari.*` 标准前缀**——验证池是否生效看运行证据：启动日志池名、`ss -tnp | grep :5236` 连接数、报错里的等待毫秒数，不要只看配置。
3. **locust CSV 是 GBK**、明细 CSV 是 utf-8-sig，读错编码中文全乱。
4. **LoadTestShape 下 `-t` 失效**，`PAY5_SECONDS` 截断。
5. 统计口径：明细 CSV（有响应的请求）≠ locust stats（全部请求），报告需注明两者；`_failures.csv` 的 `method=None` 行来自请求抛异常路径，属正常。
6. 达梦对账：`PAY_ACCOUNT` 无 `USER_ID` 列，需经 `PAY_PRINCIPAL(OUTER_ID)` 桥接卡号段。
7. 旧脚本 `locustfile22.py` 是 UTF-16，22 环境复用前先转 UTF-8。
8. 压测会真实扣款：用独立卡号段/小额菜品，每轮换新数据文件并与上轮对账隔离。

## 7. 当前结论快照（2026-12-17，详见根目录报告）

- 优化前（ups Hikari 默认 10 连接未生效 + 日志税）：拐点 **2–3 IPS**，服务端恒定 40–50 笔/分。
- 连接池绑定修复 + 池扩至 40 后：拐点 **25 IPS**（1–25 档 100% 成功，1 IPS 单笔 avg 0.23s、25 IPS 档 0.95s），服务端峰值 1,476 笔/分（24.6/s），已扣款未闭环 489→**0**。
- 新瓶颈：30 IPS 起 **~21s 断连墙**（层次待取证）；logback 日志税仍未修（峰值 67.8 万行/分）。
