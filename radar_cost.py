"""
雷達共用：記錄 Claude 實際用量，換算成美元，寫進每天的健康回報（2027-01-01 加）

1. Claude 每次回覆本來就附上用量，這裡只是記下來加總，不會多呼叫 Claude。
2. 單價存在 model_prices.json，由新聞雷達在發每日健康回報時檢查，滿 7 天才去官網價目表讀一次。
   讀不到或數字不合理就沿用舊單價，並在健康回報註明。
3. 這裡任何一步出錯都只影響花費顯示，不會讓雷達停掉。

各雷達的用量檔（每天一筆，日期是台灣時間，保留 31 天）：
   新聞 usage_news.json、SEC usage_sec.json、早晚報告 usage_report.json；華爾街日報沿用 wsj_state.json 裡的 usage
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone

import requests

TW_TZ = timezone(timedelta(hours=8))
PRICE_URL = "https://platform.claude.com/docs/en/about-claude/pricing.md"
PRICE_FILE = "model_prices.json"
PRICE_CHECK_DAYS = 7        # 幾天看一次官網價目表
KEEP_DAYS = 31              # 用量紀錄保留幾天
AVERAGE_DAYS = 7            # 用最近幾天的平均推算一個月

# 還沒讀過官網時先用這組。單位是美元／每百萬 token：in 輸入、write 寫入快取、read 讀取快取、out 輸出
DEFAULT_PRICES = {
    "claude-sonnet-5-6": {"in": 2.0, "write": 2.5, "read": 0.1, "out": 10.0},
    "claude-sonnet-5-5": {"in": 2.0, "write": 2.5, "read": 0.1, "out": 10.0},
    "claude-haiku-5-5": {"in": 0.1, "write": 0.125, "read": 0.01, "out": 0.5},
    "claude-opus-5-6": {"in": 4.0, "write": 5.0, "read": 0.2, "out": 20.0},
    "claude-opus-5-5": {"in": 4.0, "write": 5.0, "read": 0.2, "out": 20.0},
}
DEFAULT_SEARCH_PRICE = 0.01     # 上網搜尋一次幾美元

# 健康回報合計用：名稱、檔名
ALL_RADARS = [("新聞", "usage_news.json"), ("SEC", "usage_sec.json"),
              ("華爾街日報", "wsj_state.json"), ("早晚報告", "usage_report.json")]

COUNTS = ("calls", "in", "out", "write", "read", "search")
RUN = {}                        # 這一輪到目前為止、還沒存檔的用量：{模型: {calls, in, out, ...}}


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _today():
    return datetime.now(TW_TZ).date()


# ==================== 單價 ====================
def load_prices():
    data = _read_json(PRICE_FILE)
    return {**DEFAULT_PRICES, **(data.get("models") or {})}, float(data.get("search") or DEFAULT_SEARCH_PRICE)


def price_of(model, prices):
    """只認同一個型號（後面可以帶日期，例如 claude-haiku-5-5-20261101），查不到回傳 None，不拿相近的型號湊數"""
    return prices.get(re.sub(r"-(?:\d{8}|latest)$", "", (model or "").strip().lower()))


def parse_price_page(text):
    """從官網價目表抓單價；回傳 (各模型單價, 搜尋單價或 None)。只讀第一張表，後面是批次、快速模式等其他價格"""
    columns, models = None, {}
    for line in text.splitlines():
        if not line.startswith("|"):
            if models:
                break
            columns = None
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells[0].lower() == "model":
            want = {"in": "base input", "write": "5m cache write", "read": "cache hit", "out": "output"}
            columns = {k: next((i for i, c in enumerate(cells) if w in c.lower()), None) for k, w in want.items()}
            if None in columns.values():
                columns = None
            continue
        m = re.match(r"Claude ([A-Z][a-z]+) (\d+(?:\.\d+)?)", cells[0])
        if not columns or not m:
            continue
        row = {}
        for k, i in columns.items():
            p = re.match(r"\$(\d+(?:\.\d+)?)\s*/\s*MTok", cells[i]) if i < len(cells) else None
            if p:
                row[k] = float(p[1])
        name = f"claude-{m[1].lower()}-{m[2].replace('.', '-')}"
        if len(row) == 4 and name not in models:        # 同型號有兩列時（Haiku 依長度分價）用第一列
            models[name] = row
    s = re.search(r"\$(\d+(?:\.\d+)?)(?: USD)? per 1,000 searches", text)
    return models, (float(s[1]) / 1000 if s else None)


def _sane(new, old):
    """數字合理才採用：都大於 0、輸出比輸入貴、讀快取比輸入便宜，而且和舊單價相差不到 5 倍"""
    if min(new.values()) <= 0 or not new["read"] < new["in"] < new["out"]:
        return False
    return not old or all(old[k] / 5 <= new[k] <= old[k] * 5 for k in new)


def refresh_prices(models_in_use):
    """滿 7 天才讀一次官網；回傳要寫進健康回報的說明（沒有事情就是空的）"""
    try:
        data, today = _read_json(PRICE_FILE), _today()
        prices, search_old = load_prices()
        in_use = sorted({m for m in models_in_use if m})
        checked = data.get("checked") or ""
        unknown = [m for m in in_use if not price_of(m, prices)]
        if checked and not unknown and (today - datetime.strptime(checked, "%Y-%m-%d").date()).days < PRICE_CHECK_DAYS:
            return []
        since = f"{checked} 查到的單價" if checked else "程式內建的單價"
        try:
            res = requests.get(PRICE_URL, timeout=20)
            res.raise_for_status()
            found, search_new = parse_price_page(res.content.decode("utf-8"))
        except Exception as e:
            print(f"⚠️ [單價] 讀不到 Claude 官網價目表：{type(e).__name__}", flush=True)
            return [f"Claude 官網價目表讀不到，花費沿用{since}，明天再試"]
        missing = [m for m in in_use if not price_of(m, found)]
        strange = [m for m in in_use if m not in missing and not _sane(price_of(m, found), price_of(m, prices))]
        if not found or missing or strange:
            print(f"⚠️ [單價] 官網價目表看不懂或數字不合理：缺 {missing}、異常 {strange}", flush=True)
            return [f"Claude 官網價目表的內容和預期不同（{'、'.join(missing + strange) or '找不到表格'}），花費沿用{since}，明天再試"]
        notes = []
        for m in in_use:
            old, new = price_of(m, prices), price_of(m, found)
            if old and old != new:
                notes.append(f"💲 {m} 調價：輸入 {old['in']:g} → {new['in']:g}、輸出 {old['out']:g} → {new['out']:g} 美元（每百萬 token）")
        keep = {m: p for m, p in found.items() if _sane(p, prices.get(m))}
        _write_json(PRICE_FILE, {"checked": today.isoformat(), "models": {**(data.get("models") or {}), **keep},
                                 "search": search_new if search_new and search_new < 0.1 else search_old})
        print(f"💲 [單價] 已從 Claude 官網更新，共 {len(keep)} 個模型", flush=True)
        return notes
    except Exception as e:
        print(f"⚠️ [單價] 檢查時出錯（不影響雷達）：{e}", flush=True)
        return []


# ==================== 用量 ====================
def add(model, usage):
    """每次收到 Claude 回覆就記一筆；usage 是回覆裡附的用量"""
    try:
        usage = usage or {}
        r = RUN.setdefault(model, dict.fromkeys(COUNTS, 0))
        r["calls"] += 1
        for k, name in (("in", "input_tokens"), ("out", "output_tokens"),       # 「思考」也算在輸出裡
                        ("write", "cache_creation_input_tokens"), ("read", "cache_read_input_tokens")):
            r[k] += int(usage.get(name) or 0)
        r["search"] += int((usage.get("server_tool_use") or {}).get("web_search_requests") or 0)
    except Exception as e:
        print(f"⚠️ [花費] 用量沒記到（不影響雷達）：{e}", flush=True)


def run_total():
    """這一輪還沒存檔的用量合計，usd 是 None 代表查不到這個模型的單價"""
    prices, search_price = load_prices()
    total = {**dict.fromkeys(COUNTS, 0), "usd": 0.0}
    for model, r in RUN.items():
        for k in COUNTS:
            total[k] += r[k]
        p = price_of(model, prices)
        if p is None:
            total["usd"] = None
        elif total["usd"] is not None:
            total["usd"] += sum(r[k] * p[k] for k in ("in", "out", "write", "read")) / 1_000_000 + r["search"] * search_price
    return total


def merge_run(days):
    """把這一輪的用量累加到今天（台灣時間），然後歸零，所以重複呼叫不會重複算"""
    today = _today().isoformat()
    if not RUN:
        return
    t, d = run_total(), days.setdefault(today, {})
    for k in COUNTS:
        d[k] = d.get(k, 0) + t[k]
    d["usd"] = round(d.get("usd", 0.0) + (t["usd"] or 0.0), 5)
    if t["usd"] is None:
        d["unpriced"] = True
    for k in sorted(days)[:-KEEP_DAYS]:
        del days[k]
    RUN.clear()


def save(path):
    """新聞、SEC、早晚報告用：存進自己的用量檔。沒用到 AI 的日子也記 0，平均才不會算太高"""
    try:
        data = _read_json(path)
        days = data.setdefault("usage", {})
        if not RUN and _today().isoformat() in days:
            return
        days.setdefault(_today().isoformat(), {**dict.fromkeys(COUNTS, 0), "usd": 0.0})
        merge_run(days)
        _write_json(path, data)
    except Exception as e:
        print(f"⚠️ [花費] 用量沒存到（不影響雷達）：{e}", flush=True)


# ==================== 健康回報的文字 ====================
def summary(days):
    """
    回傳 (昨天那筆, 最近每天平均)；還不知道的是 None。
    開始記錄的第一天通常是中途才開始，不完整，所以不拿來算平均。
    """
    if not days:
        return None, None
    yesterday, first = _today() - timedelta(days=1), datetime.strptime(min(days), "%Y-%m-%d").date()
    last = (days.get(yesterday.isoformat()) or {"calls": 0, "usd": 0.0}) if yesterday >= first else None
    start = max(first + timedelta(days=1), yesterday - timedelta(days=AVERAGE_DAYS - 1))
    span = (yesterday - start).days + 1
    if span < 1:
        return last, None
    return last, sum((days.get((start + timedelta(days=i)).isoformat()) or {}).get("usd", 0.0) for i in range(span)) / span


def line(days):
    """一支雷達自己的花費"""
    try:
        last, average = summary(days)
        if last is None:
            return "Claude 花費：剛開始記錄，明天起顯示"
        text = f"Claude 花費：昨天 {last['calls']} 次、約 {last['usd']:.2f} 美元"
        if last.get("unpriced"):
            text += "（有模型查不到單價，實際會更高）"
        return text + (f"；照最近平均，一個月約 {average * 30:.1f} 美元" if average is not None
                       else "（當天中途才開始記錄，數字偏低）")
    except Exception as e:
        return f"Claude 花費：算不出來（{type(e).__name__}）"


def file_line(path):
    return line(_read_json(path).get("usage") or {})


def total_line():
    """四支雷達合計，放在新聞雷達的健康回報"""
    try:
        parts, total, monthly, partial, unpriced = [], 0.0, 0.0, False, False
        for name, path in ALL_RADARS:
            last, average = summary(_read_json(path).get("usage") or {})
            if last is None:
                parts.append(f"{name} 尚無紀錄")
            else:
                parts.append(f"{name} {last['usd']:.2f}")
                total += last["usd"]
                unpriced = unpriced or bool(last.get("unpriced"))
            if average is None:
                partial = True
            else:
                monthly += average * 30
        text = f"💰 四支雷達昨天合計約 {total:.2f} 美元（{'、'.join(parts)}）"
        if unpriced:
            text += "，有模型查不到單價，實際會更高"
        return text + ("；記滿一個完整的日子後會顯示每月估計" if partial else f"；照最近平均，一個月約 {monthly:.0f} 美元")
    except Exception as e:
        return f"💰 四支雷達合計：算不出來（{type(e).__name__}）"
