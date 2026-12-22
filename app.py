import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import akshare as ak
import pandas as pd
import streamlit as st

APP_DIR = Path(__file__).parent
DB_PATH = APP_DIR / "trading_journal.db"

st.set_page_config(page_title="A股猎手 V2.0", page_icon="🎯", layout="wide")

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                stock TEXT,
                plan TEXT,
                emotion TEXT,
                discipline TEXT,
                review TEXT
            )
        """)

# 记录短暂失效的数据源，避免用户每点一次按钮就重复撞击同一个故障接口
_SOURCE_COOLDOWN_UNTIL = {}

@st.cache_data(ttl=300, show_spinner=False)
def get_spot():
    """实时行情候选列表：优先东方财富，失败后切换新浪；保留数据源标记。"""
    attempts = []
    # 东方财富覆盖沪深京，但 push2 在短时间高频访问时可能临时封禁来源 IP。
    try:
        df = ak.stock_zh_a_spot_em()
        if df is not None and not df.empty and {"代码", "名称", "成交额"}.issubset(df.columns):
            out = df.copy()
            out["数据源"] = "东方财富"
            return out
        attempts.append("东方财富：返回空表或缺少必要字段")
    except Exception as exc:
        attempts.append(f"东方财富：{str(exc)[:180]}")

    # 新浪接口返回所有 A 股快照，列名为中文；代码字段可能带 sh/sz/bj 前缀。
    # 新浪也有访问频率限制，因此只在主源失败时调用，并使用 5 分钟缓存。
    try:
        df = ak.stock_zh_a_spot_sina()
        if df is None or df.empty:
            raise RuntimeError("返回空行情")
        required = {"代码", "名称", "成交额"}
        if not required.issubset(df.columns):
            raise RuntimeError("返回字段不完整")
        out = df.copy()
        out["代码"] = out["代码"].astype(str).str.replace(r"^(sh|sz|bj)", "", regex=True).str.zfill(6)
        out["数据源"] = "新浪财经"
        return out
    except Exception as exc:
        attempts.append(f"新浪财经：{str(exc)[:180]}")

    # 腾讯证券实时快照：字段与新浪/东方财富不同，转换为应用内部统一字段。
    # 腾讯接口实测覆盖沪深京；code/name/turnover 分别对应代码/名称/成交额。
    try:
        df = ak.stock_zh_a_spot_tx()
        if df is None or df.empty:
            raise RuntimeError("返回空行情")
        required = {"code", "name", "turnover"}
        if not required.issubset(df.columns):
            raise RuntimeError("腾讯返回字段不完整")
        out = df.copy()
        out["代码"] = (
            out["code"].astype(str).str.replace(r"^(sh|sz|bj)", "", regex=True).str.zfill(6)
        )
        out["名称"] = out["name"].astype(str)
        out["成交额"] = pd.to_numeric(out["turnover"], errors="coerce")
        out = out.dropna(subset=["成交额"])
        if out.empty:
            raise RuntimeError("腾讯行情成交额字段无法转换")
        out["数据源"] = "腾讯证券"
        return out
    except Exception as exc:
        attempts.append(f"腾讯证券：{str(exc)[:180]}")

    raise RuntimeError("实时行情候选列表获取失败。\n" + "\n".join(attempts))

def _market_symbol(code: str) -> str:
    """把六位代码转换为新浪/腾讯常用的带市场前缀代码。"""
    code = str(code).zfill(6)
    if code.startswith(("4", "8", "92")):
        return "bj" + code
    if code.startswith(("5", "6", "9")):
        return "sh" + code
    return "sz" + code

def _normalize_history(df: pd.DataFrame) -> pd.DataFrame:
    """统一东方财富/新浪/腾讯日线字段，供同一套指标计算使用。"""
    if df is None or df.empty:
        raise RuntimeError("数据源返回空行情")
    aliases = {
        "date": "日期", "日期": "日期",
        "close": "收盘", "收盘": "收盘",
        "high": "最高", "最高": "最高",
        "volume": "成交量", "vol": "成交量", "成交量": "成交量",
    }
    rename = {col: aliases[col] for col in df.columns if col in aliases and aliases[col] not in df.columns}
    out = df.rename(columns=rename).copy()
    required = ["日期", "收盘", "最高", "成交量"]
    missing = [col for col in required if col not in out.columns]
    if missing:
        raise RuntimeError("行情字段不完整：" + "、".join(missing))
    out["日期"] = pd.to_datetime(out["日期"], errors="coerce")
    out = out.dropna(subset=["日期"]).sort_values("日期").reset_index(drop=True)
    return out

@st.cache_data(ttl=1800, show_spinner=False)
def get_history(code: str):
    """按东方财富 -> 新浪 -> 腾讯顺序取数；主源失败自动切换。"""
    end = datetime.now().strftime("%Y%m%d")
    start = (datetime.now() - timedelta(days=120)).strftime("%Y%m%d")
    market_code = _market_symbol(code)
    attempts = []

    sources = [
        ("东方财富", "em"),
        ("新浪财经", "sina"),
        ("腾讯证券", "tx"),
    ]
    for label, source in sources:
        cooldown = _SOURCE_COOLDOWN_UNTIL.get(source)
        if cooldown and datetime.now() < cooldown:
            attempts.append(f"{label}：处于短暂冷却期")
            continue
        try:
            if source == "em":
                fn = getattr(ak, "stock_zh_a_hist_em")
                raw = fn(symbol=code, period="daily", start_date=start,
                         end_date=end, adjust="qfq")
            elif source == "sina":
                fn = getattr(ak, "stock_zh_a_hist_sina")
                raw = fn(symbol=market_code, period="daily", start_date=start,
                         end_date=end, adjust="qfq")
            else:
                fn = getattr(ak, "stock_zh_a_hist_tx")
                raw = fn(symbol=market_code, start_date=start,
                         end_date=end, adjust="qfq")

            normalized = _normalize_history(raw)
            if len(normalized) < 22:
                raise RuntimeError("有效历史数据不足22个交易日")
            _SOURCE_COOLDOWN_UNTIL.pop(source, None)
            return normalized, label
        except Exception as exc:
            attempts.append(f"{label}：{str(exc)[:180]}")
            # 主源失败后冷却5分钟，避免重复请求造成持续限流
            if source == "em":
                _SOURCE_COOLDOWN_UNTIL[source] = datetime.now() + timedelta(minutes=5)

    raise RuntimeError("所有历史行情来源均未成功。\n" + "\n".join(attempts))

def analyze_stock(code: str):
    df, data_source = get_history(code)
    df = df.copy()
    required = ["日期", "收盘", "最高", "成交量"]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise RuntimeError(f"行情字段缺失：{', '.join(missing)}")

    for col in ["收盘", "最高", "成交量"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["收盘", "最高", "成交量"]).reset_index(drop=True)
    if len(df) < 22:
        raise RuntimeError("有效历史交易日不足22天，无法计算20日指标")

    last = df.iloc[-1]
    prior_20_high = df["最高"].iloc[-21:-1].max()
    ma5 = df["收盘"].tail(5).mean()
    ma20 = df["收盘"].tail(20).mean()
    momentum20 = last["收盘"] / df["收盘"].iloc[-21] - 1
    avg_volume_5 = df["成交量"].iloc[-6:-1].mean()
    volume_ratio = (last["成交量"] / avg_volume_5) if avg_volume_5 else 0

    breakout = bool(last["收盘"] > prior_20_high)
    trend = bool(last["收盘"] > ma5 > ma20)
    positive_momentum = bool(momentum20 > 0)
    volume_ok = bool(volume_ratio > 1.2)
    score = sum([breakout, trend, positive_momentum, volume_ok])

    if score == 4:
        signal = "强势突破"
    elif score >= 2:
        signal = "重点观察"
    else:
        signal = "暂不符合"

    return {
        "代码": code,
        "行情日期": str(pd.Timestamp(last["日期"]).date()),
        "数据来源": data_source,
        "最新收盘价": round(float(last["收盘"]), 2),
        "20日动量(%)": round(float(momentum20 * 100), 2),
        "5日均线": round(float(ma5), 2),
        "20日均线": round(float(ma20), 2),
        "成交量比": round(float(volume_ratio), 2),
        "突破前20日高点": "是" if breakout else "否",
        "均线趋势符合": "是" if trend else "否",
        "评分": f"{score}/4",
        "信号": signal,
    }

def market_candidates(limit: int):
    spot = get_spot().copy()
    required = ["代码", "名称", "成交额"]
    missing = [c for c in required if c not in spot.columns]
    if missing:
        raise RuntimeError(f"实时行情字段缺失：{', '.join(missing)}")

    # 排除常见非普通股代码；这里仍以行情源返回范围为准，并非交易所完整性保证。
    spot["代码"] = spot["代码"].astype(str).str.zfill(6)
    spot["成交额"] = pd.to_numeric(spot["成交额"], errors="coerce")
    spot = spot.dropna(subset=["成交额"])
    spot = spot.sort_values("成交额", ascending=False).head(limit)
    return spot[["代码", "名称", "成交额", "数据源"]].to_dict("records")

def scan_market(limit: int):
    candidates = market_candidates(limit)
    rows, errors = [], []
    progress = st.progress(0)
    status = st.empty()

    for i, item in enumerate(candidates):
        code, name = item["代码"], item["名称"]
        status.write(f"分析中：{name}（{code}）")
        try:
            result = analyze_stock(code)
            result["名称"] = name
            result["成交额"] = round(float(item["成交额"]), 0)
            result["候选行情源"] = item["数据源"]
            rows.append(result)
        except Exception as exc:
            errors.append(f"{code} {name}: {exc}")
        progress.progress((i + 1) / max(len(candidates), 1))

    progress.empty()
    status.empty()
    result_df = pd.DataFrame(rows)
    if not result_df.empty:
        result_df["_score"] = result_df["评分"].str.split("/").str[0].astype(int)
        result_df = result_df.sort_values(
            ["_score", "20日动量(%)"], ascending=[False, False]
        ).drop(columns="_score")
    return result_df, errors

def save_journal(stock, plan, emotion, discipline, review):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """INSERT INTO journal
            (trade_date, stock, plan, emotion, discipline, review)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (datetime.now().strftime("%Y-%m-%d %H:%M"), stock, plan,
             emotion, discipline, review)
        )

