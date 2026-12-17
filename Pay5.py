# -*- coding: utf-8 -*-
# Pay5.py —— 150 服务器支付并发压测（数据源独立于 22 环境，勿混用）
# 请求参数取自收银机日志 D:\11\2026-12-16_148D002006400033.log
# 场景：收银机 148D002006400033（梁峰美食/商户2026112301）0.01 元刷卡点餐
# 运行（必须在项目根目录，脚本用相对路径读 ./data）：
#   cd D:\tangzk\apfn_pf
#   locust -f Pay5.py --headless
# 说明：使用 LoadTestShape 时 locust 的 -t 参数不生效，
#   总时长由 RampShape.stages 决定（跑完最后一档自动停止）。
#   需要临时缩短时设环境变量 PAY5_SECONDS，例如冒烟 3 秒：
#   PAY5_SECONDS=3 locust -f Pay5.py --headless
# 并发速率无需 -u 指定，由 RampShape 逐级自动加压（可按需改 stages）
#
# 150 服务器日志交叉定位（压测结果与服务端日志按时间戳对齐）：
#   收银入口  前厅(operating-manage): /ifood-web/ifood-operating-manage/log/ifood-operating-manage-120_<日期>.log
#             （AOP 行带 uri 和 cost=耗时ms，可直接统计接口分布）
#   业务主链  前厅(data-restaurant):  /ifood/data-restaurant/log/data-restaurant-120_<日期>.log
#             （DrPayController.goodsPay；抢账户锁失败报“系统繁忙(key=c:e:lock:user:account:…)”）
#   支付扣款  ups-server:             /logs/ups/error.log、/logs/ups/debug.log
#             （已知异常：“无可交易账户或账户无余额”）
#   数据库：达梦 DM

from locust import HttpUser, LoadTestShape, task, events
import requests
import csv
import itertools
import os
import time
from collections import Counter
from datetime import datetime

"""
模拟大批量点餐支付，针对 150 服务器并发场景：
- 卡号从 ./data/cardnum_150.csv 循环读取（一行一个卡号）
- 菜品从 ./data/store_food_data_150.csv 循环读取，金额取 vipPrice
- 全局速率 TARGET_IPS 随 RampShape 加压阶段自动上调
- token 写死日志值；支付响应出现登录态问题时自动重登刷新并打印告警
"""

# ---------------- 环境与商户信息（取自收银机日志） ----------------
HOST = "http://10.50.11.150:8090"        # 150 服务器，设备端口
MERCHANT_ID = "2026112301"               # 梁峰美食
MACHINE_CODE = "148D002006400033"        # 天波收银机
STORE_ID = "01a206edfe607e81acc31201e23cbfd5"

# 写死 token（日志抓取）。过期后由下方商户账号自动重登刷新
TOKEN = "74292279E69F77D45284B3D4690240E9"
LOGIN_PAYLOAD = {
    "loginEntrance": 2,
    "loginType": 1,
    "machineCode": MACHINE_CODE,
    "password": "123456",
    "phoneNumber": "13620261124",
}

# CSV 缺失时的兜底数据（均为日志中验证可用的值）
DEFAULT_CARDS = ["2665467310", "3507076030"]
DEFAULT_FOOD = {
    "storeId": STORE_ID,
    "storeName": "梁峰美食",
    "foodId": "",                       # 0.01 称重菜在日志请求中不带 foodId
    "foodName": "压测菜0.01",
    "price": "0.01",
    "vipPrice": "0.01",
}


def load_card_numbers(filepath):
    """从CSV文件加载卡号列表"""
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
    """从CSV文件加载档口菜品数据"""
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


# 数据驱动：循环迭代器（只使用 150 环境专用 CSV，不与 22 环境共用）
card_numbers = load_card_numbers("./data/cardnum_150.csv")
card_number_iterator = itertools.cycle(card_numbers) if card_numbers else itertools.cycle(DEFAULT_CARDS)

store_food_data = load_store_food_data("./data/store_food_data_150.csv")
store_food_iterator = itertools.cycle(store_food_data) if store_food_data else itertools.cycle([DEFAULT_FOOD])

print(f"[Pay5] 已加载卡号 {len(card_numbers)} 张，菜品数据 {len(store_food_data)} 条")
if len(card_numbers) < 10:
    print(f"[Pay5][警告] 卡号太少（{len(card_numbers)} 张），并发下同一张卡扣款会锁串行，"
          f"延迟/失败率失真，请往 ./data/cardnum_150.csv 补充卡号（一行一个，不要表头）")

# ---------------- 全局速率与 token 监控 ----------------
TARGET_IPS = 10  # 当前目标总速率，RampShape 逐级上调

_token_guard = {"last_refresh": 0.0}

# ---------------- 请求明细与结果聚合（瓶颈分析用） ----------------
RUN_ID = datetime.now().strftime("%Y%m%d_%H%M%S")
DETAIL_FILE = os.environ.get("PAY5_DETAIL", f"./data/pay5_detail_{RUN_ID}.csv")
_agg = Counter()          # "状态|errCode|message" -> 次数，结束时打印
_detail_fh = None
_detail_writer = None


def _detail_init():
    global _detail_fh, _detail_writer
    try:
        _detail_fh = open(DETAIL_FILE, "w", newline="", encoding="utf-8-sig")
        _detail_writer = csv.writer(_detail_fh)
        _detail_writer.writerow(["完成时间", "耗时ms", "状态", "errCode", "message", "卡号", "订单号"])
        print(f"[Pay5] 请求明细将写入: {DETAIL_FILE}")
    except Exception as e:
        print(f"[Pay5] 明细文件创建失败: {e}")


