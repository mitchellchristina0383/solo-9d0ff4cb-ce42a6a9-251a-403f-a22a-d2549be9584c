#!/usr/bin/env python3
"""端到端实测：对运行中的演练服务复现两条关键路径。

1) 写到一半掉电：主库落盘后、从库回执/确认前主库掉电 -> 试写作废，
   迟到回执只能留痕，不能确认；集群停写。
2) 落后副本接管：先制造两笔已确认写入分别落在不同从库，主库掉电后
   持有最后一笔但缺前一笔的副本被拒绝并列出缺失编号；持有全部已确认写入的
   副本接管成功，新主库接收试写。

用法：python3 scripts/e2e_check.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000，仅用标准库。
"""

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PASS = "✅"
FAIL = "❌"
steps = 0


def call(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def get_html(path="/"):
    with urllib.request.urlopen(BASE + path, timeout=8) as resp:
        return resp.read().decode()


def check(name, cond, detail=""):
    global steps
    steps += 1
    if cond:
        print(f"{PASS} {name} {detail}")
    else:
        print(f"{FAIL} {name} {detail}")
        sys.exit(1)


def servers_by_id(state):
    return {s["id"]: s for s in state["servers"]}


print("=" * 68)
print("路径 A：写到一半掉电（主库落盘后、确认前掉电）")
print("=" * 68)

st, body = call("POST", "/api/reset")
check("复位", st == 200)
st, body = call("GET", "/api/state")
check("初始主库 db-1、写入开放",
      body["primary"] == "db-1" and body["writes"]["open"])

st, body = call("POST", "/api/writes", {"value": "balance+1", "replica": "db-2"})
a1 = body["attempt"]
check("A1 试写 #1 提交成功，状态待确认",
      st == 200 and a1["status"] == "pending" and a1["on_primary_disk"])
check("A2 主库落盘但从库尚未落盘",
      a1["on_primary_disk"] and not a1["on_replica_disk"])

st, body = call("POST", "/api/servers/db-1/power-off")
check("A3 主库掉电后写入停止、待确认试写作废",
      st == 200
      and body["state"]["writes"]["stopped"]
      and body["state"]["writes"]["pending"] is None
      and body["state"]["attempts"][0]["status"] == "void",
      f"HTTP {st}")
check("A4 作废原因为主库掉电",
      body["state"]["attempts"][0]["void_reason"] == "primary_power_loss")
check("A5 主库掉电不清空已落盘记录",
      any(r["id"] == 1 for r in servers_by_id(body["state"])["db-1"]["disk"]))

st, body = call("POST", "/api/writes/1/receipt")
check("A6 迟到回执被拒（409/late_receipt）",
      st == 409 and body["code"] == "late_receipt", f"HTTP {st}")
attempt = body["state"]["attempts"][0]
check("A7 迟到回执只留痕，试写仍为已作废、未确认",
      attempt["status"] == "void"
      and attempt["late_receipt_boot"] == 1
      and body["state"]["writes"]["confirmed_ids"] == [])
check("A8 迟到回执确实落到了 db-2 磁盘（记录保留）",
      any(r["id"] == 1 for r in servers_by_id(body["state"])["db-2"]["disk"]))

st, body = call("POST", "/api/writes/pending/confirm")
check("A9 已作废试写不能被确认（409）",
      st == 409 and body["code"] == "no_pending", f"HTTP {st}")

st, body = call("POST", "/api/writes", {"value": "x", "replica": "db-2"})
check("A10 主库掉电后不能提交新试写（409/writes_stopped）",
      st == 409 and body["code"] == "writes_stopped", f"HTTP {st}")

st, body = call("POST", "/api/servers/db-1/power-on")
check("A11 原主库复电后仍然是停写状态",
      st == 200 and body["state"]["writes"]["stopped"])
html = get_html("/")
check("A12 页面显示停写与作废原因",
      "已停写" in html and "主库掉电，试写作废" in html)

print()
print("=" * 68)
print("路径 B：落后副本接管（缺一笔已确认写入，即使持有最后一笔）")
print("=" * 68)

st, body = call("POST", "/api/reset")
check("B1 复位", st == 200)

# 已确认 #1 -> db-2；已确认 #2 -> db-3
st, body = call("POST", "/api/writes", {"value": "first", "replica": "db-2"})
check("B2 试写 #1 提交给 db-2", st == 200 and body["attempt"]["seq"] == 1)
st, body = call("POST", "/api/writes/pending/receipt")
check("B3 #1 模拟 db-2 落盘回执", st == 200 and body["attempt"]["receipt_boot"] == 1)
st, body = call("POST", "/api/writes/pending/confirm")
check("B4 #1 确认写入", st == 200 and body["attempt"]["status"] == "confirmed")

st, body = call("POST", "/api/writes", {"value": "second", "replica": "db-3"})
check("B5 试写 #2 提交给 db-3", st == 200 and body["attempt"]["seq"] == 2)
st, body = call("POST", "/api/writes/pending/receipt")
check("B6 #2 模拟 db-3 落盘回执", st == 200 and body["attempt"]["receipt_boot"] == 1)
st, body = call("POST", "/api/writes/pending/confirm")
check("B7 #2 确认写入", st == 200 and body["attempt"]["status"] == "confirmed")

st, body = call("GET", "/api/state")
sv = servers_by_id(body)
check("B8 db-2 持有 #1、db-3 持有 #2（db-3 持有最后一笔）",
      [r["id"] for r in sv["db-2"]["disk"]] == [1]
      and [r["id"] for r in sv["db-3"]["disk"]] == [2],
      f"db-2={[r['id'] for r in sv['db-2']['disk']]} "
      f"db-3={[r['id'] for r in sv['db-3']['disk']]}")

st, body = call("POST", "/api/servers/db-1/power-off")
check("B9 主库掉电停写", st == 200 and body["state"]["writes"]["stopped"])
check("B10 已确认写入 #1、#2 在掉电后仍计入",
      body["state"]["writes"]["confirmed_ids"] == [1, 2])

st, body = call("POST", "/api/failover", {"candidate": "db-3"})
check("B11 db-3 虽有最后一笔 #2，但缺 #1 -> 拒绝接管（409/missing_writes）",
      st == 409 and body["code"] == "missing_writes", f"HTTP {st}")
missing = body["state"]["failovers"][0]["missing"]
check("B12 拒绝信息列出缺失编号，且只列真正缺的那笔",
      missing == [1] and "#1" in body["error"], f"missing={missing}")
state = body["state"]
check("B13 拒绝后主库不变（仍 db-1）、继续停写",
      state["primary"] == "db-1" and state["writes"]["stopped"])

st, body = call("POST", "/api/failover", {"candidate": "db-2"})
check("B14 db-2 缺最后一笔 #2 -> 同样被拒绝",
      st == 409 and body["code"] == "missing_writes" and "#2" in body["error"])

print()
print("路径 B 结论：两个候选副本各缺一笔，均被拒绝并列出缺失编号，集群保持停写。")
print()
print("=" * 68)
print("路径 C：完整副本接管成功，新主库接收试写")
print("=" * 68)

st, body = call("POST", "/api/reset")
check("C1 复位", st == 200)
for value, replica in (("one", "db-2"), ("two", "db-2")):
    call("POST", "/api/writes", {"value": value, "replica": replica})
    call("POST", "/api/writes/pending/receipt")
    st, body = call("POST", "/api/writes/pending/confirm")
check("C2 db-2 持有全部两笔已确认写入",
      [r["id"] for r in servers_by_id(body["state"])["db-2"]["disk"]] == [1, 2])

st, body = call("POST", "/api/servers/db-1/power-off")
check("C3 主库掉电停写、已确认 #1 #2 保留",
      st == 200 and body["state"]["writes"]["confirmed_ids"] == [1, 2])

st, body = call("POST", "/api/failover", {"candidate": "db-2"})
check("C4 db-2 接管成功",
      st == 200 and body["state"]["primary"] == "db-2"
      and not body["state"]["writes"]["stopped"], f"HTTP {st}")
check("C5 主子纪元递增到 E2", body["state"]["epoch"] == 2)

st, body = call("POST", "/api/writes", {"value": "after-failover", "replica": "db-3"})
check("C6 新主库 db-2 接收试写",
      st == 200 and body["attempt"]["primary"] == "db-2"
      and body["attempt"]["seq"] == 3)
st, body = call("POST", "/api/writes/pending/receipt")
st, body = call("POST", "/api/writes/pending/confirm")
check("C7 新主库下的试写可确认",
      st == 200 and body["attempt"]["status"] == "confirmed"
      and body["state"]["writes"]["confirmed_ids"] == [1, 2, 3])

html = get_html("/")
check("C8 页面显示当前主库为 db-2",
      "当前主库：<b>db-2" in html)
check("C9 页面含接管成功记录与已确认写入",
      "接管成功" in html and "已确认写入" in html)

print()
print("=" * 68)
print("路径 D：从库回执后重启（启动编号变化）导致回执失效")
print("=" * 68)

st, body = call("POST", "/api/reset")
check("D1 复位", st == 200)
st, body = call("POST", "/api/writes", {"value": "bump", "replica": "db-2"})
check("D2 提交试写", st == 200)
st, body = call("POST", "/api/writes/pending/receipt")
check("D3 模拟 db-2 回执（启动编号 #1）",
      st == 200 and body["attempt"]["receipt_boot"] == 1)
st, body = call("POST", "/api/servers/db-2/power-off")
check("D4 db-2 掉电", st == 200)
st, body = call("POST", "/api/servers/db-2/power-on")
check("D5 db-2 复电，启动编号 #2",
      st == 200 and body["state"]["servers"][1]["boot_no"] == 2)
st, body = call("POST", "/api/servers/db-2/ready")
check("D6 db-2 重新就绪", st == 200)
st, body = call("POST", "/api/writes/pending/confirm")
check("D7 重启后旧回执不能确认（409/stale_receipt）",
      st == 409 and body["code"] == "stale_receipt",
      f"HTTP {st} code={body.get('code')}")
check("D8 该试写作废，已确认写入保持为空",
      body["state"]["attempts"][0]["status"] == "void"
      and body["state"]["writes"]["confirmed_ids"] == [])

print(f"\n全部 {steps} 项实测通过 ✅  目标={BASE}")