def load_journal():
    with sqlite3.connect(DB_PATH) as conn:
        return pd.read_sql_query(
            "SELECT trade_date AS 时间, stock AS 股票, plan AS 交易计划, "
            "emotion AS 情绪, discipline AS 纪律执行, review AS 复盘 "
            "FROM journal ORDER BY id DESC", conn
        )

init_db()
st.title("🎯 A股猎手 V2.0")
st.caption("沪深京 A 股研究工具 · 强势突破策略 · 20个交易日动量 · 心流交易")

page = st.sidebar.radio(
    "功能导航", ["单股分析", "市场扫描", "心流交易", "策略说明"]
)

if page == "单股分析":
    st.header("单只股票分析")
    code = st.text_input("输入6位A股代码", value="601899").strip()
    if st.button("开始分析", type="primary"):
        if not (code.isdigit() and len(code) == 6):
            st.error("请输入6位数字股票代码。")
        else:
            with st.spinner("正在获取历史行情并计算指标……"):
                try:
                    result = analyze_stock(code)
                    st.metric("策略信号", result["信号"])
                    c1, c2, c3 = st.columns(3)
                    c1.metric("最新收盘价", result["最新收盘价"])
                    c2.metric("20日动量", f'{result["20日动量(%)"]}%')
                    c3.metric("成交量比", result["成交量比"])
                    st.dataframe(pd.DataFrame([result]), use_container_width=True)
                    st.caption(f"历史行情来源：{result['数据来源']}。此处使用最后一根日K线，不保证是盘中实时价。")
                except Exception as exc:
                    st.error(f"分析失败：{exc}")

