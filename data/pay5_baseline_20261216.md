# Pay5 压测基线快照（2026-12-16 19:05，压测前采集）

用途：跑完后用同一口径做增量对账，保证订单/流水数量准确；并作为达梦迁移瓶颈分析的对照。

## 一、数据库基线（dbx 中远150 / 达梦 DM8 V8）

### IFOOD 库（前厅，动态分表 ts_2021040701_*）
| 指标 | 基线值 |
|---|---|
| TS_2021040701_ORDER 总行数 | 2201（max ID=27919） |
| 其中商户2026112301 当日 | 2046 单，最后 CREATE_TIME 18:28:23 |
| 当日订单状态分布 | status2×1332（16.31元）、status6×671（19.63元）、其余零星 |
| TS_2021040701_ORDER_DETAIL 总行数 | 2207 |
| TS_2021040701_ORDER_RECORD 总行数 | 873 |
| DR_PAY_FAILED_ORDER_RECORD | 0 |
| MER_EMPLOYEE 新工号 | 205 全部存在，DEL_FLAG=0、DIMISSION=0 |

### UPS 库（支付）
| 指标 | 基线值 |
|---|---|
| PAY_ORDER 总行数 | 1580（max ID=1581） |
| PAY_ORDER 当日 | 932 单，最后 ORDER_TIME 18:57:18 |
| 当日按类型 | PAY×672(113.5元)、SUBSIDY_ADD×206(20600)、VOUCHER_WRITEOFF×23、REFUND×14 等 |
| PAY_ACCOUNT_FLOW 总行数 | 3160（当日 1864，最后 18:57:19） |
| USER_CARD 总张数 | 211（新卡 205 + 旧卡若干） |
| PAY_ACCOUNT（DEL_FLAG=0） | 250 个；new205 组：205 户、每户可用 100.00、合计 20500、无负数无失效 |
| 余额异常备注 | no_card 组 40 户合计 -21624.36，其中一户 **-20500**、6 户为负、1 户 STATE≠10（历史透支/幽灵账户，是旧卡“无可交易账户或账户无余额”的根源背景） |
| old 组（旧测试卡） | 5 户合计 1123.36，含 0 余额户（之前 779 次失败的来源） |

### 达梦实例参数（MySQL→DM 迁移相关）
| 参数 | 值 | 备注 |
|---|---|---|
| 版本 | DM Database Server x64 V8 (DM8) | |
| COMPATIBLE_MODE | 4 | MySQL 兼容模式 |
| **MAX_SESSIONS** | **200** | ⚠️ 基线时刻 V$SESSIONS 已有 **102**（ACTIVE 1）。压测 200 IPS 时若连接池放大，可能先撞会话上限 |
| MEMORY_POOL | 2000 | |
| BUFFER | 10000 | 缓冲页 |
| BUFFER_POOLS | 37 | |
| ENABLE_AUDIT | 0 | |

### 热点表索引（迁移后已带索引，无明显缺失）
- PAY_ORDER：ORDER_CODE、ORDER_TIME+CODE、租户多维复合×6（含 IDX_TR: TENANT_ID,REQUEST_ID）
- PAY_ACCOUNT_FLOW：9 个复合索引（含 BILL/CREATE_TIME/TENANT 组合）
- PAY_ACCOUNT：主键 + 租户2个
- USER_CARD：TENANT_ID+CARD_NO（刷卡定位走此索引）
- TS_2021040701_ORDER：MERCHANT_ID+CREATE_TIME+STORE_ID、FOOD_CARD、ORDER_CODE 等
- MER_EMPLOYEE：IDX_FOOD_CARD 存在

## 二、服务器日志水位（150，采集时刻 2026-12-16 19:05:55）
| 日志 | 行数 | 大小 |
|---|---|---|
| /ifood-web/ifood-operating-manage/log/ifood-operating-manage-120_2026-12-16.log | 93,432 | 20.5MB |
| /ifood/data-restaurant/log/data-restaurant-120_2026-12-16.log | 1,063,740 | 293MB（DEBUG SQL 全开） |
| /logs/ups/error.log | 240,032 | 23.5MB |
| /logs/ups/debug.log | 1,136,762 | 275MB |

最后一条时间戳：operating-manage 19:05:53.756 / data-restaurant 19:05:53.756 / ups debug 19:05:55.004（error.log 末行为堆栈尾）。

## 三、跑后对账口径
1. `TS_2021040701_ORDER`：CREATE_TIME ∈ [压测开始, 结束]，MERCHANT_ID=2026112301 → 期望 = locust 成功数
2. `PAY_ORDER`：ORDER_TIME 同窗口、BIZ_ACTION=PAY → 期望 = 扣款成功数
3. `PAY_ACCOUNT_FLOW`：CREATE_TIME 同窗口 → 期望 ≈ 2×扣款单（消费+记账）
4. 失败侧：`DR_PAY_FAILED_ORDER_RECORD`、ups error.log 增量行、operating-manage AOP cost 分布
5. 每卡增量：SUBSIDY 100 - 该卡成功单×0.01（明细 CSV 按卡号汇总核对）
6. V$SESSIONS 峰值 vs MAX_SESSIONS=200（压测中采样）
