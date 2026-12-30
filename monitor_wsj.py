# -*- coding: utf-8 -*-
"""
華爾街日報頭條雷達（monitor_wsj.py）
================================================
每小時掃一次華爾街日報（WSJ）的免費標題，挑出「會影響大盤或整個產業」的大新聞，
推到 Discord 的「華爾街日報」頻道。

只用免費、公開的資料：
1. 華爾街日報官方 RSS（標題＋一句摘要，不用帳號）
2. Google News 上的華爾街日報標題（比官方 RSS 更即時）
不登入、不抓付費全文。

和新聞雷達（monitor_news.py）分工：
1. 新聞雷達管「清單裡的個股」，這支管「清單外的大事、大盤、產業」。
2. 標題提到你清單或持股的公司時，卡片會打星號；
   但如果新聞雷達已經推過同一件事，這裡就不重推。
3. AI、公司名稱、去重規則直接沿用 monitor_news.py，兩支程式要放在同一個資料夾。

需要的 GitHub Secrets：
1. WSJ_WEBHOOK_URL：「華爾街日報」頻道的 Discord webhook（必填）
2. ANTHROPIC_API_KEY / OPENAI_API_KEY：和新聞雷達共用，不用另外設定
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import requests

import monitor_news as mn

TW_TZ = mn.TW_TZ
UTC_TZ = mn.UTC_TZ

# ==================== 環境變數與檔案 ====================
WSJ_WEBHOOK_URL = (os.environ.get("WSJ_WEBHOOK_URL") or "").strip()
LOG_FILE = "sent_wsj_log.txt"       # 每則看過的標題與結果（推了、不推、重複）
STATE_FILE = "wsj_state.json"       # 等待中的星號新聞、上次警報時間、每日回報日期

# 這支用的 Claude 模型（2026-12-22 使用者指定改用 Sonnet 5.6、思考「中」）：
#   "claude-sonnet-5-6"  目前使用。輸入 2、輸出 10 美元／百萬 token；不能關「思考」，思考也算輸出費用，會比 5.5 貴一些
#   "claude-sonnet-5-5"  單價一樣、可以關思考，每月約 5 到 7 美元
#   "claude-haiku-5-5"   最便宜，輸入 0.1、輸出 0.5，每月約 0.5 美元，判斷力比 Sonnet 差一些
# 也可以在 GitHub Secrets 新增 WSJ_CLAUDE_MODEL 來覆蓋，不必改檔案；只影響這支，不影響新聞雷達
mn.CLAUDE_MODEL = (os.environ.get("WSJ_CLAUDE_MODEL") or "").strip() or "claude-sonnet-5-6"


# 不能關思考的模型（Sonnet 5.6）用哪一檔思考：low 最省、medium 中（2026-12-22 使用者指定）、high 想最多也最貴
THINKING_EFFORT = {"output_config": {"effort": "medium"}}


def thinking_settings(model):
    """
    控制「思考」的寫法每個模型不同，回傳要放進請求的設定：
    Sonnet 5.6 不能關思考（硬要關會被退件），改用 THINKING_EFFORT 指定的檔位；Sonnet 5.5 用 between_tools 關掉；其他用 disabled 關掉
    """
    if "sonnet-5-6" in model:
        return dict(THINKING_EFFORT)
    if "sonnet-5-5" in model:
        return {"thinking": {"type": "between_tools"}}
    return {"thinking": {"type": "disabled"}}

# ==================== 可調整參數 ====================
WINDOW_HOURS = 8                # 只看最近幾小時內發布的標題（每小時跑一次，留緩衝給 GitHub 排程延遲）
FIRST_RUN_HOURS = 2             # 第一次執行（還沒有紀錄檔）只看最近幾小時，避免一開始洗版
LOG_KEEP_DAYS = 45              # 看過的標題記幾天。2026-12-31 從 7 天改 45 天：WSJ 和 Google 會把一兩週前的舊文章標成「剛發布」，
                                # 只記 7 天的話，第 8 天就認不出是舊聞、會再推一次（12 月查到 25 張這種卡）
JUNK_KEEP_DAYS = 7              # 程式直接略過的標題只記 7 天就好（再出現一樣會被略過），避免紀錄檔太大
SEED_FILE = "wsj_seen_seed.txt" # 2026-12 被舊設定刪掉的舊紀錄，補回來用；45 天後自動失效，檔案可以刪
SIMILAR_DAYS = 14               # 和最近幾天推過的標題幾乎一樣（只改一兩個字）就不再推
SIMILAR_RATIO = 0.7             # 「幾乎一樣」的標準：兩個標題的重點字有七成以上相同
RECENT_PUSHED_HOURS = 72        # 給 AI 對照的已推標題，往回看幾小時（原本 24）
MIN_SCORE = 4                   # AI 重要性 1 到 5 分，幾分以上才推（一般新聞）
MIN_SCORE_HOLDING = 3           # 標題「直接寫出持股公司名稱」時，幾分以上就推（只是 AI 聯想到持股不算）
MAX_CARDS_PER_RUN = 6           # 單輪最多推幾張卡；超過的併成一張「其他重要標題」清單
STAR_WAIT_MINUTES = 75          # 提到清單公司的新聞，先等新聞雷達跑過一輪，再決定要不要推（避免兩邊重複）
AI_BATCH_SIZE = 25              # 一次送幾則標題給 AI（整批判讀比一則一則便宜很多）
RECENT_PUSHED_FOR_AI = 40       # 給 AI 對照的「最近已推過」標題數，用來判斷是不是同一件事
HEARTBEAT_HOUR_TW = 6           # 每天台灣時間幾點後的第一次執行，推一則灰色健康回報
ALERT_GAP_HOURS = 6             # 異常警報最快每幾小時發一次
SHOW_DIRECTION_DOT = mn.SHOW_DIRECTION_DOT
COPY_BLOCK_FOR_RESEARCH = mn.COPY_BLOCK_FOR_RESEARCH   # 提到清單公司時附【事件影響】，可貼到研究專案

# 華爾街日報官方免費 RSS（2025 年 1 月後的新網址，結尾不要加 .xml）
WSJ_FEEDS = {
    "市場": "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain",
    "商業": "https://feeds.content.dowjones.io/public/rss/WSJcomUSBusiness",
    "科技": "https://feeds.content.dowjones.io/public/rss/RSSWSJD",
    "經濟": "https://feeds.content.dowjones.io/public/rss/socialeconomyfeed",
    "國際": "https://feeds.content.dowjones.io/public/rss/RSSWorldNews",
    # 2026-12-01 使用者要求加回：房市可能影響建商、銀行；生活版有消費趨勢
    "房地產": "https://feeds.content.dowjones.io/public/rss/latestnewsrealestate",
    "生活": "https://feeds.content.dowjones.io/public/rss/RSSLifestyle",
}
# Google News 每次最多回 100 則，所以按版面分開查（整個 wsj.com 一天就超過 100 則）
GOOGLE_SECTIONS = {
    "商業": "wsj.com/business",
    "金融市場": "wsj.com/finance",
    "科技": "wsj.com/tech",
    "經濟": "wsj.com/economy",
    "政治": "wsj.com/politics",
    "國際": "wsj.com/world",
    "健康醫藥": "wsj.com/health",
    "房地產": "wsj.com/real-estate",
    "生活": "wsj.com/lifestyle",
}
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}

# ==================== 不用問 AI 就能丟掉的標題 ====================
# 評論、每日行情整理、電子報、版面首頁、藝文運動
JUNK_TITLE_PATTERNS = [
    r"^opinion\s*\|",
    r"\|\s*opinion\b",
    r"\broundup:\s*market talk\b",
    r"\|\s*(?:markets\s+[ap]\.m\.|(?:the 10-point|what'?s news|tech news briefing|minute briefing|wsj podcasts?|careers & leadership)\b)",
    r"^(?:the morning risk report|daily briefing)\s*:",
    r"\blatest news and analysis\b",
    r"^(?:photos?|video|quiz|crossword|puzzle|podcast)\b",
    r"\b(?:crossword|sudoku|word game)\b",
    r"\b\d+\s+(?:best|books|movies|shows|gifts)\b",
    r"\bbest (?:movies|tv shows|books|gifts|restaurants|wines?)\b",
]
# 每日行情描述：「股市／期貨／油價／金價／殖利率／匯率 漲跌」，標題沒有戰爭、制裁、關稅這類真正的原因字眼就略過
MARKET_MOVE_RE = (
    r"^(?:u\.s\.\s+|asian\s+|european\s+|global\s+|china\s+|japan(?:ese)?\s+)?"
    r"(?:stocks?|stock\s+futures|futures|shares|dow|s&p\s*500|nasdaq|markets?|oil(?:\s+futures)?|oil\s+prices|crude|brent|gold(?:\s+futures)?|"
    r"silver|copper|natural[\s-]gas(?:\s+futures)?|treasury\s+yields?|treasurys?|bond\s+yields?|yields?|gilt\s+yields?|"
    r"dollar|u\.s\.\s+dollar|euro|yen|sterling|pound|bitcoin|cryptos?|grains?|wheat|corn|soybeans?)\b"
    r"[^|]{0,40}?\b(?:rise|rises|rose|fall|falls|fell|gain|gains|slip|slips|edge|edges|climb|climbs|drop|drops|"
    r"settle|settles|extend|extends|hold|holds|pare|pares|mixed|steady|higher|lower|jump|jumps|decline|declines|"
    r"rally|rallies|retreat|retreats|advance|advances|rebound|rebounds|narrow|narrows|wobble|wobbles)\b"
)
MARKET_MOVE_OVERRIDE = (
    r"\b(?:war|attack|attacks|strike|strikes|sanction|sanctions|tariff|tariffs|ban|bans|embargo|invasion|crash|"
    r"plunge|plunges|record|emergency|default|shutdown|downgrade|halt|halts|collapse|panic|selloff|sell-off|rout)\b"
)


def is_market_move(title):
    t = title.lower()
    return re.search(MARKET_MOVE_RE, t) is not None and re.search(MARKET_MOVE_OVERRIDE, t) is None


# 房地產（/real-estate/）、生活（/lifestyle/）2026-12-01 使用者要求加回，交給 AI 篩
JUNK_URL_PARTS = ["/opinion/", "/arts-culture/", "/style/", "/sports/",
                  "/personal-finance/", "/buyside/", "/puzzles/", "/livecoverage/"]


def is_newsletter(summary):
    """電子報：摘要用「Plus, …」開頭，把好幾件不相干的事湊在一起。裡面每件事都另有正式報導，所以整則略過"""
    return re.match(r"^plus\s*[,:]", (summary or "").strip().lower()) is not None


def is_junk(title, url, summary=""):
    t = title.lower()
    if is_newsletter(summary):
        return True
    if any(re.search(p, t) for p in JUNK_TITLE_PATTERNS):
        return True
    if any(part in (url or "").lower() for part in JUNK_URL_PARTS):
        return True
    if is_market_move(title):
        return True
    # 版面首頁（例如「Media」「C-Suite」「Business」）只有一兩個字
    if len(re.findall(r"[A-Za-z0-9’']+", title)) <= 2:
        return True
    return False


# ==================== 小工具 ====================
def clean_title(raw):
    """拿掉 Google 標題尾巴的「 - WSJ」，彎引號換成直引號"""
    t = (raw or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    t = re.sub(r"\s+-\s+(?:WSJ|The Wall Street Journal|Wall Street Journal)\s*$", "", t.strip())
    return " ".join(t.split())


def fingerprint(title):
    t = re.sub(r"^exclusive\s*\|\s*", "", title.lower())
    t = re.sub(r"[^\w\s]", "", t)
    return hashlib.md5(" ".join(t.split()).encode("utf-8")).hexdigest()


SIMILAR_STOPWORDS = set("a an the and or but of in on at to for from by with as after before over into amid its it is are be was were "
                        "will has have that this than their his her says say said new more us".split())


def key_words(title):
    """標題的重點字（去掉 the、of、says 這類虛字和複數 s），用來比兩個標題像不像"""
    t = re.sub(r"^exclusive\s*\|\s*", "", title.lower()).replace("u.s.", "us").replace("'s", "")
    words = {w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w
             for w in re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", t)}
    return words - SIMILAR_STOPWORDS


def similar_pushed(title, log_rows, now):
    """最近 SIMILAR_DAYS 天推過幾乎一樣的標題就回傳那個標題。數字不同（例如出價提高、漲跌幅不同）視為新進展，不擋"""
    a = key_words(title)
    if len(a) < 4:
        return ""
    numbers = {w for w in a if w[0].isdigit()}
    for r in reversed(log_rows):
        if r["status"] not in ("SENT", "LIST") or now - r["time"] > timedelta(days=SIMILAR_DAYS):
            continue
        b = key_words(r["title"])
        if len(a & b) / len(a | b) >= SIMILAR_RATIO and numbers == {w for w in b if w[0].isdigit()}:
            return r["title"]
    return ""


def parse_time(raw):
    return mn.parse_pub_time(raw or "")


def tw_time_str(dt):
    return dt.astimezone(TW_TZ).strftime("%Y-%m-%d %H:%M")


def safe_field(text):
    return str(text or "").replace("|||", " ").replace("\n", " ").strip()


# ==================== 抓標題 ====================
def fetch_xml(url):
    """回傳 RSS 的 item 清單；失敗回傳 None（和「真的沒有新標題」分開）"""
    for attempt in range(3):
        try:
            res = requests.get(url, headers=UA, timeout=20)
            if res.status_code == 429 or res.status_code >= 500:
                time.sleep(6 * (attempt + 1))
                continue
            if res.status_code != 200 or not res.content:
                return None
            channel = ET.fromstring(res.content).find("channel")
            if channel is None:
                return None
            return channel.findall("item")
        except Exception:
            time.sleep(2)
    return None


def collect_items():
    """
    從官方 RSS 和 Google News 收集標題，同一則（標題相同）合併成一筆。
    回傳 (標題 dict, 失敗的來源清單, 來源總數)
    """
    items, failed = {}, []

    def add(title, url, pub, summary, section, src):
        title = clean_title(title)
        if not title:
            return
        fp = fingerprint(title)
        old = items.get(fp)
        if old is None:
            items[fp] = {"fp": fp, "title": title, "url": url, "time": pub, "summary": summary,
                         "section": section, "src": src,
                         "exclusive": bool(re.match(r"^exclusive\s*\|", title, re.I))}
            return
        # 官方 RSS 有摘要和 wsj.com 原始連結，優先用它的
        if summary and not old["summary"]:
            old["summary"] = summary
        if src == "官方" and old["src"] != "官方":
            old["url"], old["src"] = url, "官方"
        if pub < old["time"]:
            old["time"] = pub

    for section, url in WSJ_FEEDS.items():
        rows = fetch_xml(url)
        if rows is None:
            failed.append(f"官方RSS-{section}")
            continue
        for it in rows:
            desc = re.sub(r"<[^>]+>", " ", it.findtext("description") or "")
            add(it.findtext("title"), it.findtext("link") or "", parse_time(it.findtext("pubDate")),
                " ".join(desc.split())[:300], section, "官方")
        time.sleep(0.5)

    for section, site in GOOGLE_SECTIONS.items():
        q = urllib.parse.quote(f"site:{site} when:1d")
        url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
        rows = fetch_xml(url)
        if rows is None:
            failed.append(f"Google-{section}")
            continue
        for it in rows:
            src_name = (it.findtext("source") or "").lower()
            if src_name and "wsj" not in src_name and "wall street journal" not in src_name:
                continue
            add(it.findtext("title"), it.findtext("link") or "", parse_time(it.findtext("pubDate")),
                "", section, "Google")
        time.sleep(1.0)

    return items, failed, len(WSJ_FEEDS) + len(GOOGLE_SECTIONS)


# ==================== 紀錄檔 ====================
# 一行一筆：時間|||狀態|||指紋|||分數|||代號|||英文標題|||中文標題
# 狀態：SENT 已推、LIST 併在清單卡推出、PASS 不夠重要、JUNK 程式直接略過、DUP 和已推過的重複、NEWSDUP 新聞雷達已推過
def load_log():
    rows = read_log_file(LOG_FILE)
    if rows:    # 第一次執行（沒有紀錄檔）時不補，維持「只看最近 2 小時」的判斷
        known = {r["fp"] for r in rows}
        cutoff = datetime.now(UTC_TZ) - timedelta(days=LOG_KEEP_DAYS)
        rows = [r for r in read_log_file(SEED_FILE) if r["fp"] not in known and r["time"] >= cutoff] + rows
    return rows


def read_log_file(path):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            p = line.rstrip("\n").split("|||")
            if len(p) < 6:
                continue
            try:
                t = datetime.fromisoformat(p[0])
            except Exception:
                continue
            rows.append({"time": t, "status": p[1], "fp": p[2], "score": p[3], "tickers": p[4],
                         "title": p[5], "zh": p[6] if len(p) > 6 else ""})
    return rows


def write_log(rows):
    now = datetime.now(UTC_TZ)
    tmp = LOG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            if now - r["time"] > timedelta(days=JUNK_KEEP_DAYS if r["status"] == "JUNK" else LOG_KEEP_DAYS):
                continue
            f.write("|||".join([r["time"].isoformat(timespec="seconds"), r["status"], r["fp"],
                                str(r.get("score", "")), safe_field(r.get("tickers", "")),
                                safe_field(r["title"]), safe_field(r.get("zh", ""))]) + "\n")
    os.replace(tmp, LOG_FILE)


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


# ==================== 清單公司 ====================
def tracked_tickers():
    watch = mn.read_code_list("tickers.txt") if os.path.exists("tickers.txt") else []
    holdings = mn.load_holdings()
    tickers = holdings + [t for t in watch if t not in mn.HOLDINGS]
    mn.ALL_TICKERS[:] = tickers
    mn.load_auto_profiles()
    return tickers


def names_in_title(title, tickers):
    """
    標題提到哪些清單公司。只用「不分大小寫」的正式名稱（例如 Nvidia、Micron），
    不用代號、也不用 Arm／Coherent 這種普通英文字的名稱：
    華爾街日報標題每個字首都大寫，普通字很容易誤認。這類公司交給 AI 判斷。
    """
    found = []
    for t in tickers:
        text = title
        for ex in mn.ENTITY_EXCLUDE_PHRASES.get(t, []):
            text = re.sub(re.escape(ex), " ", text, flags=re.IGNORECASE)
        names, _ = mn.get_names(t)
        if any(len(n) >= 3 and mn.contains_phrase(text, n) for n in names):
            found.append(t)
    return found


def news_radar_already_sent(ticker, title, news_history):
    """新聞雷達最近 72 小時已經用這檔推過同一件事（或一模一樣的標題）"""
    if mn.is_duplicate_news(ticker, title, news_history):
        return True
    key = " ".join(re.sub(r"[^\w\s]", "", title.lower()).split())
    cutoff = datetime.now(UTC_TZ) - timedelta(hours=mn.DEDUP_WINDOW_HOURS)
    return any(h["status"] == "SENT" and h["time"] >= cutoff and
               " ".join(re.sub(r"[^\w\s]", "", h["title"].lower()).split()) == key
               for h in news_history)


# ==================== AI 判讀 ====================
# 2026-12-31 改版：參考使用者找 ChatGPT、Gemini 審稿的意見，加上「先問有沒有新事實」這一關，拿掉只看金額給分、
# 獨家加分；清單外的大公司不另外設限（使用者決定），一樣看有沒有達到分數
WSJ_SYSTEM_PROMPT = """你是一位嚴謹的美股買方策略分析師，替一位台灣散戶從華爾街日報標題中挑出真正重要的新聞。
只根據提供的標題與摘要判斷，絕不編造細節，只輸出 JSON。目標是一天大約 4 則：寧可少而重要，但真正的大事不能漏。