elif page == "市场扫描":
    st.header("沪深京 A 股候选扫描")
    st.warning(
        "当前实现先按全市场实时快照的成交额排序，分析前N只候选股；"
        "这不是逐只扫描全部股票。实时候选列表已加入东方财富/新浪备用来源，"
        "历史日线已加入东方财富/新浪/腾讯备用来源；备用接口同样可能限流。"
    )
    limit = st.selectbox("候选股票数量", [20, 50, 100], index=1)
    if st.button("立即扫描", type="primary"):
        with st.spinner("扫描中，请不要关闭页面……"):
            try:
                result, errors = scan_market(limit)
                st.session_state["scan_result"] = result
                st.session_state["scan_errors"] = errors
            except Exception as exc:
                st.error(f"扫描启动失败：{exc}")

    if "scan_result" in st.session_state:
        result = st.session_state["scan_result"]
        if result.empty:
            st.info("本轮没有取得有效结果。请稍后重试，或减少候选数量。")
        else:
            st.subheader("扫描结果")
            st.dataframe(result, use_container_width=True, hide_index=True)
            st.download_button(
                "下载CSV结果",
                result.to_csv(index=False).encode("utf-8-sig"),
                file_name="A股猎手扫描结果.csv",
                mime="text/csv"
            )
        errors = st.session_state.get("scan_errors", [])
        if errors:
            with st.expander(f"查看未能分析的股票（{len(errors)}只）"):
                st.text("\n".join(errors[:100]))

