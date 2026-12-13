#!/usr/bin/env python3
"""社區小尖兵 /api/chat 回覆速度測試（DB 題 vs 網路搜尋題）

測試設計
  - DB 組：20 種題型 × 5 次 = 100 次（只需要查 cases / categories 資料表，不花 Tavily 額度）
  - Web 組：20 題 × 1 次 = 20 次（會呼叫 Tavily，省額度所以每題只跑一次）
  - 每次請求都用全新的 thread_id（程式內檢查不重複），避免對話記憶干擾
  - 120 個請求用固定亂數種子排序，Web 題平均散佈在整段測試中
  - 正式計時前先暖機 3 次（用 DB 題，不花 Tavily 額度，結果另外記錄）
  - 測試前後各打 20 次 GET /api/categories 當對照（不經 AI，量網路與伺服器固定開銷）
  - 每次執行自動在腳本目錄下建立「YYYYMMDD_HHMMSS」格式（或自訂）的結果資料夾，將該次測試的所有輸出檔案存於其中
  - 失敗不重試，如實記錄；每筆即時寫入 CSV，支援 Ctrl+C 中斷後以 --resume-dir 續跑

用法
    pip install requests
    python bench_agent.py --limit 3                          # 先小量試跑（建立新時間資料夾，只跑 3 個請求）
    python bench_agent.py                                    # 正式跑完整 120 個請求（自動以日期時間建資料夾）
    python bench_agent.py --resume-dir 20261201_045000       # 指定既有的日期時間資料夾續跑
    python bench_agent.py --summary-only --resume-dir 20261201_045000  # 只針對指定資料夾重新計算統計

輸出結構（預設於腳本所在目錄下的 runs/<YYYYMMDD_HHMMSS>/）
    bench_agent_results.csv    逐筆結果
    bench_agent_replies.jsonl  每筆的完整回覆（可抽查內容、確認有沒有走對專家）
    bench_agent_baseline.csv   /api/categories 對照組
    bench_agent_summary.md     統計摘要
"""
import argparse
import csv
import json
import math
import os
import random
import statistics as st
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import requests

# ----------------------------------------------------------------------------
# 題目（對應目前 DB_Expert 僅開放查詢 cases 與 categories 兩張表的權限設定；q_id 請保持唯一）
# ----------------------------------------------------------------------------
DB_QUESTIONS = [
    ("DB01", "目前總共有幾筆通報案件？"),
    ("DB02", "狀態是 pending 的案件有幾筆？"),
    ("DB03", "各個類別分別有幾筆通報案件？請顯示中文名稱。"),
    ("DB04", "哪個帳號送出的通報案件最多？"),
    ("DB05", "最近一筆通報案件是什麼？請列出描述和地址。"),
    ("DB06", "最早建立的一筆通報案件是什麼時候建立的？"),
    ("DB07", "test1 這個帳號目前有哪些通報案件？"),
    ("DB08", "描述中提到「路燈」的案件有哪些？"),
    ("DB09", "最近 7 天內有幾筆新的通報案件？"),
    ("DB10", "附有圖片的通報案件有幾筆？"),
    ("DB11", "目前總共有幾個不同的帳號曾經送出過通報案件？"),
    ("DB12", "系統有哪些申報類別？請列出中文名稱和顏色代碼。"),
    ("DB13", "目前通報案件在各個處理狀態（status）下分別有幾筆？"),
    ("DB14", "有幾筆通報案件沒有填寫地址（地址為空）？"),
    ("DB15", "test1 這個帳號一共送出幾件通報？分別屬於哪些類別？"),
    ("DB16", "有被駁回的案件嗎？請列出駁回原因。"),
    ("DB17", "已解決（resolved）的案件佔全部案件的比例是多少？"),
    ("DB18", "有送出過通報的帳號之中，平均每個帳號送出幾件通報？"),
    ("DB19", "帳號 nobody999 有哪些通報案件？"),
    ("DB20", "最近大家比較常通報哪一類問題？"),
]

