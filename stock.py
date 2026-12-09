import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import streamlit as st
import urllib3
from google import genai

# 忽略台灣證交所 / 櫃買中心 SSL 憑證警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

st.set_page_config(
    page_title="台股 AI 跨市場戰情室",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded"
)

# --- 自訂看盤戰情室視覺樣式 (CSS) ---
st.markdown("""
<style>
    .main-banner {
        background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%);
        padding: 1.4rem 1.8rem;
        border-radius: 12px;
        color: white;
        margin-bottom: 1rem;
        box-shadow: 0 4px 12px rgba(0, 0, 0, 0.12);
    }
    .main-banner h1 {
        margin: 0;
        font-size: 1.75rem;
        font-weight: 700;
        letter-spacing: 0.5px;
    }
    .main-banner p {
        margin: 0.4rem 0 0 0;
        color: #cbd5e1;
        font-size: 0.92rem;
    }
    .date-badge-bar {
        background-color: #eff6ff;
        border: 1px solid #bfdbfe;
        border-left: 5px solid #2563eb;
        padding: 10px 16px;
        border-radius: 8px;
        color: #1e3a8a;
        font-size: 0.95rem;
        font-weight: 600;
        margin-bottom: 1rem;
        line-height: 1.6;
    }
    div[data-testid="stMetric"] {
        background-color: #f8fafc;
        border: 1px solid #e2e8f0;
        padding: 12px 16px;
        border-radius: 10px;
        box-shadow: 0 1px 3px rgba(0,0,0,0.04);
    }
</style>
""", unsafe_allow_html=True)

st.markdown("""
<div class="main-banner">
    <h1>📈 台股 AI 跨市場戰情室（國外一手情報 × 籌碼 × 技術走向）</h1>
    <p>整合美股科技巨頭最新動態、台股加權指數走向、三大法人買賣超與個股均線趨勢，由 AI 即時推演供應鏈連動機率</p>
</div>
""", unsafe_allow_html=True)

# 安全讀取雲端 Secrets
try:
    default_gemini_key = st.secrets.get("GEMINI_API_KEY", "")
except Exception:
    default_gemini_key = ""

# --- 側邊欄：參數設定 ---
with st.sidebar:
    st.header("⚙️ 戰情室海選設定")
    api_key = st.text_input("輸入 Gemini API Key（必填）", value=default_gemini_key, type="password")
    finmind_token = st.text_input("FinMind Token（選填，提高查詢上限）", type="password")

    st.divider()
    st.subheader("🌍 國外一手消息雷達")
    us_keywords = st.text_input(
        "追蹤國外巨頭／技術關鍵字",
        value="NVIDIA, TSMC, Broadcom, AI server, silicon photonics"
    )
    us_news_limit = st.slider("每個關鍵字抓取新聞則數", min_value=2, max_value=5, value=3)

    st.divider()
    st.subheader("1️⃣ 台股價量初篩條件")
    market_scope = st.selectbox(
        "掃描範圍",
        [
            "台股全市場（上市 TWSE + 上櫃 TPEx）",
            "僅台股上市（TWSE）",
            "僅台股上櫃（TPEx）"
        ]
    )
    min_price = st.number_input("最低股價（元）", min_value=5, max_value=500, value=15, step=5)
    min_vol = st.number_input("最低成交量（張）", min_value=300, max_value=50000, value=2500, step=500)
    min_pct = st.slider("當日最低漲幅（%）", min_value=0.5, max_value=9.5, value=2.0, step=0.5)
    pre_pool_size = st.slider("初篩候選池上限（檔）", min_value=6, max_value=25, value=12)

    st.divider()
    st.subheader("2️⃣ 籌碼與技術指標濾網")
    filter_inst_net_buy = st.checkbox("三大法人合計必須為「買超」", value=True)
    filter_above_ma20 = st.checkbox("收盤價必須站上月線（MA20）", value=True)
    filter_macd_bull = st.checkbox("MACD 為多頭（OSC > 0）", value=False)
    max_rsi = st.slider("RSI(14) 上限（避開短線追高）", min_value=60, max_value=100, value=82)
    final_top_n = st.slider("最終精選分析檔數", min_value=3, max_value=10, value=6)

    st.divider()
    st.subheader("3️⃣ AI 選股策略偏好")
    risk_style = st.selectbox(
        "選股偏好風格",
        [
            "國外題材連動優先（受惠美股巨頭最新消息＋籌碼轉強）",
            "籌碼與技術共振（重視外資／投信買超＋均線多頭排列）",
            "投信認養波段（重視投信買超＋RSI 未過熱）"
        ]
    )
    run_btn = st.button("🚀 啟動跨市場情報與台股海選", type="primary", use_container_width=True)