elif page == "心流交易":
    st.header("🧠 心流交易")
    st.write("交易前有计划，交易中守纪律，交易后做复盘。")
    with st.form("flow_form", clear_on_submit=True):
        stock = st.text_input("股票名称或代码")
        plan = st.text_area("交易计划：买入理由、预期目标、止损位置")
        emotion = st.selectbox(
            "当前情绪", ["平静", "谨慎", "兴奋", "焦虑", "恐惧", "冲动"]
        )
        discipline = st.radio(
            "是否遵守交易计划？", ["是", "否", "尚未交易"], horizontal=True
        )
        review = st.text_area("交易复盘：执行情况、问题和改进")
        submitted = st.form_submit_button("保存记录", type="primary")
        if submitted:
            save_journal(stock, plan, emotion, discipline, review)
            st.success("记录已保存。")

    st.subheader("历史记录")
    records = load_journal()
    if records.empty:
        st.info("还没有交易记录。")
    else:
        st.dataframe(records, use_container_width=True, hide_index=True)
        st.download_button(
            "导出交易记录CSV",
            records.to_csv(index=False).encode("utf-8-sig"),
            "心流交易记录.csv",
            "text/csv"
        )

elif page == "策略说明":
    st.header("策略与使用说明")
    st.markdown("""
    **当前评分（满分4分）**
    1. 最新日线收盘价高于此前20个交易日最高价：1分。
    2. 收盘价高于5日均线，且5日均线高于20日均线：1分。
    3. 20日动量为正：1分。
    4. 最新日成交量 / 前5个交易日平均成交量大于1.2：1分。

    **信号解释**
    - 4分：强势突破
    - 2至3分：重点观察
    - 0至1分：暂不符合

    **重要限制**
    - 当前扫描仅分析按成交额排名前20/50/100只候选，不等于全市场逐只扫描。
    - 行情接口可能延迟、限流或中断；日线数据最后一根K线可能尚未收盘。
    - 页面按钮触发的是即时扫描，不是后台每15分钟自动扫描。
    - 心流交易记录目前存储在应用本地SQLite文件中；云端重启或重新部署时，数据持久性取决于部署平台磁盘策略。
    - 本工具只提供研究信号，不会自动下单，也不构成投资建议。
    """)

st.divider()
st.caption(
    "A股猎手 V2.0 · 研究辅助工具。盘中数据和历史日线数据可能存在时间差，"
    "请以券商交易终端及交易所信息为准。"
)