WEB_QUESTIONS = [
    ("WEB01", "路燈壞了要怎麼通報？"),
    ("WEB02", "臺南市路樹倒塌要通報哪個單位？"),
    ("WEB03", "巷口違規停車要怎麼檢舉？"),
    ("WEB04", "家裡附近的水溝阻塞積水，要通報哪裡？"),
    ("WEB05", "發現路面有坑洞，要怎麼申請修補？"),
    ("WEB06", "登革熱的常見症狀有哪些？疑似感染要怎麼處理？"),
    ("WEB07", "怎麼清除家裡的孳生源來預防登革熱？"),
    ("WEB08", "鄰居長期製造噪音，可以向哪個單位檢舉？"),
    ("WEB09", "臺南市有哪些長者可以申請的福利補助？"),
    ("WEB10", "社區環境髒亂、有人堆置廢棄物，要向誰通報？"),
    ("WEB11", "1999 市民熱線可以受理哪些類型的事情？"),
    ("WEB12", "颱風來臨前，社區應該做哪些防颱準備？"),
    ("WEB13", "發現流浪狗在社區亂竄，要通報哪裡？"),
    ("WEB14", "敬老愛心卡要怎麼申請？"),
    ("WEB15", "公園的遊樂設施損壞，要怎麼報修？"),
    ("WEB16", "夏天社區防治病媒蚊，有哪些政府資源可以申請？"),
    ("WEB17", "臺南市最近有哪些社區活動或免費講座？"),
    ("WEB18", "有人亂丟垃圾或廢棄家具，可以怎麼檢舉？"),
    ("WEB19", "低收入戶補助的申請資格和流程是什麼？"),
    ("WEB20", "地震過後房屋出現裂縫，應該找哪個單位檢查？"),
]

# 暖機用的 DB 題（挑單純查 cases / categories、不需要 Tavily 的）
WARMUP_QUESTIONS = [DB_QUESTIONS[0], DB_QUESTIONS[11], DB_QUESTIONS[9]]

FIELDS = ["seq", "group", "q_id", "question", "thread_id", "started_at",
          "http_status", "elapsed_s", "reply_chars", "ok", "error", "reply"]
BASE_FIELDS = ["run_id", "phase", "idx", "http_status", "elapsed_s", "error"]

SCRIPT_DIR = Path(__file__).resolve().parent


# ----------------------------------------------------------------------------
# 工具
# ----------------------------------------------------------------------------
def log(msg=""):
    print(msg, flush=True)


def append_csv(path, fields, row):
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerow(row)


def record(res_path, rep_path, seq, group, q_id, question, thread_id, r):
    """同時寫入逐筆 CSV（含回覆全文）與 JSONL（含回覆全文）；暖機也會記錄"""
    append_csv(res_path, FIELDS, {
        "seq": seq, "group": group, "q_id": q_id, "question": question,
        "thread_id": thread_id, "started_at": r["started_at"],
        "http_status": r["http_status"], "elapsed_s": r["elapsed_s"],
        "reply_chars": r["reply_chars"], "ok": r["ok"], "error": r["error"],
        "reply": r["reply"]})
    with open(rep_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"seq": seq, "group": group, "q_id": q_id, "thread_id": thread_id,
                            "question": question, "elapsed_s": r["elapsed_s"], "ok": r["ok"],
                            "reply": r["reply"], "error": r["error"]},
                           ensure_ascii=False) + "\n")


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def percentile(sorted_vals, p):
    if not sorted_vals:
        return float("nan")
    k = (len(sorted_vals) - 1) * p / 100
    lo = int(math.floor(k))
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


class ThreadIds:
    """產生不重複的 thread_id（跨次執行也會避開 CSV 裡用過的）"""

    def __init__(self, used, run_id=None):
        self.used = set(used)
        self.run_id = run_id or datetime.now().strftime("%Y%m%d%H%M%S")

    def new(self, group, seq):
        while True:
            tid = f"bench_{self.run_id}_{group.lower()}_{seq:03d}_{uuid.uuid4().hex[:8]}"
            if tid not in self.used:
                self.used.add(tid)
                return tid


def build_schedule(db_reps, seed):
    """DB 題每題 db_reps 次、Web 題每題 1 次；固定種子打散，Web 題平均散佈。"""
    rng = random.Random(seed)
    db = [q for q in DB_QUESTIONS for _ in range(db_reps)]
    rng.shuffle(db)
    web = list(WEB_QUESTIONS)
    rng.shuffle(web)
    total = len(db) + len(web)
    web_pos = {int((i + 0.5) * total / len(web)) for i in range(len(web))}
    sched, di, wi = [], 0, 0
    for pos in range(total):
        use_web = (pos in web_pos and wi < len(web)) or di >= len(db)
        if use_web:
            q, g = web[wi], "Web"
            wi += 1
        else:
            q, g = db[di], "DB"
            di += 1
        sched.append({"seq": pos + 1, "group": g, "q_id": q[0], "question": q[1]})
    return sched


