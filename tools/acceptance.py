#!/usr/bin/env python3
"""DJI 4G 远程 SIM 网关 —— 真机 AT 初始化验收脚本。

用途：在树莓派上接好 DJI 4G 模块后一键执行：
  python3 tools/acceptance.py [--port /dev/serial/by-id/xxx] [--report acceptance-report.md]

只做只读查询（ATI / CCID / CSQ / COPS / CREG / CGREG），不发短信、不拨号。
逐条跑 gateway/modem.py 的 INIT_SEQUENCE（含 SIM READY 校验），
每步记录 PASS/FAIL 与原始响应行，最后输出一份可存档的 Markdown 验收报告。

依赖：pyserial（树莓派上 pip install pyserial）
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway.modem import Modem, AtError, AtTimeout  # noqa: E402

# ---- 额外只读检查（INIT_SEQUENCE 之外） ----
EXTRA_CHECKS = [
    ("ATI", 5.0, "模块标识"),
    ("AT+CCID", 5.0, "SIM 卡号"),
    ("AT+CSQ", 5.0, "信号强度"),
    ("AT+COPS?", 10.0, "当前运营商"),
    ("AT+CREG?", 5.0, "电路域注册"),
    ("AT+CGREG?", 5.0, "分组域注册"),
]


def _info_lines(lines: list[str]) -> list[str]:
    """去掉回显与最终码，留下信息行。"""
    return [l for l in lines if l not in ("OK", "ERROR") and not l.startswith(("+CMS ERROR", "+CME ERROR"))]


def assess(cmd: str, lines: list[str]) -> tuple[str, str]:
    """返回 (状态, 摘要)。状态: PASS / FAIL / WARN。"""
    info = _info_lines(lines)
    joined = " ".join(info)
    if cmd == "AT+CSQ":
        m = re.search(r"\+CSQ:\s*(\d+)", joined)
        if not m or m.group(1) == "99":
            return "WARN", "无信号读数"
        rssi = int(m.group(1))
        dbm = -113 + rssi * 2
        level = "强" if rssi >= 16 else "中" if rssi >= 8 else "弱"
        return ("PASS" if rssi >= 8 else "WARN"), f"rssi={rssi}（约 {dbm} dBm），信号{level}"
    if cmd == "AT+CREG?":
        m = re.search(r"\+CREG:\s*\d+,(\d)", joined)
        stat = m.group(1) if m else "?"
        return ("PASS", "已注册（归属网）") if stat == "1" else \
               (("PASS", "已注册（漫游）") if stat == "5" else ("WARN", f"注册状态 stat={stat}"))
    if cmd == "AT+CGREG?":
        m = re.search(r"\+CGREG:\s*\d+,(\d)", joined)
        stat = m.group(1) if m else "?"
        return ("PASS", "已注册") if stat in ("1", "5") else ("WARN", f"注册状态 stat={stat}")
    if cmd == "AT+COPS?":
        m = re.search(r'\+COPS:\s*\d+,\d+,"([^"]+)"', joined)
        return ("PASS", f"运营商：{m.group(1)}") if m else ("WARN", "未读到运营商（可能未注册）")
    if cmd == "AT+CCID":
        m = re.search(r"(\+CCID:\s*)?(\d{15,22})", joined)
        return ("PASS", f"ICCID：{m.group(2)}") if m else ("WARN", "未读到卡号")
    if cmd == "AT+CPIN?":
        return ("PASS", "SIM 就绪") if "READY" in joined else ("FAIL", f"SIM 未就绪：{joined}")
    return "PASS", joined or "OK"


def run_acceptance(port: str | None, baudrate: int) -> dict:
    steps: list[dict] = []
    modem = Modem(port=port, baudrate=baudrate)
    try:
        modem.open()
    except Exception as e:
        return {"port": port or "(自动发现)", "error": f"串口打开失败：{e}", "steps": steps}
    try:
        # 1) 初始化序列（与网关启动时完全一致）
        try:
            info = modem.initialize()
            for cmd, _tmo in Modem.INIT_SEQUENCE:
                lines = info[cmd]
                status, note = assess(cmd, lines)
                steps.append({"cmd": cmd, "group": "初始化", "status": status,
                              "note": note, "raw": lines})
        except (AtError, AtTimeout) as e:
            steps.append({"cmd": "(初始化序列)", "group": "初始化", "status": "FAIL",
                          "note": str(e), "raw": []})
            return {"port": modem._port_name, "steps": steps}
        # 2) 只读硬件检查
        for cmd, tmo, label in EXTRA_CHECKS:
            try:
                lines = modem.execute(cmd, timeout=tmo)
                status, note = assess(cmd, lines)
            except (AtError, AtTimeout) as e:
                status, note, lines = "FAIL", str(e), []
            steps.append({"cmd": cmd, "group": "硬件检查", "status": status,
                          "note": f"{label}：{note}", "raw": lines})
    finally:
        modem.close()
    ok = all(s["status"] == "PASS" for s in steps)
    return {"port": modem._port_name, "steps": steps, "passed": ok}


def render_report(result: dict) -> str:
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    L = [f"# DJI 4G 网关 AT 初始化验收报告", "", f"- 验收时间：{now}",
         f"- 串口：`{result.get('port')}`"]
    if result.get("error"):
        L += ["", f"## 结果：FAIL", "", result["error"]]
        return "\n".join(L) + "\n"
    verdict = "PASS" if result["passed"] else "FAIL"
    L += ["", f"## 结果：{verdict}", ""]
    L += ["| # | 分组 | 命令 | 状态 | 说明 |", "|---|---|---|---|---|"]
    for i, s in enumerate(result["steps"], 1):
        mark = {"PASS": "✅", "WARN": "⚠️", "FAIL": "❌"}.get(s["status"], "?")
        L.append(f"| {i} | {s['group']} | `{s['cmd']}` | {mark} {s['status']} | {s['note']} |")
    L += ["", "## 原始响应", ""]
    for s in result["steps"]:
        L.append(f"### {s['cmd']}")
        L.append("```")
        L.extend(s["raw"] if s["raw"] else ["(无响应)"])
        L.append("```")
        L.append("")
    return "\n".join(L) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="DJI 4G 网关 AT 初始化验收（只读，不发短信不拨号）")
    ap.add_argument("--port", default=None, help="串口路径，缺省按 USB VID:PID 自动发现")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--report", default=None,
                    help="报告输出路径，缺省 acceptance-report-<时间>.md")
    args = ap.parse_args()

    result = run_acceptance(args.port, args.baud)
    report = render_report(result)
    path = args.report or f"acceptance-report-{dt.datetime.now():%Y%m%d-%H%M%S}.md"
    Path(path).write_text(report, encoding="utf-8")
    print(report)
    print(f"报告已保存：{path}")
    return 0 if result.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