【使用者關注】
美股大盤、總經與央行、重大政策、地緣政治；產業以半導體、AI 基礎建設、光通訊、電力能源、關鍵礦物、太空國防、資安、雲端軟體、醫療為主。

【第一步：有沒有新事實】
先問自己「這則新增了什麼具體事實」：正式決定、官方數據、公司正式宣布、實際發生的攻擊／停工／違約／判決，
或調查報導首度揭露的具體內幕（例如官員曾擱置某項管制、公司透過哪些企業出貨），才算新事實。
沒有新事實的一律 1 到 2 分，主題是 AI、晶片、聯準會或關注的公司也一樣：
(a) 分析、評論、展望、年度回顧、統計整理、人物故事、投資人情緒、「面臨挑戰／值得檢視／出現警訊」這類文章。
(b) 各國股市、債市、匯率、油價、金價的每日漲跌，以及會議或數據公布前的觀望。但標題或摘要同時寫出新的決策、
    軍事行動或供應中斷時，改用那件事來評分。
「獨家」只是報導形式，不加分。

【第二步：有新事實的，依影響力評 3 到 5 分】
5 分：已經發生，而且會撼動大盤或整個產業。例如聯準會或主要央行的重大決策或意外訊號、重大關稅／出口管制／制裁通過或生效、
      美國直接出兵、北約與俄羅斯直接交火、能源設施或主要航道中斷、重大戰爭停火或簽署和平協議、
      大型科技公司的重大事件（執行長去留、重大調查、拆分）、主要股價指數單日漲跌 3% 以上或熔斷、油價單日漲跌 5% 以上。
