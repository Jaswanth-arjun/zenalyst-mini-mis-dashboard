"""Executive MIS dashboard for the Zenalyst mini MIS.

Run it with:
    streamlit run dashboard.py

Every figure on screen is read from the pipeline output files
(mis_summary.json, exceptions.csv, matches.csv, standard_records.csv).
The UI never recomputes a reported number.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

EMERALD = "#0F5132"
SLATE = "#64748B"
RED = "#B42318"
GREEN = "#067647"
BORDER = "#E3EAE5"
AXIS_CRORE = (
    "datum.value == 0 ? '0' : (abs(datum.value) >= 10000000 ? "
    "format(datum.value / 10000000, '.1f') + ' Cr' : "
    "format(datum.value / 100000, '.0f') + ' L')"
)

# --------------------------------------------------------------------------
# Streamlit version shim: width="stretch" needs Streamlit >= 1.49.
# Older releases take use_container_width=True instead.
# --------------------------------------------------------------------------

_VERSION = tuple(int(part) for part in st.__version__.split(".")[:2] if part.isdigit())
_STRETCH = {"width": "stretch"} if _VERSION >= (1, 49) else {"use_container_width": True}


def show_chart(chart) -> None:
    """Full-width Altair chart on old and new Streamlit."""
    st.altair_chart(chart, **_STRETCH)


def show_table(data, **kwargs) -> None:
    """Full-width dataframe on old and new Streamlit."""
    st.dataframe(data, **_STRETCH, **kwargs)


st.set_page_config(page_title="Mini MIS Dashboard", layout="wide")

# --------------------------------------------------------------------------
# Formatting helpers (display only, values come from the output files)
# --------------------------------------------------------------------------


def indian_group(value: float, decimals: int = 2) -> str:
    """Format a number with Indian digit grouping (12,34,567.89)."""
    value = float(value)
    sign = "-" if value < 0 else ""
    whole, _, frac = f"{abs(value):.{decimals}f}".partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts) + "," + tail
    return f"{sign}{whole}" + (f".{frac}" if frac else "")


def rupee(value: float) -> str:
    """Exact rupee value, Indian grouping: ₹49,632,299.00"""
    return f"\u20b9{indian_group(value)}"


def exact_rupee(value: float) -> str:
    """Exact rupee value, western grouping (tooltip): ₹49,632,299.00"""
    value = float(value)
    sign = "-" if value < 0 else ""
    return f"{sign}₹{abs(value):,.2f}"


def compact(value: float) -> str:
    """Short Indian label: ₹4.96 Cr / ₹38.34 L."""
    value = float(value)
    sign = "-" if value < 0 else ""
    value = abs(value)
    if value >= 1_00_00_000:
        return f"{sign}\u20b9{value / 1_00_00_000:,.2f} Cr"
    if value >= 1_00_000:
        return f"{sign}\u20b9{value / 1_00_000:,.2f} L"
    if value >= 1_000:
        return f"{sign}\u20b9{value / 1_000:,.1f} K"
    return f"{sign}\u20b9{value:,.0f}"


def month_label(month: str) -> str:
    try:
        return datetime.strptime(month, "%Y-%m").strftime("%b %Y")
    except ValueError:
        return month


def delta_text(current: float, previous: float, previous_month: str,
               show_pct: bool = True) -> str:
    diff = float(current) - float(previous)
    sign = "+" if diff >= 0 else "-"
    if previous and show_pct:
        pct = diff / abs(float(previous)) * 100
        return (
            f"{sign}\u20b9{indian_group(abs(diff))} "
            f"({sign}{abs(pct):.1f}%) vs {month_label(previous_month)}"
        )
    return f"{sign}\u20b9{indian_group(abs(diff))} vs {month_label(previous_month)}"


# --------------------------------------------------------------------------
# Styling
# --------------------------------------------------------------------------

st.markdown(
    f"""
    <style>
    html, body, [data-testid="stAppViewContainer"] {{
        font-family: "Inter", "Segoe UI", -apple-system, BlinkMacSystemFont, Arial, sans-serif;
        color: #111827;
    }}
    .block-container {{ padding-top: 2.4rem; padding-bottom: 3rem; max-width: 1380px; }}
    header[data-testid="stHeader"] {{ background: transparent; }}
    #MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"] {{ visibility: hidden; }}

    .app-title {{ font-size: 1.6rem; font-weight: 700; letter-spacing: -0.02em;
        color: #0B1F16; margin: 0; }}
    .app-sub {{ font-size: 0.84rem; color: {SLATE}; margin-top: 4px; }}
    .section-label {{ font-size: 0.72rem; font-weight: 600; letter-spacing: 0.08em;
        text-transform: uppercase; color: {SLATE}; margin: 1.4rem 0 0.5rem 0; }}

    .kpi-grid {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 14px; align-items: stretch; }}
    .kpi-card {{ border: 1px solid {BORDER}; border-radius: 10px; padding: 14px 16px 12px 16px;
        background: #FFFFFF; box-shadow: 0 1px 2px rgba(16, 24, 40, 0.04);
        display: flex; flex-direction: column; }}
    .kpi-label {{ font-size: 0.78rem; font-weight: 500; color: {SLATE}; }}
    .kpi-value {{ font-size: 1.42rem; font-weight: 650; letter-spacing: -0.01em;
        color: #0B1F16; margin-top: 4px; }}
    .kpi-delta {{ font-size: 0.74rem; margin-top: auto; padding-top: 8px; color: {SLATE}; }}
    .kpi-delta.good {{ color: {GREEN}; }}
    .kpi-delta.bad {{ color: {RED}; }}
    .kpi-small .kpi-value {{ font-size: 1.15rem; }}

    /* Keep multi-select filters a fixed height; scroll the chips inside.
       Newer Streamlit names the chip box stMultiSelectTagsContainer;
       older versions have no name, so match any box that holds chips. */
    div[data-testid="stMultiSelect"] div:has(> span[data-baseweb="tag"]),
    [data-testid="stMultiSelectTagsContainer"] {{
        min-height: 5rem; max-height: 5rem; height: 5rem;
        overflow-y: auto; overflow-x: hidden;
        scrollbar-width: thin; scrollbar-color: #B9C7BF transparent;
        padding: 2px 2px 2px 0;
        align-content: flex-start;
    }}
    div[data-testid="stMultiSelect"] div:has(> span[data-baseweb="tag"])::-webkit-scrollbar,
    [data-testid="stMultiSelectTagsContainer"]::-webkit-scrollbar {{ width: 8px; }}
    div[data-testid="stMultiSelect"] div:has(> span[data-baseweb="tag"])::-webkit-scrollbar-thumb,
    [data-testid="stMultiSelectTagsContainer"]::-webkit-scrollbar-thumb {{
        background: #C7D3CB; border-radius: 8px;
    }}
    div[data-testid="stMultiSelect"] div:has(> span[data-baseweb="tag"])::-webkit-scrollbar-track,
    [data-testid="stMultiSelectTagsContainer"]::-webkit-scrollbar-track {{ background: transparent; }}

    /* Filter row: every filter box keeps the same height, even when empty. */
    div[data-testid="stHorizontalBlock"] div[data-testid="stMultiSelect"] div[data-baseweb="select"] {{ min-height: 5rem; }}
    div[data-testid="stHorizontalBlock"] div[data-testid="stTextInput"] div[data-baseweb="input"] {{ min-height: 5rem; }}

    div[data-testid="stTabs"] button p {{ font-size: 0.9rem; font-weight: 550; }}
    div[data-testid="stDataFrame"] {{ border: 1px solid {BORDER}; border-radius: 8px; }}
    </style>
    """,
    unsafe_allow_html=True,
)


def card_html(label: str, value_text: str, exact: str, delta: str = "",
              good: bool | None = None, small: bool = False) -> str:
    cls = "kpi-card" + (" kpi-small" if small else "")
    delta_cls = "kpi-delta"
    if delta and good is not None:
        delta_cls += " good" if good else " bad"
    delta_html = f'<div class="{delta_cls}">{delta}</div>' if delta else ""
    return (
        f'<div class="{cls}" title="{exact}">'
        f'<div class="kpi-label">{label}</div>'
        f'<div class="kpi-value">{value_text}</div>'
        f"{delta_html}</div>"
    )


def kpi_row(cards: list[str]) -> None:
    """Render one strip of equal-height KPI cards with a CSS grid."""
    st.markdown(
        '<div class="kpi-grid">' + "".join(cards) + "</div>",
        unsafe_allow_html=True,
    )


def section_label(text: str) -> None:
    st.markdown(f'<div class="section-label">{text}</div>', unsafe_allow_html=True)


# --------------------------------------------------------------------------
# Data loading
# --------------------------------------------------------------------------


def load_csv(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    try:
        return pd.read_csv(path, dtype=str, keep_default_na=False)
    except pd.errors.EmptyDataError:
        return pd.DataFrame()


with st.sidebar:
    st.markdown("### Data source")
    folder = st.text_input("Output folder", value="output", key="data_folder")
    out = Path(folder)
    summary_path = out / "mis_summary.json"
    if not summary_path.exists():
        st.error(f"No mis_summary.json in {out.resolve()}. Run the pipeline first.")
        st.stop()

summary = json.loads(summary_path.read_text(encoding="utf-8"))
months = sorted(summary)
if not months:
    st.warning("mis_summary.json has no months.")
    st.stop()

month = st.sidebar.selectbox(
    "Reporting month",
    months,
    index=len(months) - 1,
    format_func=lambda m: f"{month_label(m)} ({m})",
    key="report_month",
)
st.sidebar.caption(f"{len(summary)} month(s) available in this run")

row = summary[month]
prev_month = months[months.index(month) - 1] if months.index(month) > 0 else None
prev = summary[prev_month] if prev_month else None

# --------------------------------------------------------------------------
# Header
# --------------------------------------------------------------------------

st.markdown('<div class="app-title">Mini MIS Dashboard</div>', unsafe_allow_html=True)
st.markdown(
    f'<div class="app-sub">Period: {month_label(month)} &nbsp;|&nbsp; '
    f'Source: {folder}</div>',
    unsafe_allow_html=True,
)

# --------------------------------------------------------------------------
# KPI strip
# --------------------------------------------------------------------------

section_label("Financial position")
primary = [
    ("Revenue (Net)", "revenue", True),
    ("Expenses (Net)", "expenses", False),
    ("Net Cash Flow", "net_cash_flow", True),
    ("Closing Bank Balance", "closing_bank_balance", True),
]
cards = []
for label, key, higher_is_good in primary:
    value = row[key]
    delta, good = "", None
    if prev is not None:
        diff = float(value) - float(prev[key])
        delta = delta_text(value, prev[key], prev_month,
                           show_pct=key != "net_cash_flow")
        good = (diff >= 0) == higher_is_good
    cards.append(card_html(label, compact(value), exact_rupee(value), delta, good))
kpi_row(cards)

section_label("Working capital and reconciliation")
secondary = [
    ("Receivables Outstanding", "receivables_outstanding", False),
    ("Payables Outstanding", "payables_outstanding", False),
]
cards = []
for label, key, higher_is_good in secondary:
    value = row[key]
    delta, good = "", None
    if prev is not None:
        diff = float(value) - float(prev[key])
        delta = delta_text(value, prev[key], prev_month)
        good = (diff >= 0) == higher_is_good
    cards.append(card_html(label, compact(value), exact_rupee(value), delta, good))
cards.append(
    card_html(
        "Unreconciled Bank Lines",
        f"{int(row['unreconciled_count']):,}",
        f"{int(row['unreconciled_count']):,} bank line(s) with no link",
    )
)
cards.append(
    card_html(
        "Unreconciled Amount",
        compact(row["unreconciled_amount"]),
        exact_rupee(row["unreconciled_amount"]),
    )
)
kpi_row(cards)

tab_overview, tab_exceptions, tab_recon, tab_standard = st.tabs(
    ["MIS Overview", "Exceptions", "Reconciliation Explorer", "Standard Records"]
)

# --------------------------------------------------------------------------
# Tab 1: MIS Overview
# --------------------------------------------------------------------------

with tab_overview:
    idx = months.index(month)
    window = months[max(0, idx - 3): idx + 1]

    left, right = st.columns([3, 2], gap="large")

    with left:
        section_label("Financial trend")
        trend = pd.DataFrame(
            [
                {
                    "Month": month_label(m),
                    "Revenue": float(summary[m]["revenue"]),
                    "Expenses": float(summary[m]["expenses"]),
                    "Net Cash Flow": float(summary[m]["net_cash_flow"]),
                }
                for m in window
            ]
        )
        bars = trend.melt(
            id_vars="Month",
            value_vars=["Revenue", "Expenses"],
            var_name="Metric",
            value_name="Amount",
        )
        base = alt.Chart(bars).encode(
            x=alt.X("Month:N", title=None, sort=trend["Month"].tolist(),
                    axis=alt.Axis(labelAngle=0)),
            xOffset=alt.XOffset("Metric:N", sort=["Revenue", "Expenses"]),
            y=alt.Y("Amount:Q", title=None,
                    axis=alt.Axis(labelExpr=AXIS_CRORE)),
            color=alt.Color(
                "Metric:N",
                scale=alt.Scale(
                    domain=["Revenue", "Expenses"], range=[EMERALD, "#9CB8A9"]
                ),
                legend=alt.Legend(orient="top", title=None),
            ),
            tooltip=[
                alt.Tooltip("Month:N"),
                alt.Tooltip("Metric:N"),
                alt.Tooltip("Amount:Q", format=",.2f"),
            ],
        )
        bar_chart = base.mark_bar(cornerRadiusEnd=3, size=26)
        line = (
            alt.Chart(trend)
            .mark_line(point=alt.OverlayMarkDef(size=55, color="#B45309"), strokeWidth=2.5)
            .encode(
                x=alt.X("Month:N", title=None, sort=trend["Month"].tolist(),
                        axis=alt.Axis(labelAngle=0)),
                y=alt.Y("Net Cash Flow:Q", title=None,
                        axis=alt.Axis(labelExpr=AXIS_CRORE)),
                color=alt.value("#B45309"),
                tooltip=[
                    alt.Tooltip("Month:N"),
                    alt.Tooltip("Net Cash Flow:Q", format=",.2f"),
                ],
            )
        )
        chart = (
            (bar_chart + line)
            .resolve_scale(color="independent")
            .properties(height=290)
            .configure_view(strokeOpacity=0)
            .configure_axis(grid=True, gridColor="#EEF2EF", domain=False, tickColor="#D7E0DA")
        )
        show_chart(chart)

        table = trend.copy()
        for col in ["Revenue", "Expenses", "Net Cash Flow"]:
            table[col] = table[col].map(rupee)
        show_table(table, hide_index=True)
        st.caption("Bars: Revenue and Expenses (net). Line: Net Cash Flow.")

    with right:
        section_label("Top 5 vendors")
        vendors = pd.DataFrame(
            row.get("top_5_vendors", []), columns=["vendor", "net_amount"]
        )
        if vendors.empty:
            st.info("No purchase invoices in this month.")
        else:
            vendors["net_amount"] = vendors["net_amount"].astype(float)
            vendors["label"] = vendors["net_amount"].map(compact)
            chart = (
                alt.Chart(vendors)
                .mark_bar(cornerRadiusEnd=3, color=EMERALD)
                .encode(
                    y=alt.Y("vendor:N", sort="-x", title=None,
                            axis=alt.Axis(labelLimit=230)),
                    x=alt.X("net_amount:Q", title=None,
                            axis=alt.Axis(labelExpr=AXIS_CRORE,
                                          gridColor="#EEF2EF")),
                    tooltip=[
                        alt.Tooltip("vendor:N", title="Vendor"),
                        alt.Tooltip("net_amount:Q", title="Net amount",
                                    format=",.2f"),
                    ],
                )
                .properties(height=290)
                .configure_view(strokeOpacity=0)
            )
            show_chart(chart)
            table = vendors[["vendor", "net_amount"]].copy()
            table["net_amount"] = table["net_amount"].map(rupee)
            show_table(
                table.rename(columns={"vendor": "Vendor", "net_amount": "Net Amount"}),
                hide_index=True,
            )

# --------------------------------------------------------------------------
# Tab 2: Exceptions
# --------------------------------------------------------------------------

with tab_exceptions:
    exceptions = load_csv(out / "exceptions.csv")
    if exceptions is None:
        st.info("No exceptions.csv in this output folder.")
    elif exceptions.empty:
        st.success("No exceptions in this run.")
    else:
        exc_types = ["unmatched", "duplicate", "amount_mismatch", "needs_review"]
        counts = exceptions["exception_type"].value_counts()
        kpi_row([
            card_html(
                name.replace("_", " ").title(),
                f"{int(counts.get(name, 0)):,}",
                f"{int(counts.get(name, 0)):,} exception(s) of type {name}",
                small=True,
            )
            for name in exc_types
        ])

        section_label("Filter exceptions")
        f1, f2, f3 = st.columns([2, 2, 3])
        with f1:
            picked_types = st.multiselect(
                "Exception type", sorted(exceptions["exception_type"].unique()),
                key="exc_type",
                default=sorted(exceptions["exception_type"].unique()),
            )
        with f2:
            picked_sources = st.multiselect(
                "Source", sorted(exceptions["source"].unique()),
                key="exc_source",
                default=sorted(exceptions["source"].unique()),
            )
        with f3:
            query = st.text_input(
                "Search record id or note", placeholder="e.g. T26071700170, ECS, RTGS",
                key="exc_query",
            )

        view = exceptions[
            exceptions["exception_type"].isin(picked_types)
            & exceptions["source"].isin(picked_sources)
        ]
        if query.strip():
            mask = (
                view["record_id"].str.contains(query.strip(), case=False, regex=False)
                | view["note"].str.contains(query.strip(), case=False, regex=False)
            )
            view = view[mask]

        st.caption(f"Showing {len(view):,} of {len(exceptions):,} exception rows")
        show_table(
            view.rename(
                columns={
                    "source": "Source",
                    "record_id": "Record ID",
                    "exception_type": "Exception",
                    "note": "Note",
                }
            ),
            hide_index=True,
        )

# --------------------------------------------------------------------------
# Tab 3: Reconciliation Explorer
# --------------------------------------------------------------------------

with tab_recon:
    matches = load_csv(out / "matches.csv")
    if matches is None:
        st.info("No matches.csv in this output folder.")
    elif matches.empty:
        st.info("No match links in this run.")
    else:
        types = matches["match_type"].value_counts()
        total = len(matches)
        cards = []
        for name in ["all", "exact", "fuzzy", "review"]:
            count = total if name == "all" else int(types.get(name, 0))
            label = "Total Links" if name == "all" else f"{name.title()} Links"
            cards.append(
                card_html(label, f"{count:,}",
                          f"{count:,} rows with match_type={name}", small=True)
            )
        kpi_row(cards)

        section_label("Trace a link")
        f1, f2 = st.columns([2, 3])
        with f1:
            picked = st.multiselect(
                "Match type", sorted(matches["match_type"].unique()),
                key="match_type",
                default=sorted(matches["match_type"].unique()),
            )
        with f2:
            query = st.text_input(
                "Search match id, left id or right id",
                placeholder="e.g. M00001, 9000045124, RCT-0411",
                key="match_query",
            )

        view = matches[matches["match_type"].isin(picked)]
        if query.strip():
            q = query.strip()
            mask = (
                view["match_id"].str.contains(q, case=False, regex=False)
                | view["left_id"].str.contains(q, case=False, regex=False)
                | view["right_id"].str.contains(q, case=False, regex=False)
            )
            view = view[mask]

        st.caption(f"Showing {len(view):,} of {len(matches):,} links")
        display = view.rename(
            columns={
                "match_id": "Match ID",
                "left_source": "Left Source",
                "left_id": "Left ID",
                "right_source": "Right Source",
                "right_id": "Right ID",
                "match_type": "Type",
                "confidence": "Confidence",
                "reason": "Reason",
            }
        )
        show_table(display, hide_index=True)

# --------------------------------------------------------------------------
# Tab 4: Standard Records (bonus)
# --------------------------------------------------------------------------

records = load_csv(out / "standard_records.csv")

with tab_standard:
    if records is None:
        st.info("No standard_records.csv in this output folder. Run with --rules to create it.")
    elif records.empty:
        st.info("standard_records.csv has no rows.")
    else:
        section_label("Records by category")
        category_counts = (
            records["category"].replace("", "(none)").value_counts().rename_axis("category")
            .reset_index(name="records")
        )
        left, right = st.columns([3, 2], gap="large")
        with left:
            chart = (
                alt.Chart(category_counts)
                .mark_bar(cornerRadiusEnd=3, color=EMERALD)
                .encode(
                    y=alt.Y("category:N", sort="-x", title=None,
                            axis=alt.Axis(labelLimit=220)),
                    x=alt.X("records:Q", title="Records",
                            axis=alt.Axis(format="d", gridColor="#EEF2EF")),
                    tooltip=[
                        alt.Tooltip("category:N", title="Category"),
                        alt.Tooltip("records:Q", title="Records"),
                    ],
                )
                .properties(height=max(220, 30 * len(category_counts)))
                .configure_view(strokeOpacity=0)
            )
            show_chart(chart)
        with right:
            table = category_counts.rename(
                columns={"category": "Category", "records": "Records"}
            )
            show_table(table, hide_index=True)
            st.caption(f"{len(records):,} standard records in this run")

        section_label("Filter standard records")
        f1, f2, f3 = st.columns(3)
        with f1:
            picked_sources = st.multiselect(
                "Source", sorted(records["source"].unique()),
                key="std_source",
                default=sorted(records["source"].unique()),
            )
        with f2:
            picked_categories = st.multiselect(
                "Category", sorted(records["category"].replace("", "(none)").unique()),
                key="std_category",
                default=sorted(records["category"].replace("", "(none)").unique()),
            )
        with f3:
            flag_values = sorted(
                {f for f in records["flags"].fillna("").unique() if f}
            )
            picked_flags = st.multiselect("Flags", flag_values, default=[], key="std_flags")

        view = records[
            records["source"].isin(picked_sources)
            & records["category"].replace("", "(none)").isin(picked_categories)
        ]
        if picked_flags:
            view = view[view["flags"].fillna("").isin(picked_flags)]

        st.caption(f"Showing {len(view):,} of {len(records):,} records")
        show_table(
            view.rename(
                columns={
                    "source": "Source",
                    "source_id": "Source ID",
                    "txn_date": "Date",
                    "party_id": "Party ID",
                    "direction": "Direction",
                    "amount": "Amount",
                    "category": "Category",
                    "reference": "Reference",
                    "flags": "Flags",
                }
            ),
            hide_index=True,
        )