def safe_float(val) -> float:
    if val is None:
        return 0.0
    s = str(val).replace(",", "").strip()
    if s in ("", "--", "---", "X", "None"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def parse_roc_date(roc_str: str) -> str:
    """將民國年字串（如 1151209）轉為西元格式 2026-12-09"""
    s = str(roc_str).strip().replace("/", "").replace("-", "")
    if len(s) == 7 and s.isdigit():
        year = int(s[:3]) + 1911
        return f"{year}-{s[3:5]}-{s[5:7]}"
    return s


# --- 大盤走勢模組：抓取台股加權指數 (TAIEX) 近 60 日走向 ---
def fetch_taiex_trend(token: str = "") -> pd.DataFrame:
    start_date = (datetime.now() - timedelta(days=110)).strftime("%Y-%m-%d")
    params = {
        "dataset": "TaiwanStockPrice",
        "data_id": "TAIEX",
        "start_date": start_date
    }
    if token.strip():
        params["token"] = token.strip()
    try:
        resp = requests.get("https://api.finmindtrade.com/api/v4/data", params=params, timeout=6)
        data = resp.json().get("data", [])
        if not data:
            return pd.DataFrame()
        df = pd.DataFrame(data).sort_values("date")
        df["加權指數"] = df["close"].astype(float)
        df["月線(MA20)"] = df["加權指數"].rolling(20).mean().round(2)
        df = df.tail(60).set_index("date")
        return df[["加權指數", "月線(MA20)"]]
    except Exception:
        return pd.DataFrame()


# --- 國外一手英文新聞雷達模組 ---
def fetch_global_tech_news(keywords_str: str, per_kw: int = 3) -> list:
    keywords = [k.strip() for k in keywords_str.split(",") if k.strip()]
    collected_news = []
    seen_titles = set()

    for kw in keywords:
        search_q = urllib.parse.quote(f"{kw} (partnership OR supply chain OR AI OR chip OR order)")
        rss_url = f"https://news.google.com/rss/search?q={search_q}&hl=en-US&gl=US&ceid=US:en"
        try:
            resp = requests.get(rss_url, timeout=5)
            root = ET.fromstring(resp.content)
            count = 0
            for item in root.findall(".//item"):
                title_el = item.find("title")
                pub_el = item.find("pubDate")
                if title_el is not None and title_el.text:
                    clean_title = title_el.text.split(" - ")[0].strip()
                    if clean_title not in seen_titles:
                        seen_titles.add(clean_title)
                        pub_date = pub_el.text[:16] if (pub_el is not None and pub_el.text) else ""
                        collected_news.append(f"[{kw} | {pub_date}] {clean_title}")
                        count += 1
                if count >= per_kw:
                    break
        except Exception:
            continue

    return collected_news


# --- 第一階段：抓取台股上市與上櫃全市場行情 ---
def fetch_twse_list(min_p: float, min_lots: int, min_gain_pct: float) -> tuple[list, str]:
    url = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
    resp = requests.get(url, timeout=12, verify=False)
    resp.raise_for_status()
    results = []
    market_date = ""

    for row in resp.json():
        if not market_date and row.get("Date"):
            market_date = parse_roc_date(row.get("Date"))

        code = row.get("Code", "").strip()
        name = row.get("Name", "").strip()
        if len(code) != 4 or code.startswith("00") or not code.isdigit():
            continue

        vol_lots = int(safe_float(row.get("TradeVolume")) / 1000)
        close_p = safe_float(row.get("ClosingPrice"))
        open_p = safe_float(row.get("OpeningPrice"))
        change_p = safe_float(row.get("Change"))

        if close_p < min_p or vol_lots < min_lots:
            continue

        prev_close = close_p - change_p
        if prev_close <= 0:
            continue

        pct_change = round((change_p / prev_close) * 100, 2)
        if pct_change >= min_gain_pct and close_p >= open_p:
            results.append({
                "raw_code": code,
                "market_type": "上市",
                "name": name,
                "close": close_p,
                "pct_change": pct_change,
                "volume": vol_lots
            })
    return results, market_date


def fetch_tpex_list(min_p: float, min_lots: int, min_gain_pct: float) -> tuple[list, str]:
    url = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
    resp = requests.get(url, timeout=12, verify=False)
    resp.raise_for_status()
    results = []
    market_date = ""

    for row in resp.json():
        if not market_date and row.get("Date"):
            market_date = parse_roc_date(row.get("Date"))

        code = row.get("SecuritiesCompanyCode", "").strip()
        name = row.get("CompanyName", "").strip()
        if len(code) != 4 or code.startswith("00") or not code.isdigit():
            continue

        vol_lots = int(safe_float(row.get("TradingShares")) / 1000)
        close_p = safe_float(row.get("Close"))
        open_p = safe_float(row.get("Open"))
        change_p = safe_float(row.get("Change"))

        if close_p < min_p or vol_lots < min_lots:
            continue

        prev_close = close_p - change_p
        if prev_close <= 0:
            continue

        pct_change = round((change_p / prev_close) * 100, 2)
        if pct_change >= min_gain_pct and close_p >= open_p:
            results.append({
                "raw_code": code,
                "market_type": "上櫃",
                "name": name,
                "close": close_p,
                "pct_change": pct_change,
                "volume": vol_lots
            })
    return results, market_date


# --- 籌碼模組：抓取台股三大法人買賣超 ---
def fetch_tw_institutional(stock_id: str, token: str = "") -> dict:
    start_date = (datetime.now() - timedelta(days=18)).strftime("%Y-%m-%d")
    url = "https://api.finmindtrade.com/api/v4/data"
    params = {
        "dataset": "TaiwanStockInstitutionalInvestorsBuySell",
        "data_id": stock_id,
        "start_date": start_date
    }
    if token.strip():
        params["token"] = token.strip()

    try:
        resp = requests.get(url, params=params, timeout=5)
        data = resp.json().get("data", [])
        if not data:
            return {"外資(張)": 0, "投信(張)": 0, "三大法人合計(張)": 0, "籌碼狀態": "無籌碼資料", "籌碼日期": "無資料"}

        df = pd.DataFrame(data)
        df["net_lots"] = (df["buy"] - df["sell"]) / 1000.0
        pivot = df.pivot_table(index="date", columns="name", values="net_lots", aggfunc="sum").fillna(0).sort_index()

        foreign_col = "Foreign_Investor" if "Foreign_Investor" in pivot.columns else None
        trust_col = "Investment_Trust" if "Investment_Trust" in pivot.columns else None

        latest_date = str(pivot.index[-1])
        foreign_latest = int(round(pivot.loc[latest_date, foreign_col])) if foreign_col else 0
        trust_latest = int(round(pivot.loc[latest_date, trust_col])) if trust_col else 0
        total_latest = int(round(pivot.loc[latest_date].sum()))

        daily_total = pivot.sum(axis=1)
        streak = 0
        for val in reversed(daily_total.tolist()):
            if val > 0:
                streak += 1
            else:
                break

        tags = []
        if foreign_latest > 0 and trust_latest > 0:
            tags.append("土洋合買")
        if streak >= 2:
            tags.append(f"法人連{streak}買")
        elif total_latest > 0:
            tags.append("法人轉買")
        elif total_latest < 0:
            tags.append("法人調節")

        chip_summary = " / ".join(tags) if tags else "籌碼中性"
        return {
            "外資(張)": foreign_latest,
            "投信(張)": trust_latest,
            "三大法人合計(張)": total_latest,
            "籌碼狀態": chip_summary,
            "籌碼日期": latest_date
        }
    except Exception:
        return {"外資(張)": 0, "投信(張)": 0, "三大法人合計(張)": 0, "籌碼狀態": "查詢逾時", "籌碼日期": "逾時"}


# --- 個股雙語新聞模組 ---
def fetch_bilingual_stock_news(code: str, name: str) -> str:
    titles = []
    zh_q = urllib.parse.quote(f"{code} {name} 台股")
    zh_url = f"https://news.google.com/rss/search?q={zh_q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    try:
        resp = requests.get(zh_url, timeout=4)
        root = ET.fromstring(resp.content)
        for item in root.findall(".//item")[:2]:
            t = item.find("title")
            if t is not None and t.text:
                titles.append("[台媒] " + t.text.split(" - ")[0].strip())
    except Exception:
        pass

    en_q = urllib.parse.quote(f"{code} Taiwan stock OR supply chain")
    en_url = f"https://news.google.com/rss/search?q={en_q}&hl=en-US&gl=US&ceid=US:en"
    try:
        resp = requests.get(en_url, timeout=4)
        root = ET.fromstring(resp.content)
        for item in root.findall(".//item")[:2]:
            t = item.find("title")
            if t is not None and t.text:
                titles.append("[外媒] " + t.text.split(" - ")[0].strip())
    except Exception:
        pass

    return " | ".join(titles) if titles else "近期無顯著個股新聞（觀察大盤供應鏈連動）"


# --- 第二階段：技術指標、籌碼、走勢資料與雙語新聞整合 ---
def compute_tw_analysis(row: dict, token: str = "") -> dict | None:
    start_date = (datetime.now() - timedelta(days=130)).strftime("%Y-%m-%d")
    params = {
        "dataset": "TaiwanStockPrice",
        "data_id": row["raw_code"],
        "start_date": start_date
    }
    if token.strip():
        params["token"] = token.strip()

    try:
        resp = requests.get("https://api.finmindtrade.com/api/v4/data", params=params, timeout=6)
        price_data = resp.json().get("data", [])
        if not price_data or len(price_data) < 35:
            return None
        hist = pd.DataFrame(price_data).sort_values("date").reset_index(drop=True)
        hist["close_f"] = hist["close"].astype(float)
        hist["vol_lots"] = (hist["Trading_Volume"].astype(float) / 1000.0).round(0)
        hist["MA5"] = hist["close_f"].rolling(5).mean().round(2)
        hist["MA20"] = hist["close_f"].rolling(20).mean().round(2)

        close_s = hist["close_f"]
        vol_s = hist["Trading_Volume"].astype(float)
        price_date = str(hist["date"].iloc[-1])
    except Exception:
        return None

    ma5 = round(close_s.tail(5).mean(), 2)
    ma20 = round(close_s.tail(20).mean(), 2)
    ma60 = round(close_s.tail(60).mean(), 2) if len(close_s) >= 60 else ma20
    curr_close = round(close_s.iloc[-1], 2)

    if curr_close > ma5 > ma20 > ma60:
        ma_status = "四線多頭排列"
    elif curr_close > ma5 > ma20:
        ma_status = "短中期多頭排列"
    elif curr_close > ma20:
        ma_status = "站上月線(MA20)"
    else:
        ma_status = "月線之下反彈"

    avg_vol_5d = vol_s.tail(5).mean()
    vol_ratio = round(vol_s.iloc[-1] / avg_vol_5d, 2) if avg_vol_5d > 0 else 1.0

    # MACD (12, 26, 9)
    ema12 = close_s.ewm(span=12, adjust=False).mean()
    ema26 = close_s.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    osc = dif - dea

    curr_osc = round(osc.iloc[-1], 3)
    prev_osc = round(osc.iloc[-2], 3)
    if prev_osc <= 0 and curr_osc > 0:
        macd_signal = "剛黃金交叉"
    elif curr_osc > 0 and curr_osc > prev_osc:
        macd_signal = "多頭柱狀擴大"
    elif curr_osc > 0:
        macd_signal = "多頭區間"
    else:
        macd_signal = "空頭修正區"

    # RSI (14)
    delta = close_s.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss
    rsi14 = round((100 - (100 / (1 + rs))).iloc[-1], 1)

    inst_data = fetch_tw_institutional(row["raw_code"], token)
    news_summary = fetch_bilingual_stock_news(row["raw_code"], row["name"])

    chart_df = hist.tail(60).set_index("date")[["close_f", "MA5", "MA20", "vol_lots"]].rename(
        columns={"close_f": "收盤價", "MA5": "週線(MA5)", "MA20": "月線(MA20)", "vol_lots": "成交量(張)"}
    )

    short_p_date = price_date[5:] if len(price_date) >= 10 else price_date
    short_c_date = inst_data["籌碼日期"][5:] if len(inst_data["籌碼日期"]) >= 10 else inst_data["籌碼日期"]

    return {
        "代號": row["raw_code"],
        "市場": row["market_type"],
        "名稱": row["name"],
        "資料日期(價/籌)": f"{short_p_date} / {short_c_date}",
        "收盤價": curr_close,
        "漲幅(%)": row["pct_change"],
        "成交量(張)": row["volume"],
        "量增倍數": vol_ratio,
        "外資(張)": inst_data["外資(張)"],
        "投信(張)": inst_data["投信(張)"],
        "三大法人合計(張)": inst_data["三大法人合計(張)"],
        "籌碼狀態": inst_data["籌碼狀態"],
        "MA5": ma5,
        "MA20": ma20,
        "均線型態": ma_status,
        "MACD狀態": macd_signal,
        "RSI(14)": rsi14,
        "台外媒新聞標題": news_summary,
        "_price_date": price_date,
        "_chip_date": inst_data["籌碼日期"],
        "_chart_df": chart_df
    }


# --- 主執行流程 ---
if run_btn:
    if not api_key:
        st.error("請先在左側輸入 Gemini API Key。")
        st.stop()

    with st.spinner("🌍 正在同步讀取加權指數走向、國外一手新聞與台股上市櫃行情..."):
        taiex_df = fetch_taiex_trend(finmind_token)
        global_news_list = fetch_global_tech_news(us_keywords, us_news_limit)

        try:
            raw_candidates = []
            market_dates = []
            if "上市 + 上櫃" in market_scope:
                twse_list, d1 = fetch_twse_list(min_price, min_vol, min_pct)
                tpex_list, d2 = fetch_tpex_list(min_price, min_vol, min_pct)
                raw_candidates.extend(twse_list)
                raw_candidates.extend(tpex_list)
                if d1:
                    market_dates.append(d1)
                if d2:
                    market_dates.append(d2)
            elif "僅台股上市" in market_scope:
                twse_list, d1 = fetch_twse_list(min_price, min_vol, min_pct)
                raw_candidates.extend(twse_list)
                if d1:
                    market_dates.append(d1)
            else:
                tpex_list, d2 = fetch_tpex_list(min_price, min_vol, min_pct)
                raw_candidates.extend(tpex_list)
                if d2:
                    market_dates.append(d2)
        except Exception as e:
            st.error(f"台股行情抓取失敗：{e}")
            st.stop()

    if not raw_candidates:
        st.warning("找不到符合第一階段價量條件的台股標的，請調低左側的「最低成交量」或「最低漲幅」。")
        st.stop()

    pool_df = pd.DataFrame(raw_candidates).sort_values(
        by=["pct_change", "volume"], ascending=[False, False]
    ).head(pre_pool_size)

    enriched_rows = []
    progress_bar = st.progress(0, text="⏳ 正在平行計算候選股三大法人籌碼與技術指標...")
    tasks = [r.to_dict() for _, r in pool_df.iterrows()]

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(compute_tw_analysis, row_dict, finmind_token) for row_dict in tasks]
        for idx, future in enumerate(as_completed(futures)):
            res = future.result()
            if res:
                if filter_above_ma20 and res["收盤價"] < res["MA20"]:
                    progress_bar.progress((idx + 1) / len(tasks))
                    continue
                if filter_macd_bull and res["MACD狀態"] == "空頭修正區":
                    progress_bar.progress((idx + 1) / len(tasks))
                    continue
                if res["RSI(14)"] > max_rsi:
                    progress_bar.progress((idx + 1) / len(tasks))
                    continue
                if filter_inst_net_buy and res["三大法人合計(張)"] <= 0:
                    progress_bar.progress((idx + 1) / len(tasks))
                    continue
                enriched_rows.append(res)
            progress_bar.progress((idx + 1) / len(tasks))
    progress_bar.empty()

    if not enriched_rows:
        st.warning("所有候選股皆未通過籌碼或技術條件過濾，建議取消勾選「三大法人合計必須為買超」或放寬 RSI 上限。")
        st.stop()

    final_raw = enriched_rows[:final_top_n]
    chart_map = {f"{item['代號']} {item['名稱']}": item["_chart_df"] for item in final_raw}

    # 彙整最新資料基準日（台灣時間 UTC+8）
    tw_now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    latest_price_date = max([item["_price_date"] for item in final_raw] + market_dates) if (final_raw or market_dates) else "最新交易日"
    valid_chip_dates = [item["_chip_date"] for item in final_raw if len(item["_chip_date"]) == 10]
    latest_chip_date = max(valid_chip_dates) if valid_chip_dates else "待更新"

    final_df = pd.DataFrame([
        {k: v for k, v in item.items() if not k.startswith("_")}
        for item in final_raw
    ])

    # --- 視覺區塊 0：資料基準日狀態列（手機一眼確認時效） ---
    st.markdown(f"""
    <div class="date-badge-bar">
        🕒 查詢時間（台灣）：<b>{tw_now}</b> &nbsp;｜&nbsp;
        📅 收盤價量基準日：<b>{latest_price_date}</b> &nbsp;｜&nbsp;
        🏦 三大法人籌碼基準日：<b>{latest_chip_date}</b>
    </div>
    """, unsafe_allow_html=True)

    # --- 視覺區塊 1：市場總覽 KPI 卡片 ---
    k1, k2, k3, k4 = st.columns(4)
    if not taiex_df.empty and len(taiex_df) >= 2:
        latest_idx = taiex_df["加權指數"].iloc[-1]
        prev_idx = taiex_df["加權指數"].iloc[-2]
        diff_idx = round(latest_idx - prev_idx, 2)
        taiex_date = str(taiex_df.index[-1])
        k1.metric(f"🇹🇼 加權指數 ({taiex_date[5:]})", f"{latest_idx:,.2f}", f"{diff_idx:+.2f} 點")
    else:
        k1.metric("🇹🇼 加權指數 (TAIEX)", "已連線", f"基準日 {latest_price_date[5:]}")

    k2.metric("📊 價量初篩命中", f"{len(raw_candidates)} 檔", f"取前 {len(pool_df)} 檔深算")
    k3.metric("🎯 雙濾網精選池", f"{len(final_df)} 檔", "籌碼＋月線全過關")

    top_chip_row = final_df.sort_values(by="三大法人合計(張)", ascending=False).iloc[0]
    k4.metric(
        "🏦 法人買超王",
        f"{top_chip_row['代號']} {top_chip_row['名稱']}",
        f"+{top_chip_row['三大法人合計(張)']:,} 張 ({latest_chip_date[5:]})"
    )

    # --- 視覺區塊 2：大盤 60 日走向圖 ＋ 國外情報雙欄並排 ---
    col_market, col_news = st.columns([1.15, 1])
    with col_market:
        with st.container(border=True):
            st.subheader(f"📉 台股加權指數近 60 日走向（截至 {latest_price_date}）")
            if not taiex_df.empty:
                st.line_chart(taiex_df, height=260, use_container_width=True)
            else:
                st.info("大盤指數歷史資料暫時無法取得，不影響個股分析。")

    with col_news:
        with st.container(border=True):
            st.subheader(f"📰 國外科技巨頭一手英文情報（{len(global_news_list)} 則）")
            if global_news_list:
                news_container = st.container(height=260)
                for item in global_news_list:
                    news_container.markdown(f"- {item}")
            else:
                st.write("暫無抓到最新英文新聞，將以台股自身籌碼與技術面進行分析。")

    # --- 視覺區塊 3：精選候選股總表 ---
    with st.container(border=True):
        st.subheader(f"✅ 通過台股籌碼＋技術雙重過濾精選總表（共 {len(final_df)} 檔）")
        st.dataframe(
            final_df,
            hide_index=True,
            use_container_width=True,
            column_config={
                "收盤價": st.column_config.NumberColumn("收盤價", format="$%.2f"),
                "漲幅(%)": st.column_config.NumberColumn("漲幅(%)", format="+%.2f%%"),
                "成交量(張)": st.column_config.NumberColumn("成交量(張)", format="%d"),
                "外資(張)": st.column_config.NumberColumn("外資(張)", format="%+d"),
                "投信(張)": st.column_config.NumberColumn("投信(張)", format="%+d"),
                "三大法人合計(張)": st.column_config.NumberColumn("法人合計(張)", format="%+d"),
                "RSI(14)": st.column_config.ProgressColumn("RSI(14)", min_value=0, max_value=100, format="%.1f"),
            }
        )

    # --- 視覺區塊 4：個股 60 日均線走向 ＋ 20 日成交量圖表 ---
    with st.container(border=True):
        st.subheader("📈 精選個股技術走向圖（點擊分頁切換查看各股均線與量能）")
        stock_tabs = st.tabs(list(chart_map.keys()))
        for tab, (label, c_df) in zip(stock_tabs, chart_map.items()):
            with tab:
                row_info = final_df[final_df["代號"] == label.split()[0]].iloc[0]
                m1, m2, m3, m4 = st.columns(4)
                m1.metric(f"收盤價 ({row_info['資料日期(價/籌)'].split('/')[0].strip()})", f"{row_info['收盤價']} 元", f"{row_info['漲幅(%)']:+.2f}%")
                m2.metric(f"外資 ({row_info['資料日期(價/籌)'].split('/')[1].strip()})", f"{row_info['外資(張)']:+,} 張")
                m3.metric(f"投信 ({row_info['資料日期(價/籌)'].split('/')[1].strip()})", f"{row_info['投信(張)']:+,} 張")
                m4.metric("均線與MACD", row_info["均線型態"], row_info["MACD狀態"])

                c_left, c_right = st.columns([1.4, 1])
                with c_left:
                    st.caption("📊 近 60 個交易日股價與均線走勢（收盤價 / MA5 / MA20）")
                    st.line_chart(c_df[["收盤價", "週線(MA5)", "月線(MA20)"]], height=250, use_container_width=True)
                with c_right:
                    st.caption("📊 近 20 個交易日成交量變化（張）")
                    st.bar_chart(c_df[["成交量(張)"]].tail(20), height=250, use_container_width=True)

    # --- 視覺區塊 5：AI 跨市場供應鏈連動推演報告 ---
    global_news_block = "\n".join(global_news_list) if global_news_list else "無額外國外新聞"
    client = genai.Client(api_key=api_key)

    prompt = f"""
    你是精通「美股供應鏈映射」與「台股籌碼技術分析」的研究員。
    目前台股數據基準日為【價量：{latest_price_date}、三大法人籌碼：{latest_chip_date}】。
    請比對【國外一手英文新聞】與【台股強勢候選股】，依策略【{risk_style}】挑出最值得關注的 2～3 檔推薦標的。

    【國外一手英文新聞】：
    {global_news_block}

    【台股通過篩選名單】：
    {final_df.to_markdown(index=False)}

    請用精簡、高密度的繁體中文條列輸出（總字數控制在 650 字內）：
    ### 🌐 國外情報與台股供應鏈風向（3點精簡歸納）
    ### 🏆 AI 跨市場精選推薦（2~3 檔）
    每檔列出：**代號名稱（市場）**、**供應鏈位置與國外消息連動機率（高/中/低＋理由）**、**法人籌碼與技術走向亮點**、**短線防守價（參考 MA5/MA20）**。
    ### 📋 其餘候選股一句話點評
    """

    with st.container(border=True):
        st.subheader("🧠 AI 跨市場供應鏈推演與推薦報告")
        report_box = st.empty()
        report_box.info("⚡ AI 正在比對美國一手新聞與台股走勢，即時生成報告中...")

        candidate_models = ["gemini-3.5-flash-lite"]
        try:
            for m in client.models.list():
                m_id = m.name.replace("models/", "")
                if "flash" in m_id and "2.0" not in m_id and "2.5" not in m_id and "preview" not in m_id:
                    if m_id not in candidate_models:
                        candidate_models.append(m_id)
        except Exception:
            pass

        full_text = ""
        last_error = None
        current_text = ""

        for model_name in candidate_models[:3]:
            for attempt in range(3):
                current_text = ""
                try:
                    stream = client.models.generate_content_stream(
                        model=model_name,
                        contents=prompt
                    )
                    for chunk in stream:
                        if chunk.text:
                            current_text += chunk.text
                            report_box.markdown(current_text + " ▌")
                    full_text = current_text
                    report_box.markdown(full_text)
                    st.caption(f"✅ 分析完成（使用模型：{model_name}）")
                    break
                except Exception as e:
                    last_error = e
                    if current_text:
                        report_box.markdown(current_text + "\n\n*(⏳ 伺服器微幅波動，正在自動重新生成完整報告...)*")
                    time.sleep(2)
            if full_text:
                break

        if not full_text:
            if current_text:
                report_box.markdown(current_text + "\n\n*(⚠️ 多次重試後仍遇伺服器滿載，已保留上述部分內容)*")
            else:
                report_box.error(f"目前 AI 伺服器負載較高，請稍候 30 秒再試。詳細訊息：{last_error}")
