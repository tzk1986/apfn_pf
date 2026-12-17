# -*- coding: utf-8 -*-
# Pay5_ramp.py —— 150 服务器精细阶梯压测（2026-12-17 轮，独立数据文件，勿与旧轮混用）
# 基于 Pay5.py 报文与判定逻辑，替换为 1→100 IPS 精细阶梯，用于精确定位吞吐拐点。
# 运行（必须在项目根目录）：
#   cd D:\tangzk\apfn_pf
#   locust -f Pay5_ramp.py --headless --csv data/pay5_ramp_20261217 --csv-full-history
# 曲线：1–5 IPS 每档 30s，6–100 IPS 每档 20s，共 22 档 490s，跑完自动停止。
# 用户数 = 目标IPS×40（上限 2000）；wait = users/TARGET_IPS（自适应限流，
#   饱和后实际发起率 = users/(wait+RT)，报告以 locust csv 实测值为准）。

from locust import HttpUser, LoadTestShape, task, events
import requests
import csv
import itertools
import os
import time
from collections import Counter
from datetime import datetime

# ---------------- 环境与商户信息（与 Pay5.py 一致，150 环境） ----------------
HOST = "http://10.50.11.150:8090"
MERCHANT_ID = "2026112301"
MACHINE_CODE = "148D002006400033"
STORE_ID = "01a206edfe607e81acc31201e23cbfd5"

TOKEN = "74292279E69F77D45284B3D4690240E9"
LOGIN_PAYLOAD = {
    "loginEntrance": 2,
    "loginType": 1,
    "machineCode": MACHINE_CODE,
    "password": "123456",
    "phoneNumber": "13620261124",
}

DEFAULT_CARDS = ["2665467310", "3507076030"]
DEFAULT_FOOD = {
    "storeId": STORE_ID,
    "storeName": "梁峰美食",
    "foodId": "",
    "foodName": "压测菜0.01",
    "price": "0.01",
    "vipPrice": "0.01",
}


def load_card_numbers(filepath):
    card_numbers = []
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            for line in f:
                card_number = line.strip().strip('"')
                if card_number:
                    card_numbers.append(card_number)
    except Exception as e:
        print(f"加载卡号文件失败: {e}")
    return card_numbers


def load_store_food_data(filepath):
    store_food_list = []
    try:
        with open(filepath, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row:
                    store_food_list.append(row)
    except Exception as e:
        print(f"加载档口菜品文件失败: {e}")
    return store_food_list


card_numbers = load_card_numbers("./data/cardnum_150.csv")
card_number_iterator = itertools.cycle(card_numbers) if card_numbers else itertools.cycle(DEFAULT_CARDS)

store_food_data = load_store_food_data("./data/store_food_data_150.csv")
store_food_iterator = itertools.cycle(store_food_data) if store_food_data else itertools.cycle([DEFAULT_FOOD])

print(f"[Pay5_ramp] 已加载卡号 {len(card_numbers)} 张，菜品数据 {len(store_food_data)} 条")

# ---------------- 全局速率与 token 监控 ----------------
TARGET_IPS = 1

_token_guard = {"last_refresh": 0.0}

# ---------------- 请求明细与结果聚合 ----------------
RUN_ID = datetime.now().strftime("%Y%m%d_%H%M%S")
DETAIL_FILE = os.environ.get("PAY5_DETAIL", f"./data/pay5_ramp_detail_{RUN_ID}.csv")
_agg = Counter()
_detail_fh = None
_detail_writer = None


def _detail_init():
    global _detail_fh, _detail_writer
    try:
        _detail_fh = open(DETAIL_FILE, "w", newline="", encoding="utf-8-sig")
        _detail_writer = csv.writer(_detail_fh)
        _detail_writer.writerow(["完成时间", "耗时ms", "状态", "errCode", "message", "卡号", "订单号", "档位IPS"])
        print(f"[Pay5_ramp] 请求明细将写入: {DETAIL_FILE}")
    except Exception as e:
        print(f"[Pay5_ramp] 明细文件创建失败: {e}")


_detail_init()


def _record(cost_ms, status, err_code, message, card, order_code):
    _agg[f"{status}|{err_code}|{message[:50]}"] += 1
    if _detail_writer:
        _detail_writer.writerow([
            datetime.now().strftime("%H:%M:%S.%f")[:-3],
            cost_ms, status, err_code, message, card, order_code, TARGET_IPS,
        ])


@events.quitting.add_listener
def _print_summary(environment, **kwargs):
    print("\n[Pay5_ramp] ===== 结果聚合（状态|errCode|message）=====")
    for key, cnt in _agg.most_common():
        print(f"  {cnt:6d}  {key}")
    print(f"[Pay5_ramp] 明细 CSV: {DETAIL_FILE}")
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
        print(f"[Pay5_ramp][token监控] token失效，已重登刷新: {new_token}")
    except Exception as e:
        print(f"[Pay5_ramp][token监控] 重登失败: {e}")


def ramp_wait(user):
    """等待秒数 = 当前用户数/目标速率，使全局发起速率趋近 TARGET_IPS"""
    ips = max(TARGET_IPS, 1)
    runner = user.environment.runner
    if runner is None:
        return 1.0 / ips
    return max(runner.target_user_count, 1) / ips


class Pay5RampUser(HttpUser):
    host = HOST
    wait_time = ramp_wait

    @task
    def pay_order(self):
        current_card_number = next(card_number_iterator)
        current_store_food = next(store_food_iterator)

        store_id = (current_store_food.get("storeId") or "").strip() or STORE_ID
        food_id = (current_store_food.get("foodId") or "").strip()
        food_name = current_store_food["foodName"]
        price = float(current_store_food["price"])
        vip_price = float(current_store_food["vipPrice"])

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        goods = {
            "consumptionAmount": vip_price,
            "count": 1,
            "endDateStr": now,
            "foodName": food_name,
            "heat": 0,
            "machineId": MACHINE_CODE,
            "merchantId": MERCHANT_ID,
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
            "machineCode": MACHINE_CODE,
            "merchantId": MERCHANT_ID,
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
                self.judge(response, current_card_number, cost_ms)
        except Exception as e:
            cost_ms = int((time.time() - t0) * 1000)
            _record(cost_ms, "失败", "", f"客户端异常:{type(e).__name__}", current_card_number, "")
            raise

    def judge(self, response, card, cost_ms):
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
            _record(cost_ms, "成功", err_code, message, card, order_code)
            return

        auth_error = (
            response.status_code in (401, 403)
            or "登录" in message or "登陆" in message or "token" in message.lower()
        )
        if auth_error:
            refresh_token()
            message = f"token失效(已尝试重登): {message}"
        response.failure(f"支付失败: {message[:120]}")
        _record(cost_ms, "失败", err_code, message, card, "")


# ---------------- 精细阶梯曲线 ----------------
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
                    print(f"[Pay5_ramp] {datetime.now():%H:%M:%S} 档{idx+1}/{len(STAGES)} 开始 "
                          f"IPS={stage['ips']} users={stage['users']} spawn={stage['spawn_rate']} "
                          f"(运行秒数≈{run_time:.0f}s)")
                TARGET_IPS = stage["ips"]
                return stage["users"], stage["spawn_rate"]
        return None


if __name__ == '__main__':
    print(f"[Pay5_ramp] 共 {len(STAGES)} 档，总时长 {TOTAL_SECONDS:.0f}s")
