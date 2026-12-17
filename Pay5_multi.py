# -*- coding: utf-8 -*-
# Pay5_multi.py —— 150 服务器多商户轮转压测（2026-12-17 起，多档口真实场景版）
# 基于 Pay5_ramp.py 的曲线与判定逻辑；每次请求从 data/merchant_stores_150.csv
# 轮转取一整行"商户+档口+设备+菜品"成套参数，卡号池与登录 token 共用（已验证
# 同一收银账号可在多商户下单，见 2026-12-17 14:37 日志）。
# 运行（必须在项目根目录）：
#   cd D:\tangzk\apfn_pf
#   locust -f Pay5_multi.py --headless --csv data/pay5_multi_YYYYMMDD --csv-full-history
# 曲线：1–5 IPS 每档 30s，6–100 IPS 每档 20s，共 22 档 490s，跑完自动停止。
# 冒烟：PAY5_SECONDS=60 locust -f Pay5_multi.py --headless
# 注意：多商户共用同一卡号池，DB 对账仍按卡号段过滤；需分商户核对时用
#   明细 CSV 的 merchantId 列或订单表 MERCHANT_ID 分组。

from locust import HttpUser, LoadTestShape, task, events
import requests
import csv
import itertools
import os
import time
from collections import Counter
from datetime import datetime

# ---------------- 环境与登录（与 Pay5 系列一致，150 环境） ----------------
HOST = "http://10.50.11.150:8090"

TOKEN = "74292279E69F77D45284B3D4690240E9"
LOGIN_PAYLOAD = {
    "loginEntrance": 2,
    "loginType": 1,
    "machineCode": "148D002006400033",
    "password": "123456",
    "phoneNumber": "13620261124",
}

DEFAULT_CARDS = ["2665467310", "3507076030"]

# 商户兜底行 = 原 2026112301 梁峰美食（单跑时与 Pay5_ramp 完全等价）
DEFAULT_MERCHANTS = [
    {
        "merchantId": "2026112301",
        "machineCode": "148D002006400033",
        "storeId": "01a206edfe607e81acc31201e23cbfd5",
        "storeName": "梁峰美食",
        "foodId": "",
        "foodName": "压测菜0.01",
        "price": "0.01",
        "vipPrice": "0.01",
    },
]