def call_chat(session, url, question, thread_id, timeout):
    started = datetime.now().isoformat(timespec="seconds")
    status, reply, err = None, "", ""
    t0 = time.perf_counter()
    try:
        r = session.post(url, json={"message": question, "thread_id": thread_id},
                         timeout=timeout)
        status = r.status_code
        if r.ok:
            try:
                reply = r.json().get("reply", "") or ""
            except ValueError:
                err = "回應不是 JSON: " + r.text[:200].replace("\n", " ")
        else:
            err = r.text[:300].replace("\n", " ")
    except requests.exceptions.RequestException as e:
        err = f"{type(e).__name__}: {e}"[:300]
    elapsed = time.perf_counter() - t0
    if status == 200 and not reply.strip() and not err:
        err = "reply 為空"
    ok = status == 200 and bool(reply.strip())
    return {"started_at": started, "http_status": status if status else "",
            "elapsed_s": round(elapsed, 4), "reply_chars": len(reply),
            "ok": ok, "error": err, "reply": reply}


def run_baseline(session, base_url, n, phase, run_id, path, timeout):
    """GET /api/categories：不經 AI，量網路與伺服器固定開銷"""
    times, fails = [], 0
    for i in range(n):
        t0 = time.perf_counter()
        status, err = "", ""
        try:
            r = session.get(base_url + "/api/categories", timeout=timeout)
            status = r.status_code
            if not r.ok:
                err = r.text[:200].replace("\n", " ")
        except requests.exceptions.RequestException as e:
            err = f"{type(e).__name__}: {e}"[:200]
        dt = time.perf_counter() - t0
        if status == 200:
            times.append(dt)
        else:
            fails += 1
        append_csv(path, BASE_FIELDS, {"run_id": run_id, "phase": phase, "idx": i + 1,
                                       "http_status": status, "elapsed_s": round(dt, 4),
                                       "error": err})
    return times, fails


def resolve_output_dir(output_root: Path, resume_dir: str | None) -> tuple[Path, str]:
    """決定本次測試結果要寫入的資料夾路徑與 run_id。

    - 若未指定 resume_dir：以當下日期時間（YYYYMMDD_HHMMSS）建立新資料夾
    - 若有指定 resume_dir：直接使用該資料夾（可為相對 output_root 的名稱或完整路徑）
    """
    if resume_dir:
        candidate = Path(resume_dir)
        if not candidate.is_absolute() and not candidate.exists():
            candidate = output_root / resume_dir
        out_dir = candidate.resolve()
        run_id = out_dir.name.replace("_", "").replace("-", "")
    else:
        now = datetime.now()
        folder_name = now.strftime("%Y%m%d_%H%M%S")
        run_id = now.strftime("%Y%m%d%H%M%S")
        out_dir = (output_root / folder_name).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir, run_id


def find_latest_run_dir(output_root: Path, prefix: str) -> Path | None:
    """在 output_root 中尋找最近一次含有 <prefix>_results.csv 的結果資料夾。"""
    if not output_root.exists():
        return None
    candidates = [
        d for d in output_root.iterdir()
        if d.is_dir() and (d / f"{prefix}_results.csv").exists()
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda d: d.stat().st_mtime)


# ----------------------------------------------------------------------------
# 統計
# ----------------------------------------------------------------------------
def fmt(x, nd=2):
    return "-" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:.{nd}f}"