4 分：對某個產業或某家大公司有實質影響：
      政策有具體動作（正式提案、審議、啟動調查、列入或移出黑名單），或總統對審議中、待簽署的重大法案改變態度；
      首度揭露的政府內幕，內容直接關係重大管制或監管的走向（例如國安單位已擬好打擊晶片走私的備忘錄、
      官員不顧警告擱置對中晶片管制、主管機關遲遲不把某些公司列入黑名單）；主要央行或台灣央行升降息；
      通膨、就業等重要數據明顯偏離預期或創多年新高新低；
      供應鏈實際變化（晶片、能源、礦物、電力、AI 資料中心的停工、缺口、重大投資）、大規模資安攻擊；
      戰事擴及新的國家，或航道、空域開始受限；
      大公司的重大新事實，不限產業：財報或財測大幅偏離預期、執行長異動、足以影響獲利的和解／罰款／判決、
      重要新藥核准或關鍵試驗結果、信用評等調降、涉及刑事起訴；
      會改變產業競爭、或對美國上市公司影響重大的併購。金額只是參考，不能只因為金額大就給 4 分以上；
      和美股關聯低的海外併購（例如歐洲當地電信、銀行整併）最高 3 分。
3 分：有新事實但影響有限。例如一般公司新聞、例行經濟數據、中小型併購、還在洽談的交易、併購途中的加價／拒絕／表態支持（距離首次宣布再久也一樣）、戰事零星傷亡、
      官員或議員的喊話、重申立場、反對或擔憂（沒有具體動作）。