def load_merchants(filepath):
    """每行一套"商户+档口+设备+菜品"参数；字段缺失回退到兜底行同名值。"""
    rows = []
    try:
        with open(filepath, "r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if row and (row.get("merchantId") or "").strip():
                    rows.append(row)
    except Exception as e:
        print(f"[Pay5_multi] 加载商户档口文件失败: {e}")
    return rows


def load_card_numbers(filepath):
    card_numbers = []
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            for line in f:
                card_number = line.strip().strip('"')
                if card_number:
                    card_numbers.append(card_number)
    except Exception as e:
        print(f"[Pay5_multi] 加载卡号文件失败: {e}")
    return card_numbers


merchants = load_merchants("./data/merchant_stores_150.csv") or DEFAULT_MERCHANTS
merchant_iterator = itertools.cycle(merchants)
print(f"[Pay5_multi] 已加载商户档口 {len(merchants)} 个: "
      + ", ".join(f"{m['merchantId']}/{m['storeName']}" for m in merchants))

card_numbers = load_card_numbers("./data/cardnum_150.csv")
if len(card_numbers) < 10:
    print(f"[Pay5_multi] 警告: 卡号仅 {len(card_numbers)} 张（少于 10 张会同卡锁串行，数据失真）")
card_number_iterator = itertools.cycle(card_numbers) if card_numbers else itertools.cycle(DEFAULT_CARDS)

# ---------------- 全局速率与 token 监控 ----------------
TARGET_IPS = 1

_token_guard = {"last_refresh": 0.0}

# ---------------- 请求明细与结果聚合 ----------------
RUN_ID = datetime.now().strftime("%Y%m%d_%H%M%S")
DETAIL_FILE = os.environ.get("PAY5_DETAIL", f"./data/pay5_multi_detail_{RUN_ID}.csv")
_agg = Counter()
_detail_fh = None
_detail_writer = None


def _detail_init():
    global _detail_fh, _detail_writer
    try:
        _detail_fh = open(DETAIL_FILE, "w", newline="", encoding="utf-8-sig")
        _detail_writer = csv.writer(_detail_fh)
        _detail_writer.writerow(["完成时间", "耗时ms", "状态", "errCode", "message",
                                 "卡号", "订单号", "档位IPS", "merchantId", "storeId"])
        print(f"[Pay5_multi] 请求明细将写入: {DETAIL_FILE}")
    except Exception as e:
        print(f"[Pay5_multi] 明细文件创建失败: {e}")


_detail_init()


def _record(cost_ms, status, err_code, message, card, order_code, merchant_id, store_id):
    _agg[f"{status}|{err_code}|{message[:50]}"] += 1
    if _detail_writer:
        _detail_writer.writerow([
            datetime.now().strftime("%H:%M:%S.%f")[:-3],
            cost_ms, status, err_code, message, card, order_code,
            TARGET_IPS, merchant_id, store_id,
        ])


@events.quitting.add_listener
def _print_summary(environment, **kwargs):
    print("\n[Pay5_multi] ===== 结果聚合（状态|errCode|message）=====")
    for key, cnt in _agg.most_common():
        print(f"  {cnt:6d}  {key}")
    print(f"[Pay5_multi] 明细 CSV: {DETAIL_FILE}")
    if _detail_fh:
        _detail_fh.close()


def refresh_token():
    global TOKEN
    now = time.time()
    if now - _token_guard["last_refresh"] < 5:
        return
    _token_guard["last_refresh"] = now
    try:
        resp = requests.post(HOST + "/cashRegister/login", json=LOGIN_PAYLOAD, timeout=10)
        new_token = resp.json()["data"]["token"]
        TOKEN = new_token
        print(f"[Pay5_multi][token监控] token失效，已重登刷新: {new_token}")
    except Exception as e:
        print(f"[Pay5_multi][token监控] 重登失败: {e}")


def ramp_wait(user):
    """等待秒数 = 当前用户数/目标速率，使全局发起速率趋近 TARGET_IPS"""
    ips = max(TARGET_IPS, 1)
    runner = user.environment.runner
    if runner is None:
        return 1.0 / ips
    return max(runner.target_user_count, 1) / ips


class Pay5MultiUser(HttpUser):
    host = HOST
    wait_time = ramp_wait

    @task
    def pay_order(self):
        current_card_number = next(card_number_iterator)
        m = next(merchant_iterator)

        merchant_id = m["merchantId"].strip()
        machine_code = (m.get("machineCode") or "").strip() or LOGIN_PAYLOAD["machineCode"]
        store_id = m["storeId"].strip()
        food_id = (m.get("foodId") or "").strip()
        food_name = m["foodName"]
        price = float(m["price"])
        vip_price = float(m["vipPrice"])

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        goods = {
            "consumptionAmount": vip_price,
            "count": 1,
            "endDateStr": now,
            "foodName": food_name,
            "heat": 0,
            "machineId": machine_code,
            "merchantId": merchant_id,
            "price": price,
            "startDateStr": now,
            "storeId": store_id,
            "valuationType": 1,
            "vipPrice": vip_price,
        }
        if food_id:
            goods["foodId"] = food_id

        payload = {
            "cashAmount": 0,
            "discountAmount": 0,
            "machineCode": machine_code,
            "merchantId": merchant_id,
            "orderAmount": vip_price,
            "orderOriginal": 4,
            "orderTime": now,
            "payAmount": 0,
            "payType": 2,
            "paymentAmount": vip_price,
            "qrCode": current_card_number,
            "reserveCode": "",
            "storeId": store_id,
            "uploadGoodsOneList": [goods],
        }

        headers = {"Token": TOKEN}

        t0 = time.time()
        try:
            with self.client.post(
                "/machine/goodsPayRequest",
                json=payload,
                headers=headers,
                catch_response=True,
                name="支付接口",
                timeout=35,
            ) as response:
                cost_ms = int((time.time() - t0) * 1000)
                self.judge(response, current_card_number, cost_ms, merchant_id, store_id)
        except Exception as e:
            cost_ms = int((time.time() - t0) * 1000)
            _record(cost_ms, "失败", "", f"客户端异常:{type(e).__name__}",
                    current_card_number, "", merchant_id, store_id)
            raise

    def judge(self, response, card, cost_ms, merchant_id, store_id):
        try:
            data = response.json()
            err_code = str(data.get("errCode"))
            message = str(data.get("message") or "")
        except Exception:
            data, err_code = None, ""
            message = f"非JSON响应({response.status_code}): {response.text[:80]}"

        if data and err_code == "0" and message == "调用成功":
            order_code = str((data.get("data") or {}).get("orderCode") or "")
            response.success()
            _record(cost_ms, "成功", err_code, message, card, order_code, merchant_id, store_id)
            return

        auth_error = (
            response.status_code in (401, 403)
            or "登录" in message or "登陆" in message or "token" in message.lower()
        )
        if auth_error:
            refresh_token()
            message = f"token失效(已尝试重登): {message}"
        response.failure(f"支付失败: {message[:120]}")
        _record(cost_ms, "失败", err_code, message, card, "", merchant_id, store_id)


# ---------------- 精细阶梯曲线（与 Pay5_ramp 相同） ----------------
# (hold_s, ips)：1–5 每档 30s，6–100 每档 20s，共 22 档 490s
_STAGE_DEFS = [(30, i) for i in (1, 2, 3, 4, 5)] + \
             [(20, i) for i in (6, 7, 8, 9, 10, 12, 15, 20, 25, 30, 40, 50, 60, 70, 80, 90, 100)]

STAGES = []
_t = 0.0
for _hold, _ips in _STAGE_DEFS:
    _t += _hold
    STAGES.append({
        "duration": _t,
        "ips": _ips,
        "users": min(round(_ips * 40), 2000),
        "spawn_rate": max(2, round(min(_ips * 40, 2000) / 5)),
    })
TOTAL_SECONDS = _t


class StepShape(LoadTestShape):
    """1→100 IPS 精细阶梯；档位切换时打印墙钟时刻便于与服务端日志对齐。
    环境变量 PAY5_SECONDS 可截断总时长（冒烟用）。"""

    def __init__(self):
        super().__init__()
        try:
            self.max_seconds = float(os.environ.get("PAY5_SECONDS", "") or 0)
        except ValueError:
            self.max_seconds = 0
        self._cur_stage = -1

    def tick(self):
        global TARGET_IPS
        run_time = self.get_run_time()
        if self.max_seconds and run_time >= self.max_seconds:
            return None
        for idx, stage in enumerate(STAGES):
            if run_time < stage["duration"]:
                if idx != self._cur_stage:
                    self._cur_stage = idx
                    print(f"[Pay5_multi] {datetime.now():%H:%M:%S} 档{idx+1}/{len(STAGES)} 开始 "
                          f"IPS={stage['ips']} users={stage['users']} spawn={stage['spawn_rate']} "
                          f"(运行秒数≈{run_time:.0f}s)")
                TARGET_IPS = stage["ips"]
                return stage["users"], stage["spawn_rate"]
        return None


if __name__ == '__main__':
    print(f"[Pay5_multi] 共 {len(STAGES)} 档，总时长 {TOTAL_SECONDS:.0f}s")