_detail_init()


def _record(cost_ms, status, err_code, message, card, order_code):
    _agg[f"{status}|{err_code}|{message[:50]}"] += 1
    if _detail_writer:
        _detail_writer.writerow([
            datetime.now().strftime("%H:%M:%S.%f")[:-3],
            cost_ms, status, err_code, message, card, order_code,
        ])


@events.quitting.add_listener
def _print_summary(environment, **kwargs):
    print("\n[Pay5] ===== 结果聚合（状态|errCode|message）=====")
    for key, cnt in _agg.most_common():
        print(f"  {cnt:6d}  {key}")
    print(f"[Pay5] 明细 CSV: {DETAIL_FILE}（完成时间为本地时刻，可与 150 服务端日志对齐）")
    if _detail_fh:
        _detail_fh.close()


def refresh_token():
    """token 失效时重登刷新；全局 5 秒内最多刷一次，避免高并发风暴"""
    global TOKEN
    now = time.time()
    if now - _token_guard["last_refresh"] < 5:
        return
    _token_guard["last_refresh"] = now
    try:
        resp = requests.post(HOST + "/cashRegister/login", json=LOGIN_PAYLOAD, timeout=10)
        new_token = resp.json()["data"]["token"]
        TOKEN = new_token
        print(f"[Pay5][token监控] token失效，已重登刷新: {new_token}")
    except Exception as e:
        print(f"[Pay5][token监控] 重登失败: {e}")


def ramp_wait(user):
    """仿 locust_plugins.constant_total_ips：等待秒数 = 用户数/目标速率，
    使全局请求速率趋近 TARGET_IPS（随加压阶段自动变化）"""
    ips = max(TARGET_IPS, 1)
    runner = user.environment.runner
    if runner is None:  # 单用户调试模式没有 runner
        return 1.0 / ips
    return max(runner.target_user_count, 1) / ips


class Pay5User(HttpUser):
    """模拟收银机刷卡点餐支付"""
    host = HOST
    wait_time = ramp_wait

    @task
    def pay_order(self):
        """发送点餐支付请求（报文结构与日志中 goodsPayRequest 完全一致）"""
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
        if food_id:  # 有真实菜品ID才带上，称重菜留空
            goods["foodId"] = food_id

        payload = {
            "cashAmount": 0,
            "discountAmount": 0,
            "machineCode": MACHINE_CODE,
            "merchantId": MERCHANT_ID,
            "orderAmount": vip_price,
            "orderOriginal": 4,   # 订单来源 4-点餐
            "orderTime": now,
            "payAmount": 0,
            "payType": 2,         # 支付方式 2-刷卡
            "paymentAmount": vip_price,
            "qrCode": current_card_number,  # 卡号，从 cardnum_150.csv 循环读取
            "reserveCode": "",
            "storeId": store_id,
            "uploadGoodsOneList": [goods],
        }

        headers = {"Token": TOKEN}

        t0 = time.time()
        try:
            with self.client.post(
                "/machine/goodsPayRequest",   # 150 环境点餐支付接口
                json=payload,
                headers=headers,
                catch_response=True,
                name="支付接口",
                timeout=35,  # 大于服务端锁等待30s：拿到真实服务端错误而不是本地超时
            ) as response:
                cost_ms = int((time.time() - t0) * 1000)
                self.judge(response, current_card_number, cost_ms)
        except Exception as e:
            # 连接失败/本地超时等：locust 自动记失败，这里补记明细
            cost_ms = int((time.time() - t0) * 1000)
            _record(cost_ms, "失败", "", f"客户端异常:{type(e).__name__}", current_card_number, "")
            raise

    def judge(self, response, card, cost_ms):
        """响应判定 + token 监控 + 明细记录"""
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
            refresh_token()  # 自动重登刷新全局 token（带5秒限频）
            message = f"token失效(已尝试重登): {message}"
        response.failure(f"支付失败: {message[:120]}")
        _record(cost_ms, "失败", err_code, message, card, "")


class RampShape(LoadTestShape):
    """渐进加压曲线：每档 30 秒，用户数与目标速率同步上调，观察 150 服务器各量级下的表现。
    可按需增减档位；跑完最后一档自动停止。
    环境变量 PAY5_SECONDS 可缩短总时长（到点自动停，用于冒烟验证）"""
    stages = [
        {"duration": 30,  "users": 20,  "spawn_rate": 5,  "ips": 20},
        {"duration": 60,  "users": 40,  "spawn_rate": 5,  "ips": 40},
        {"duration": 90,  "users": 60,  "spawn_rate": 5,  "ips": 60},
        {"duration": 120, "users": 100, "spawn_rate": 10, "ips": 100},
        {"duration": 150, "users": 150, "spawn_rate": 10, "ips": 150},
        {"duration": 180, "users": 200, "spawn_rate": 10, "ips": 200},
    ]

    def __init__(self):
        super().__init__()
        try:
            self.max_seconds = float(os.environ.get("PAY5_SECONDS", "") or 0)
        except ValueError:
            self.max_seconds = 0

    def tick(self):
        global TARGET_IPS
        run_time = self.get_run_time()
        if self.max_seconds and run_time >= self.max_seconds:
            return None
        for stage in self.stages:
            if run_time < stage["duration"]:
                TARGET_IPS = stage["ips"]
                return stage["users"], stage["spawn_rate"]
        return None


if __name__ == '__main__':
    # 运行命令: cd D:\tangzk\apfn_pf && locust -f Pay5.py --headless
    # 冒烟验证: PAY5_SECONDS=3 locust -f Pay5.py --headless
    pass