【其他規則】
1. dup：和「最近已推過」的標題（包含標示「新聞雷達已推」的）是同一件事就填 true。以下都算同一件事：換個說法或角度、
   官員重複表態、各方反應、事件後股匯油價的一般反應、併購途中的加價／拒絕／磋商／表態支持。
   只有結果落地、逆轉或明顯擴大才填 false：法案通過或簽署、正式開戰或停火、交易首次宣布／定案／破局、供應實際中斷、
   停工改為無限期、開始起訴。即使是新進展，也要重新評分，不能沿用上一則的分數。
   這次送來的標題彼此是同一件事時，只留資訊最完整的一則，其他 dup 填 true。
2. 標題在講的上市公司，填進 tickers（美股代號，例如 NVDA、TSLA）；只填標題主角，不要填「可能受影響」的公司。不確定代號就不要填。
3. 只輸出 3 分以上的標題，2 分以下不用輸出（程式會當作不重要）。
   3 分的只要填 id、src、score、dup、zh、tickers，其他欄位省略；但標題前面有 ★ 的（使用者持股）3 分也要填完整。
4. direction 只能是利多、利空、留意，先決定「對誰」再判斷方向：
   (a) tickers 有填公司時，direction 是對「這家公司股價」的方向（例如輝達被調查 → 利空）。
   (b) tickers 沒填的總經、政策、地緣政治、市場新聞，direction 是對「整個美股大盤」的方向
       （例如升息預期升溫 → 利空；通膨降溫 → 利多）。
   (c) 對某些產業是好消息、對大盤或其他產業是壞消息（例如油價大漲：能源股受惠，但大盤、航空、通膨承壓），
       標題裡的公司一家受惠一家受害，或好壞還不確定，一律填「留意」。不要因為某個產業受惠就填利多。
5. zh 是自然的繁體中文標題，必須和該則英文標題講同一件事；標題已寫的主角、動作、對象不能換掉，「考慮、可能、預計」不能寫成已經完成。
   why 用一句白話繁體中文說明為什麼重要（40 字內）；
   impact 寫可能受影響的產業或美股代號（40 字內）；有人受惠、有人受害時要兩邊都寫，
   格式像「受惠：能源股；承壓：航空、大盤」。
   zh、why、impact 不要加上標題和摘要沒寫的程度或比較，例如只寫「新補貼」時，不能說成「加碼」或「擴大」。
6. category 只能是：總經、政策、地緣政治、產業、公司、併購、市場。

【輸出格式】
{"items": [{"id": 編號, "src": "照抄該則英文標題開頭 6 個英文單字", "score": 分數, "dup": false, "category": "產業", "direction": "利空",
            "zh": "中文標題", "why": "為什麼重要", "impact": "受影響產業或代號", "tickers": ["NVDA"]}]}