def summarize(out_dir: Path, prefix: str):
    rows = read_csv(out_dir / f"{prefix}_results.csv")
    base = read_csv(out_dir / f"{prefix}_baseline.csv")
    lines = [
        "# /api/chat 回覆速度測試摘要",
        "",
        f"- 測試結果資料夾：`{out_dir.name}`",
        "",
    ]

    def num(r, k):
        try:
            return float(r[k])
        except (ValueError, KeyError):
            return None

    data = [r for r in rows if r["group"] in ("DB", "Web")]
    if not data:
        lines.append("目前沒有可統計的正式測試資料。")
        return "\n".join(lines)

    lines += ["## 1. 各組統計（耗時單位：秒；只統計成功的請求）", "",
              "| 組別 | 成功 / 總數 | 成功率 | 平均 | 中位數 | 標準差 | P90 | P95 | 最短 | 最長 | 平均回覆字數 | 平均字/秒 |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    group_times = {}
    for g in ("DB", "Web"):
        gr = [r for r in data if r["group"] == g]
        if not gr:
            continue
        okr = [r for r in gr if r["ok"] == "True"]
        t = sorted(num(r, "elapsed_s") for r in okr)
        group_times[g] = t
        chars = [num(r, "reply_chars") for r in okr]
        cps = [c / num(r, "elapsed_s") for r, c in zip(okr, chars) if num(r, "elapsed_s")]
        lines.append(
            f"| {g} | {len(okr)} / {len(gr)} | {len(okr) / len(gr) * 100:.1f}% "
            f"| {fmt(st.mean(t) if t else None)} | {fmt(st.median(t) if t else None)} "
            f"| {fmt(st.stdev(t) if len(t) > 1 else None)} "
            f"| {fmt(percentile(t, 90))} | {fmt(percentile(t, 95))} "
            f"| {fmt(t[0] if t else None)} | {fmt(t[-1] if t else None)} "
            f"| {fmt(st.mean(chars) if chars else None, 0)} | {fmt(st.mean(cps) if cps else None, 1)} |")
    small = [g for g, t in group_times.items() if len(t) < 30]
    if small:
        lines += ["", f"註：{'、'.join(small)} 組樣本數少於 30，P90 / P95 僅供參考（接近最大值）。"]

    failed = [r for r in data if r["ok"] != "True"]
    if failed:
        lines += ["", "失敗的請求（不計入耗時統計）：", "",
                  "| seq | 組別 | 題號 | HTTP | 耗時 | 錯誤 |", "| --- | --- | --- | --- | --- | --- |"]
        for r in failed:
            lines.append(f"| {r['seq']} | {r['group']} | {r['q_id']} | {r['http_status'] or '-'} "
                         f"| {r['elapsed_s']} | {r['error'][:80]} |")

    if "DB" in group_times and "Web" in group_times and len(group_times["DB"]) >= 3 \
            and len(group_times["Web"]) >= 3:
        lines += ["", "## 2. DB 組 vs Web 組", ""]
        d = st.median(group_times["DB"]) - st.median(group_times["Web"])
        lines.append(f"- 中位數差（DB − Web）：{d:+.2f} 秒")
        try:
            from scipy.stats import mannwhitneyu
            u, p = mannwhitneyu(group_times["DB"], group_times["Web"], alternative="two-sided")
            lines.append(f"- Mann-Whitney U 檢定：U={u:.1f}，p={p:.4g}")
        except ImportError:
            lines.append("- 未安裝 scipy，略過 Mann-Whitney 檢定（pip install scipy 後可用 --summary-only 重算）")
        lines.append("- 提醒：兩組的題目不同、Web 組每題只有 1 次，差異同時包含「題目本身」的影響，"
                     "不能全部歸因於「查資料庫 vs 上網查」。")

    lines += ["", "## 3. 每題統計（只統計成功的請求）", "",
              "| 題號 | 題目 | 成功 / 次數 | 平均 | 最短 | 最長 |", "| --- | --- | --- | --- | --- | --- |"]
    qids = sorted({r["q_id"] for r in data})
    for q in qids:
        qr = [r for r in data if r["q_id"] == q]
        t = [num(r, "elapsed_s") for r in qr if r["ok"] == "True"]
        lines.append(f"| {q} | {qr[0]['question'][:24]} | {len(t)} / {len(qr)} "
                     f"| {fmt(st.mean(t) if t else None)} | {fmt(min(t) if t else None)} "
                     f"| {fmt(max(t) if t else None)} |")

    warm = [r for r in rows if r["group"] == "warmup"]
    if warm:
        lines += ["", "## 4. 暖機（冷啟動參考，不計入上面的統計）", "",
                  "| 題號 | HTTP | 耗時（秒） |", "| --- | --- | --- |"]
        for r in warm:
            lines.append(f"| {r['q_id']} | {r['http_status'] or '-'} | {r['elapsed_s']} |")
        lines.append("")
        lines.append("每次執行腳本的第一筆暖機最可能包含模型冷啟動。")

    if base:
        lines += ["", "## 5. 對照組：GET /api/categories（不經 AI）", "",
                  "| 階段 | 成功 / 總數 | 中位數（秒） | 最短 | 最長 |", "| --- | --- | --- | --- | --- |"]
        for ph in ("before", "after"):
            br = [r for r in base if r["phase"] == ph]
            if not br:
                continue
            t = [num(r, "elapsed_s") for r in br if r["http_status"] == "200"]
            lines.append(f"| {'測試前' if ph == 'before' else '測試後'} | {len(t)} / {len(br)} "
                         f"| {fmt(st.median(t) if t else None, 3)} | {fmt(min(t) if t else None, 3)} "
                         f"| {fmt(max(t) if t else None, 3)} |")
        lines.append("")
        lines.append("對照組的中位數是網路與伺服器的固定開銷；AI 耗時扣掉它，才是 agent 本身的處理時間。")

    return "\n".join(lines)


# ----------------------------------------------------------------------------
# 主程式
# ----------------------------------------------------------------------------
def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="社區小尖兵 /api/chat 回覆速度測試")
    ap.add_argument("--base-url", default="https://cachyos-x8664.tail3babf5.ts.net:8000")
    ap.add_argument("--out-prefix", default="bench_agent", help="輸出檔名前綴（預設 bench_agent）")
    ap.add_argument(
        "--output-root",
        default=str(SCRIPT_DIR / "runs"),
        help="存放各次測試日期時間資料夾的根目錄（預設為腳本目錄下的 runs/）",
    )
    ap.add_argument(
        "--resume-dir",
        default=None,
        help="指定既有的日期時間資料夾名稱或路徑以進行續跑（或搭配 --summary-only 重算該次統計）",
    )
    ap.add_argument("--db-reps", type=int, default=5, help="每個 DB 題的次數（預設 5）")
    ap.add_argument("--seed", type=int, default=42, help="排序用的亂數種子（續跑時必須相同）")
    ap.add_argument("--timeout", type=float, default=180, help="單次請求逾時秒數")
    ap.add_argument("--warmup", type=int, default=3, help="暖機次數（0 = 不暖機）")
    ap.add_argument("--baseline", type=int, default=20, help="對照組 /api/categories 次數（0 = 不測）")
    ap.add_argument("--limit", type=int, default=0, help="本次只跑前 N 個尚未完成的請求（試跑用）")
    ap.add_argument("--sleep", type=float, default=0, help="每個請求之間的間隔秒數")
    ap.add_argument("--insecure", action="store_true", help="不驗證 TLS 憑證")
    ap.add_argument("--summary-only", action="store_true", help="只重新計算統計，不送請求")
    args = ap.parse_args()

    prefix = args.out_prefix
    output_root = Path(args.output_root).resolve()

    if args.summary_only:
        if args.resume_dir:
            out_dir, _ = resolve_output_dir(output_root, args.resume_dir)
        else:
            out_dir = find_latest_run_dir(output_root, prefix)
            if out_dir is None:
                log(f"錯誤：在 {output_root} 找不到任何含有 {prefix}_results.csv 的測試資料夾。")
                log("請用 --resume-dir <資料夾名稱或路徑> 指定要統計的資料夾。")
                sys.exit(1)
        sum_path = out_dir / f"{prefix}_summary.md"
        text = summarize(out_dir, prefix)
        log(text)
        with open(sum_path, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        log(f"\n已寫入 {sum_path}")
        return

    out_dir, run_id = resolve_output_dir(output_root, args.resume_dir)
    res_path = out_dir / f"{prefix}_results.csv"
    rep_path = out_dir / f"{prefix}_replies.jsonl"
    base_path = out_dir / f"{prefix}_baseline.csv"
    sum_path = out_dir / f"{prefix}_summary.md"

    base_url = args.base_url.rstrip("/")
    chat_url = base_url + "/api/chat"
    sched = build_schedule(args.db_reps, args.seed)

    existing = read_csv(res_path)
    if existing and "reply" not in existing[0]:
        log(f"錯誤：{res_path} 是舊版格式（沒有 reply 欄位）。")
        log("請換一個新的資料夾重新開始。")
        sys.exit(1)
    done = {}
    for r in existing:
        if r["group"] in ("DB", "Web"):
            done[int(r["seq"])] = r
    # 續跑一致性檢查：已完成的 seq 對應的題目必須和目前排程相同
    for s in sched:
        r = done.get(s["seq"])
        if r and r["q_id"] != s["q_id"]:
            log(f"錯誤：{res_path} 的第 {s['seq']} 筆是 {r['q_id']}，但目前排程是 {s['q_id']}。")
            log("可能改了 --seed / --db-reps / 題目清單；請不帶 --resume-dir 建立新資料夾重新開始。")
            sys.exit(1)

    ids = ThreadIds((r["thread_id"] for r in existing), run_id=run_id)
    session = requests.Session()
    session.verify = not args.insecure
    if args.insecure:
        try:
            requests.packages.urllib3.disable_warnings()
        except Exception:
            pass

    todo = [s for s in sched if s["seq"] not in done]
    log(f"目標：{base_url}")
    log(f"結果資料夾：{out_dir}")
    log(f"排程：{len(sched)} 個請求（DB {sum(s['group'] == 'DB' for s in sched)}、"
        f"Web {sum(s['group'] == 'Web' for s in sched)}），已完成 {len(done)}，待執行 {len(todo)}")
    if args.limit:
        log(f"--limit {args.limit}：本次最多跑 {args.limit} 個請求")
    if not todo:
        log("所有請求都已完成，直接輸出統計。")

    interrupted = False
    try:
        if args.baseline and todo:
            log(f"\n[對照組-測試前] GET /api/categories × {args.baseline}")
            times, fails = run_baseline(session, base_url, args.baseline, "before",
                                        ids.run_id, base_path, args.timeout)
            if not times:
                log("錯誤：/api/categories 全部失敗，請確認網址、Tailscale 連線與憑證（可試 --insecure）。")
                sys.exit(1)
            log(f"  成功 {len(times)}/{args.baseline}，中位數 {st.median(times) * 1000:.0f} ms")

        if args.warmup and todo:
            log(f"\n[暖機] {args.warmup} 次（不計入統計）")
            for i in range(args.warmup):
                q = WARMUP_QUESTIONS[i % len(WARMUP_QUESTIONS)]
                tid = ids.new("warmup", i + 1)
                r = call_chat(session, chat_url, q[1], tid, args.timeout)
                record(res_path, rep_path, 0, "warmup", q[0], q[1], tid, r)
                log(f"  暖機 {i + 1}/{args.warmup}  {q[0]}  {r['elapsed_s']:.2f} 秒  "
                    f"HTTP {r['http_status'] or '-'}  {'OK' if r['ok'] else '失敗: ' + r['error'][:60]}")

        if todo:
            log("\n[正式測試]")
        run_times, group_ok = [], {"DB": [], "Web": []}
        ran = 0
        for s in todo:
            if args.limit and ran >= args.limit:
                break
            tid = ids.new(s["group"], s["seq"])
            r = call_chat(session, chat_url, s["question"], tid, args.timeout)
            record(res_path, rep_path, s["seq"], s["group"], s["q_id"], s["question"], tid, r)
            ran += 1
            run_times.append(r["elapsed_s"])
            if r["ok"]:
                group_ok[s["group"]].append(r["elapsed_s"])
            remaining = len(todo) - ran
            eta = remaining * st.mean(run_times) / 60
            avg = st.mean(group_ok[s["group"]]) if group_ok[s["group"]] else float("nan")
            status = "OK" if r["ok"] else f"失敗: {r['error'][:50]}"
            log(f"[{s['seq']:>3}/{len(sched)}] {s['group']:<3} {s['q_id']:<5} "
                f"{r['elapsed_s']:>7.2f} 秒  HTTP {r['http_status'] or '-':<3} "
                f"{r['reply_chars']:>4} 字  {status}  | 本組平均 {fmt(avg)} 秒  | 剩約 {eta:.1f} 分")
            if args.sleep:
                time.sleep(args.sleep)

        finished = len(done) + ran >= len(sched)
        if args.baseline and finished and ran:
            log(f"\n[對照組-測試後] GET /api/categories × {args.baseline}")
            times, fails = run_baseline(session, base_url, args.baseline, "after",
                                        ids.run_id, base_path, args.timeout)
            if times:
                log(f"  成功 {len(times)}/{args.baseline}，中位數 {st.median(times) * 1000:.0f} ms")
    except KeyboardInterrupt:
        interrupted = True
        log(f"\n已中斷。已完成的結果都已存於 {out_dir}。")
        log(f"若要從中斷處續跑，請加上參數：--resume-dir {out_dir.name}")

    text = summarize(out_dir, prefix)
    log("\n" + "=" * 60 + "\n" + text)
    with open(sum_path, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    log(f"\n所有結果檔案已儲存於資料夾：{out_dir}")
    log(f"  - {res_path.name}")
    log(f"  - {rep_path.name}")
    log(f"  - {base_path.name}")
    log(f"  - {sum_path.name}")
    if interrupted:
        sys.exit(130)


if __name__ == "__main__":
    main()