src 用來核對編號，一定要和 id 是同一則。沒有 3 分以上的標題時輸出 {"items": []}"""


WSJ_CLAUDE_MAX_TOKENS = 4096    # 一批 25 則標題的回覆上限（只輸出 3 分以上的，通常一兩千就夠）
WSJ_THINKING_MAX_TOKENS = 16000 # 模型會思考時的回覆上限（思考也算在裡面；只是上限，用多少算多少）
WSJ_CLAUDE_TIMEOUT = 90         # 等 Claude 回覆最多幾秒
WSJ_THINKING_TIMEOUT = 180      # 模型會思考時多等一點


# 每百萬 token 的美元單價（輸入, 輸出），用來算健康回報裡的花費；官方調價時改這裡
MODEL_PRICES = {"claude-sonnet-5": (2.0, 10.0), "claude-haiku-5-5": (0.1, 0.5), "claude-opus-5-": (4.0, 20.0)}
RUN_USAGE = {"calls": 0, "in": 0, "out": 0}     # 這一輪實際用了多少 Claude


def add_usage(usage):
    RUN_USAGE["calls"] += 1
    RUN_USAGE["in"] += int(usage.get("input_tokens") or 0)
    RUN_USAGE["out"] += int(usage.get("output_tokens") or 0)     # 「思考」也算在輸出裡


def usage_cost(u):
    """換算成美元；不認得的模型回傳 None"""
    for name, (pin, pout) in MODEL_PRICES.items():
        if mn.CLAUDE_MODEL.startswith(name):
            return (u["in"] * pin + u["out"] * pout) / 1_000_000
    return None


def save_usage(state, now):
    """把這一輪的用量累加到當天（台灣時間），保留 31 天"""
    if not RUN_USAGE["calls"]:
        return
    days = state.setdefault("usage", {})
    d = days.setdefault(now.astimezone(TW_TZ).strftime("%Y-%m-%d"), {"calls": 0, "in": 0, "out": 0, "usd": 0.0})
    for k in ("calls", "in", "out"):
        d[k] += RUN_USAGE[k]
    d["usd"] = round(d.get("usd", 0.0) + (usage_cost(RUN_USAGE) or 0.0), 5)
    for k in sorted(days)[:-31]:
        del days[k]


def usage_line(state, now):
    """健康回報用：昨天實際花費，和照最近幾個完整日換算的每月花費"""
    today = now.astimezone(TW_TZ).strftime("%Y-%m-%d")
    full = {k: v for k, v in state.get("usage", {}).items() if k < today}
    if not full:
        return "Claude 花費：剛開始記錄，明天起顯示"
    last = max(full)
    recent = [full[k]["usd"] for k in sorted(full)[-7:]]
    return (f"Claude 花費：{last[5:]} 判讀 {full[last]['calls']} 次、約 {full[last]['usd']:.2f} 美元；"
            f"照最近 {len(recent)} 天平均，一個月約 {sum(recent) / len(recent) * 30:.1f} 美元")


def wsj_claude_json(system_text, user_text):
    """
    這支自己的 Claude 呼叫（2026-12-01 加）。
    新聞雷達共用的呼叫沒有關掉「思考」，Haiku 5.5 預設會先思考，把 1024 的回覆額度用光、
    一個字都沒回（第一次上線的「Claude 回覆格式不對」就是這個）。這裡關掉思考、放寬回覆上限、
    不帶 temperature（Haiku 5.5、Sonnet 5.5、5.6 都不收）。
    Sonnet 5.6 不能關思考：一開始就用指定的檔位思考、給更多額度和等待時間。其他不能關思考的模型，第一次被退件後自動改成同樣做法。
    失敗回傳 None，交給 OpenAI 備援。
    """
    st = mn.CLAUDE_STATE
    if not mn.ANTHROPIC_API_KEY:
        st["fatal"] = st["last_error"] = "沒有設定 ANTHROPIC_API_KEY"
        return None
    if st["fatal"]:
        return None
    settings = thinking_settings(mn.CLAUDE_MODEL)
    can_turn_off = "thinking" in settings
    timeout = WSJ_CLAUDE_TIMEOUT if can_turn_off else WSJ_THINKING_TIMEOUT
    payload = {
        "model": mn.CLAUDE_MODEL,
        "max_tokens": WSJ_CLAUDE_MAX_TOKENS if can_turn_off else WSJ_THINKING_MAX_TOKENS,
        **settings,
        "system": system_text,   # 一小時才跑一次，暫存（cache）早就過期，用了反而多付 25% 的寫入費
        "messages": [{"role": "user", "content": user_text + "\n\n（請只輸出一個 JSON 物件，不要加任何說明文字或程式碼框。）"}],
    }
    headers = {"x-api-key": mn.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    tries = 0
    while tries < 3:
        tries += 1
        try:
            res = requests.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload, timeout=timeout)
            try:
                data = res.json()
            except Exception:
                data = {}
            if res.status_code != 200 or data.get("type") == "error":
                err = data.get("error", {}) if isinstance(data, dict) else {}
                lower = str(err.get("message", "") if isinstance(err, dict) else err).lower()
                # 這個模型不能關思考：改成讓它思考，回覆上限加大，不算一次失敗
                if res.status_code == 400 and "thinking" in lower and "thinking" in payload:
                    payload.pop("thinking")
                    payload.update(THINKING_EFFORT)
                    payload["max_tokens"] = WSJ_THINKING_MAX_TOKENS
                    timeout = WSJ_THINKING_TIMEOUT
                    tries -= 1
                    print(f"      ℹ️ [Claude {mn.CLAUDE_MODEL} 不能關思考] 改成允許思考後重試", flush=True)
                    continue
                reason, fatal = mn.explain_claude_error(res.status_code, data, res.text)
                st["last_error"] = reason
                if fatal:
                    st["fatal"] = reason
                    print(f"      🛑 [Claude] {reason}", flush=True)
                    return None
                print(f"      ⚠️ [Claude] {reason}，稍後重試", flush=True)
                time.sleep(3 * tries)
                continue
            add_usage(data.get("usage") or {})
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
            m = re.search(r"\{[\s\S]*\}", text)
            if m:
                return m.group(0)
            stop = data.get("stop_reason")
            st["last_error"] = f"Claude 沒有回 JSON（結束原因 {stop}）：{text[:60]}"
            print(f"      ⚠️ [Claude 沒有回 JSON] 結束原因 {stop}；{text[:100]}", flush=True)
            if stop == "max_tokens" and payload["max_tokens"] < WSJ_THINKING_MAX_TOKENS:
                payload["max_tokens"] = WSJ_THINKING_MAX_TOKENS
        except Exception as e:
            st["last_error"] = f"連不上 Claude 或逾時：{str(e)[:100]}"
            print(f"      ⚠️ [Claude 呼叫異常] {e}", flush=True)
            time.sleep(2)
    return None


def wsj_ai_json(system_text, user_text):
    """先用 Claude（能關思考就關，不能關就用指定檔位），失敗再用新聞雷達的 OpenAI 備援"""
    if mn.ANTHROPIC_API_KEY and not mn.CLAUDE_STATE["fatal"]:
        content = wsj_claude_json(system_text, user_text)
        if content is not None:
            mn.AI_USAGE["claude"] += 1
            return content
        if mn.OPENAI_API_KEY:
            print(f"      ↪️ [改用 OpenAI 備援 {mn.OPENAI_MODEL}]", flush=True)
    content = mn.openai_chat_json([{"role": "system", "content": system_text},
                                   {"role": "user", "content": user_text}], temperature=0.1)
    if content is not None:
        mn.AI_USAGE["openai"] += 1
    return content


def match_source(src, idx, batch):
    """
    核對 AI 回覆的編號和標題是不是同一則，回傳正確的編號；對不上任何一則回傳 0（丟掉，不推錯的內容）。
    2026-12-21 發生過：AI 把 OpenAI 新聞的說明填到紐約亞馬遜法案的編號上，推出中英文不同事件的卡片。
    """
    norm = lambda t: " ".join(re.findall(r"[a-z0-9]+", re.sub(r"^exclusive\s*\|\s*", "", (t or "").lower())))
    key = norm(clean_title(str(src or "").lstrip("★ ")))
    if not key or "exclusive".startswith(key):          # 只抄到「Exclusive」這個開頭，等於沒附標題
        return idx if 1 <= idx <= len(batch) else 0     # AI 沒附標題時照舊相信編號
    if 1 <= idx <= len(batch) and norm(batch[idx - 1]["title"]).startswith(key):
        return idx
    hits = [i for i, it in enumerate(batch, start=1) if norm(it["title"]).startswith(key)]
    if len(hits) == 1:
        return hits[0]
    # 標題抄得不完全一樣（少字、改字）：和原編號有一半以上的字相同就接受
    if 1 <= idx <= len(batch):
        a, b = set(key.split()), set(norm(batch[idx - 1]["title"]).split())
        if len(a & b) / len(a) >= 0.5:
            return idx
    return 0


def ai_judge(batch, recent_pushed):
    """整批送 AI。回傳 {id: 結果}；AI 失敗回傳 None（這批不寫紀錄，下一輪重試）"""
    lines = []
    for i, it in enumerate(batch, start=1):
        # 「Exclusive |」不加分，也會讓 AI 抄標題時只抄到這個字，送出前拿掉
        line = f"{i}. {'★ ' if it.get('holding') else ''}{re.sub(r'^Exclusive *[|] *', '', it['title'], flags=re.I)}"
        if it["summary"]:
            line += f"\n   摘要：{it['summary'][:200]}"
        lines.append(line)
    recent = "\n".join(f"- {t}" for t in recent_pushed) or "（無）"
    user = (f"【最近已推過的標題】\n{recent}\n\n"
            f"【這次要判讀的華爾街日報標題，共 {len(batch)} 則】\n" + "\n".join(lines))
    content = wsj_ai_json(WSJ_SYSTEM_PROMPT, user)
    if content is None:
        return None
    try:
        data = json.loads(content)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", content or "")
        try:
            data = json.loads(m.group(0)) if m else None
        except Exception:
            data = None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        print(f"   ⚠️ AI 回覆看不懂：{str(content)[:150]}", flush=True)
        return None
    out = {}
    for r in data["items"]:
        try:
            idx = int(r.get("id"))
            score = int(r.get("score"))
        except Exception:
            continue
        right = match_source(r.get("src"), idx, batch)
        if right != idx:
            print(f"   ⚠️ AI 編號和標題對不上（編號 {idx}、標題「{str(r.get('src'))[:60]}」），"
                  + (f"改對到第 {right} 則" if right else "這筆丟掉"), flush=True)
        if right and not (right != idx and right in out):
            r["score"] = max(1, min(5, score))
            out[right] = r
    return out


# ==================== Discord ====================
CATEGORY_ICON = {"總經": "🏦", "政策": "🏛️", "地緣政治": "🌍", "產業": "🏭", "公司": "🏢", "併購": "🤝", "市場": "📈"}


def post(payload):
    if not WSJ_WEBHOOK_URL:
        print("   ❌ 沒有設定 WSJ_WEBHOOK_URL（GitHub Secret）", flush=True)
        return False
    for _ in range(4):
        try:
            res = requests.post(WSJ_WEBHOOK_URL, json=payload, timeout=15)
            if res.status_code == 429:
                try:
                    wait = float(res.json().get("retry_after", 2))
                except Exception:
                    wait = 2.0
                time.sleep(min(wait + 0.5, 30))
                continue
            if 200 <= res.status_code < 300:
                return True
            print(f"   ❌ Discord 發送失敗 HTTP {res.status_code}", flush=True)
            time.sleep(2)
        except Exception as e:
            print(f"   ❌ Discord 連線異常 {e}", flush=True)
            time.sleep(2)
    return False


def star_text(tickers):
    hold = [t for t in tickers if t in mn.HOLDINGS]
    watch = [t for t in tickers if t not in mn.HOLDINGS]
    parts = []
    if hold:
        parts.append("★ 持股 " + "、".join(hold))
    if watch:
        parts.append("☆ 清單 " + "、".join(watch))
    return "｜".join(parts)


def build_card(it):
    r = it["ai"]
    word = mn.normalize_direction(r.get("direction"), "留意")
    emoji, color = mn.DIRECTION_STYLE[word]
    category = r.get("category") or "市場"
    icon = CATEGORY_ICON.get(category, "📰")
    zh = (r.get("zh") or "").strip() or it["title"]
    star = star_text(it["tracked"])
    head = f"{emoji} {word}｜{icon} {category}" + ("｜🔎 獨家" if it["exclusive"] else "")
    score = int(r.get("score", 0))
    fields = [
        {"name": "💡 為什麼重要", "value": (r.get("why") or "（AI 沒有說明）")[:1000], "inline": False},
        {"name": "🎯 可能影響", "value": (r.get("impact") or "—")[:1000], "inline": False},
    ]
    if star:
        fields.append({"name": "📌 你的清單", "value": star[:1000], "inline": False})
    fields += [
        {"name": "⭐ 重要性", "value": "★" * score + "☆" * (5 - score), "inline": True},
        {"name": "📅 發布 (台灣)", "value": f"`{tw_time_str(it['time'])}`", "inline": True},
        {"name": "🗂️ 版面", "value": it["section"], "inline": True},
    ]
    desc = it["title"]
    if it["summary"]:
        desc += f"\n> {it['summary'][:300]}"
    embed = {
        "author": {"name": head[:256]},
        "title": zh[:256],
        "url": it["url"],
        "color": color,
        "description": desc[:1500],
        "fields": fields,
        "footer": {"text": f"WSJ 頭條雷達 • 只有標題與摘要，全文需訂閱 • 推播 {datetime.now(TW_TZ).strftime('%m-%d %H:%M')}"},
    }
    if SHOW_DIRECTION_DOT:
        embed["thumbnail"] = {"url": mn.DOT_BASE + mn.DIRECTION_DOT[word]}
    payload = {"username": "WSJ Headline Radar", "embeds": [embed]}
    # 提到清單公司時附【事件影響】，整段複製貼到該股研究專案
    if COPY_BLOCK_FOR_RESEARCH and it["tracked"]:
        payload["content"] = mn.research_copy_block([
            "代號：" + "、".join(t + ("（持股）" if t in mn.HOLDINGS else "") for t in it["tracked"]),
            f"種類：新聞・華爾街日報{category}",
            f"方向：{word}（推播初判）",
            f"時間：{tw_time_str(it['time'])}（台灣）",
            "來源：The Wall Street Journal",
            f"標題：{it['title'][:300]}",
            f"中文：{zh[:200]}" if zh != it["title"] else "",
        ])
    return payload


def build_list_card(rest):
    lines = []
    for it in rest:
        r = it["ai"]
        word = mn.normalize_direction(r.get("direction"), "留意")
        star = " " + star_text(it["tracked"]) if it["tracked"] else ""
        zh = (r.get("zh") or it["title"])[:120]
        lines.append(f"{mn.DIRECTION_STYLE[word][0]} [{zh}]({it['url']}){star}")
    return {"username": "WSJ Headline Radar", "embeds": [{
        "title": f"📰 其他重要標題（本輪超過 {MAX_CARDS_PER_RUN} 張卡的部分）",
        "color": 0x34495E,
        "description": "\n".join(lines)[:3900],
        "footer": {"text": "WSJ 頭條雷達"},
    }]}


def send_health(state, log_rows, failed, total_sources, alert_reason=""):
    since = datetime.now(UTC_TZ) - timedelta(hours=24)
    recent = [r for r in log_rows if r["time"] >= since]
    count = {s: sum(1 for r in recent if r["status"] == s) for s in
             ("SENT", "LIST", "PASS", "JUNK", "DUP", "NEWSDUP")}
    lines = [
        f"過去 24 小時看過的新標題：{len(recent)} 則",
        f"推成卡片：{count['SENT']} 則；併在清單卡：{count['LIST']} 則",
        f"AI 判定不夠重要：{count['PASS']} 則；程式直接略過（評論、藝文運動、行情整理）：{count['JUNK']} 則",
        f"和已推過的重複：{count['DUP']} 則；新聞雷達已推過：{count['NEWSDUP']} 則",
        f"本輪來源：{total_sources - len(failed)}/{total_sources} 個正常" + (f"（失敗：{'、'.join(failed)}）" if failed else ""),
        f"AI 判讀由誰完成（本輪）：Claude（{mn.CLAUDE_MODEL}）{mn.AI_USAGE['claude']} 次，"
        f"備援 OpenAI（{mn.OPENAI_MODEL}）{mn.AI_USAGE['openai']} 次",
        usage_line(state, datetime.now(UTC_TZ)),
    ]
    if alert_reason:
        title, color = "🚨 華爾街日報雷達異常", 0xC0392B
        lines.insert(0, f"原因：{alert_reason}")
        lines.append(f"這則警報最快每 {ALERT_GAP_HOURS} 小時重發一次。沒判讀到的標題會在恢復後補判（只補最近 {WINDOW_HOURS} 小時）。")
    else:
        title, color = "✅ 華爾街日報雷達每日健康回報", 0x7F8C8D
    return post({"username": "WSJ Headline Radar", "embeds": [{
        "title": title, "color": color, "description": "\n".join(lines),
        "footer": {"text": f"WSJ 頭條雷達 • {datetime.now(TW_TZ).strftime('%Y-%m-%d %H:%M')}"}}]})


# ==================== 主流程 ====================
def main():
    now = datetime.now(UTC_TZ)
    print("==========================================", flush=True)
    print(f"🕒 台灣時間 {datetime.now(TW_TZ).strftime('%Y-%m-%d %H:%M:%S')}，華爾街日報頭條雷達開始", flush=True)
    if not WSJ_WEBHOOK_URL:
        print("❌ 沒有設定 WSJ_WEBHOOK_URL，請到 GitHub Secrets 新增「華爾街日報」頻道的 webhook", flush=True)
        return

    tickers = tracked_tickers()
    log_rows = load_log()
    first_run = not log_rows
    seen = {r["fp"] for r in log_rows}
    state = load_state()
    pending = state.get("pending", [])        # 提到清單公司、正在等新聞雷達先跑的新聞
    pending_fps = {p["fp"] for p in pending}
    news_history, _ = mn.load_history()       # 新聞雷達的推播紀錄（sent_news_log.txt）

    items, failed, total_sources = collect_items()
    print(f"📥 收到 {len(items)} 則不重複的華爾街日報標題；來源失敗 {len(failed)}/{total_sources}", flush=True)

    window = FIRST_RUN_HOURS if first_run else WINDOW_HOURS
    cutoff = now - timedelta(hours=window)
    fresh = [it for it in items.values()
             if it["fp"] not in seen and it["fp"] not in pending_fps and cutoff <= it["time"] <= now + timedelta(hours=1)]
    fresh.sort(key=lambda x: x["time"])
    print(f"🆕 最近 {window} 小時內的新標題：{len(fresh)} 則" + ("（第一次執行，只看最近 2 小時）" if first_run else ""), flush=True)

    def record(it, status, score="", zh=""):
        log_rows.append({"time": now, "status": status, "fp": it["fp"], "score": score,
                         "tickers": ",".join(it.get("tracked", [])), "title": it["title"], "zh": zh})
        seen.add(it["fp"])

    # 1. 程式先丟掉明顯不相關的
    to_ai = []
    for it in fresh:
        if is_junk(it["title"], it["url"], it["summary"]):
            it["tracked"] = []
            record(it, "JUNK")
        else:
            to_ai.append(it)
    print(f"🧹 程式直接略過 {len(fresh) - len(to_ai)} 則（評論、藝文運動、每日行情漲跌、版面首頁），送 AI {len(to_ai)} 則", flush=True)

    # 2. AI 整批評分
    recent_pushed = [r["title"] for r in sorted(log_rows, key=lambda r: r["time"], reverse=True)
                     if r["status"] in ("SENT", "LIST") and r["time"] >= now - timedelta(hours=RECENT_PUSHED_HOURS)]
    # 正在等新聞雷達的星號新聞也算「準備要推」，一起對照
    recent_pushed = [p["title"] for p in pending] + recent_pushed
    queued = [{"status": "SENT", "time": now, "title": p["title"]} for p in pending]
    candidates, ai_failed = [], False
    for start in range(0, len(to_ai), AI_BATCH_SIZE):
        batch = to_ai[start:start + AI_BATCH_SIZE]
        for it in batch:
            it["holding"] = any(t in mn.HOLDINGS for t in names_in_title(it["title"], tickers))
        # 標題提到清單公司時，把新聞雷達最近推過的同公司標題也給 AI 對照，同一件事就不重推
        radar_titles = []
        for t in sorted({t for it in batch for t in names_in_title(it["title"], tickers)}):
            radar_titles += [f"（新聞雷達已推 {t}）{x}" for x in mn.recent_sent_titles(t, news_history)[:4]]
        result = ai_judge(batch, recent_pushed[:RECENT_PUSHED_FOR_AI] + radar_titles[:20])
        if result is None:
            ai_failed = True
            print(f"   🛑 AI 判讀失敗，這批 {len(batch)} 則下一輪重試", flush=True)
            break
        for i, it in enumerate(batch, start=1):
            r = result.get(i)
            ai_tickers = [str(x).upper().strip() for x in (r or {}).get("tickers", []) if isinstance(x, str)]
            ai_tickers = [mn.TICKER_CANONICAL.get(x, x) for x in ai_tickers]
            it["tracked"] = sorted(set(names_in_title(it["title"], tickers)) |
                                   {x for x in ai_tickers if x in tickers},
                                   key=lambda x: (x not in mn.HOLDINGS, x))
            if not r:
                record(it, "PASS", "1-2")
                continue
            it["ai"] = r
            score = r["score"]
            # 持股放寬到 3 分，只限標題真的寫出持股公司；AI 從內容聯想到的照一般標準
            need = MIN_SCORE_HOLDING if it["holding"] else MIN_SCORE
            zh = r.get("zh", "")
            twin = "" if r.get("dup") else similar_pushed(it["title"], log_rows + queued, now)
            if twin:
                print(f"   ↩️ 和推過的標題幾乎一樣：{it['title'][:80]}", flush=True)
            if r.get("dup") or twin:
                record(it, "DUP", score, zh)
            elif score < need:
                record(it, "PASS", score, zh)
            else:
                candidates.append(it)
                queued.append({"status": "SENT", "time": now, "title": it["title"]})
                recent_pushed.insert(0, it["title"])   # 同一輪後面的批次也能對照

    # 3. 提到清單公司的：先等新聞雷達跑過，再看它有沒有推過
    ready = []
    for it in candidates:
        if it["tracked"]:
            pending.append({"fp": it["fp"], "title": it["title"], "url": it["url"], "time": it["time"].isoformat(),
                            "summary": it["summary"], "section": it["section"], "exclusive": it["exclusive"],
                            "tracked": it["tracked"], "ai": it["ai"]})
        else:
            ready.append(it)
    still_wait = []
    for p in pending:
        it = dict(p)
        it["time"] = datetime.fromisoformat(p["time"])
        if now - it["time"] < timedelta(minutes=STAR_WAIT_MINUTES):
            still_wait.append(p)
            continue
        dup_with = [t for t in it["tracked"] if news_radar_already_sent(t, it["title"], news_history)]
        if dup_with:
            print(f"   ↩️ 新聞雷達已推過（{'、'.join(dup_with)}）：{it['title'][:80]}", flush=True)
            record(it, "NEWSDUP", it["ai"].get("score", ""), it["ai"].get("zh", ""))
        else:
            ready.append(it)
    print(f"⏳ 提到清單公司、等新聞雷達先跑的：{len(still_wait)} 則", flush=True)

    # 4. 推播：分數高的先推，超過上限的併成一張清單卡
    ready.sort(key=lambda x: (-int(x["ai"].get("score", 0)), x["time"]))
    cards, rest = ready[:MAX_CARDS_PER_RUN], ready[MAX_CARDS_PER_RUN:]
    pushed = 0
    for it in sorted(cards, key=lambda x: x["time"]):
        if post(build_card(it)):
            pushed += 1
            record(it, "SENT", it["ai"]["score"], it["ai"].get("zh", ""))
            print(f"   ✅ [{it['ai']['score']} 分] {it['title'][:90]}", flush=True)
        else:
            print(f"   ❌ 推播失敗，下一輪重試：{it['title'][:80]}", flush=True)
        time.sleep(1.2)
    if rest and post(build_list_card(rest)):
        for it in rest:
            record(it, "LIST", it["ai"]["score"], it["ai"].get("zh", ""))
        print(f"   📋 另 {len(rest)} 則併成清單卡", flush=True)

    # 5. 健康回報與警報
    save_usage(state, now)
    alert = ""
    if len(failed) == total_sources:
        alert = "所有來源都抓不到（華爾街日報 RSS 和 Google News 都失敗）"
    elif ai_failed:
        alert = "AI 判讀失敗：" + (mn.CLAUDE_STATE["fatal"] or mn.CLAUDE_STATE["last_error"] or "Claude 不明") + \
                "；" + (mn.AI_STATE["fatal"] or mn.AI_STATE["last_error"] or "OpenAI 不明")
    today_tw = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    if alert:
        last = state.get("last_alert", "")
        try:
            gap_ok = not last or now - datetime.fromisoformat(last) >= timedelta(hours=ALERT_GAP_HOURS)
        except Exception:
            gap_ok = True
        print(f"🚨 {alert}", flush=True)
        if gap_ok and send_health(state, log_rows, failed, total_sources, alert):
            state["last_alert"] = now.isoformat(timespec="seconds")
    elif state.get("heartbeat") != today_tw and datetime.now(TW_TZ).hour >= HEARTBEAT_HOUR_TW:
        if send_health(state, log_rows, failed, total_sources):
            state["heartbeat"] = today_tw

    state["pending"] = still_wait
    write_log(log_rows)
    save_state(state)
    print(f"🏁 本輪推了 {pushed} 張卡" + (f"＋清單卡 {len(rest)} 則" if rest else ""), flush=True)
    print("==========================================", flush=True)


# ==================== 試跑（不推播、不寫紀錄） ====================
def replay(windows):
    """
    改完評分標準後用來試跑：拿紀錄檔裡最近幾天「當時 3 分以上」的標題，照時間順序重新給 AI 判讀，
    windows 是 [(幾天前開始, 幾天前結束)]，例如 [(14, 0)] 是最近 14 天。只把結果印在執行紀錄裡，不推 Discord、不改任何檔案。紀錄檔沒有存摘要，所以只看標題，會比實際上線少一點資訊。
    """
    tickers = tracked_tickers()
    now, days = datetime.now(UTC_TZ), sum(a - b for a, b in windows)
    rows = sorted((r for r in load_log() if r["score"] in ("3", "4", "5")
                   and any(now - timedelta(days=a) <= r["time"] <= now - timedelta(days=b) for a, b in windows)), key=lambda r: r["time"])
    print(f"🧪 試跑 {windows}（幾天前到幾天前）共 {days} 天、當時 3 分以上的標題 {len(rows)} 則（不推播、不寫紀錄）", flush=True)
    pushed, total = [], 0
    for start in range(0, len(rows), AI_BATCH_SIZE):
        batch = [{"title": r["title"], "summary": "", "row": r,
                  "holding": any(t in mn.HOLDINGS for t in names_in_title(r["title"], tickers))} for r in rows[start:start + AI_BATCH_SIZE]]
        first = batch[0]["row"]["time"]
        recent = [t for when, t in reversed(pushed) if when >= first - timedelta(hours=RECENT_PUSHED_HOURS)]
        result = ai_judge(batch, recent[:RECENT_PUSHED_FOR_AI])
        if result is None:
            print("🛑 AI 判讀失敗，試跑中止", flush=True)
            return
        for i, it in enumerate(batch, start=1):
            r = result.get(i) or {}
            score = r.get("score", 0)
            log = [{"status": "SENT", "time": when, "title": t} for when, t in pushed]
            ok = score >= (MIN_SCORE_HOLDING if it["holding"] else MIN_SCORE)
            dup = bool(r.get("dup")) or (ok and bool(similar_pushed(it["title"], log, it["row"]["time"])))
            push = ok and not dup
            if push:
                pushed.append((it["row"]["time"], it["title"]))
                total += 1
            print("REPLAY|" + "|".join([tw_time_str(it["row"]["time"])[5:], it["row"]["status"], it["row"]["score"],
                                        "推" if push else ("重複" if dup else "不推"), str(score or "1-2"),
                                        str(r.get("direction") or ""), safe_field(it["title"])[:140], safe_field(r.get("zh")),
                                        safe_field(r.get("why")), safe_field(r.get("impact"))]), flush=True)
    cost = usage_cost(RUN_USAGE)
    print(f"🧪 試跑結果：{len(rows)} 則裡會推 {total} 則，平均一天 {total / max(days, 1):.1f} 則；"
          f"Claude {RUN_USAGE['calls']} 次、輸入 {RUN_USAGE['in']}、輸出 {RUN_USAGE['out']}"
          + (f"、約 {cost:.3f} 美元" if cost is not None else ""), flush=True)


if __name__ == "__main__":
    # 例如 14（最近 14 天）、14-12（14 天前到 12 天前）、14-12,8-6（兩段都跑）
    replay_text = (os.environ.get("WSJ_REPLAY_DAYS") or "").replace(" ", "")
    if replay_text:
        parts = [re.fullmatch(r"(\d+)(?:-(\d+))?", p) for p in replay_text.split(",")]
        wins = [(int(m[1]), int(m[2] or 0)) for m in parts if m]
        if not all(parts) or any(a <= b or a > LOG_KEEP_DAYS for a, b in wins):
            sys.exit(f"🛑 試跑天數看不懂：{replay_text}（例如 14、14-12、14-12,8-6）")     # 絕不能因為打錯就變成正常推播
        replay(wins)
    else:
        main()
