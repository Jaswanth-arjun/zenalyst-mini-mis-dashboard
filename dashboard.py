"""One-page MIS dashboard for the Zenalyst mini MIS.

Run it with:
    streamlit run dashboard.py

It reads the files the pipeline writes (mis_summary.json, exceptions.csv,
matches.csv) from the folder you point it at, so the numbers on screen are
exactly the numbers in the output files.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import streamlit as st

st.set_page_config(page_title="Mini MIS Dashboard", page_icon="📊", layout="wide")


def money(value: float) -> str:
    """Indian-style short money label (lakh / crore)."""
    value = float(value)
    sign = "-" if value < 0 else ""
    value = abs(value)
    if value >= 1_00_00_000:
        return f"{sign}₹{value / 1_00_00_000:,.2f} Cr"
    if value >= 1_00_000:
        return f"{sign}₹{value / 1_00_000:,.2f} L"
    return f"{sign}₹{value:,.0f}"


def rupee(value: float) -> str:
    return f"₹{float(value):,.2f}"


st.title("📊 Zenalyst · Mini MIS Dashboard")
st.caption("Reconciliation of SAP invoices, Tally vouchers and the bank statement.")

with st.sidebar:
    st.header("Data")
    folder = st.text_input("Output folder", value="output")
    out = Path(folder)
    if not (out / "mis_summary.json").exists():
        st.error(f"No mis_summary.json in {out.resolve()}. Run the pipeline first.")
        st.stop()

summary = json.loads((out / "mis_summary.json").read_text(encoding="utf-8"))
months = sorted(summary)
month = st.sidebar.selectbox("Month", months, index=len(months) - 1)
st.sidebar.caption(f"{len(summary)} month(s) in this run")

row = summary[month]

st.subheader(f"Month: {month}")

cols = st.columns(4)
cols[0].metric("Revenue (net)", money(row["revenue"]), help=rupee(row["revenue"]))
cols[1].metric("Expenses (net)", money(row["expenses"]), help=rupee(row["expenses"]))
cols[2].metric("Net cash flow", money(row["net_cash_flow"]), help=rupee(row["net_cash_flow"]))
cols[3].metric("Closing bank balance", money(row["closing_bank_balance"]),
              help=rupee(row["closing_bank_balance"]))

cols = st.columns(4)
cols[0].metric("Receivables outstanding", money(row["receivables_outstanding"]),
               help=rupee(row["receivables_outstanding"]))
cols[1].metric("Payables outstanding", money(row["payables_outstanding"]),
               help=rupee(row["payables_outstanding"]))
cols[2].metric("Unreconciled bank lines", row["unreconciled_count"])
cols[3].metric("Unreconciled amount", money(row["unreconciled_amount"]),
               help=rupee(row["unreconciled_amount"]))

left, right = st.columns([1, 1])

with left:
    st.markdown("**Top 5 vendors this month**")
    vendors = pd.DataFrame(row.get("top_5_vendors", []), columns=["vendor", "net_amount"])
    if vendors.empty:
        st.info("No purchase invoices in this month.")
    else:
        st.dataframe(
            vendors.rename(columns={"vendor": "Vendor", "net_amount": "Net amount (₹)"}),
            hide_index=True, use_container_width=True,
        )

with right:
    st.markdown("**Trend (last 3 months)**")
    start = max(0, months.index(month) - 2)
    window = months[start:months.index(month) + 1][-3:]
    trend = pd.DataFrame(
        {
            "month": window,
            "Revenue": [summary[m]["revenue"] for m in window],
            "Expenses": [summary[m]["expenses"] for m in window],
            "Net cash flow": [summary[m]["net_cash_flow"] for m in window],
        }
    ).set_index("month")
    st.bar_chart(trend[["Revenue", "Expenses"]])
    st.dataframe(
        trend.map(lambda v: f"{v:,.2f}"),
        use_container_width=True,
    )

st.divider()
st.subheader("Exceptions")
exc_path = out / "exceptions.csv"
if exc_path.exists():
    exceptions = pd.read_csv(exc_path)
    if exceptions.empty:
        st.success("No exceptions.")
    else:
        picked = st.multiselect("Filter by type", sorted(exceptions["exception_type"].unique()),
                                default=sorted(exceptions["exception_type"].unique()))
        view = exceptions[exceptions["exception_type"].isin(picked)]
        st.dataframe(view, hide_index=True, use_container_width=True)
        st.caption(f"{len(view)} of {len(exceptions)} exception rows")
else:
    st.info("No exceptions.csv in this output folder.")

with st.expander("How these figures are calculated"):
    st.markdown(
        "- **Revenue / Expenses**: net (pre-GST) amount of SAP sales / purchase invoices "
        "posted in the month.\n"
        "- **Net cash flow**: bank credits minus bank debits in the month.\n"
        "- **Closing balance**: balance on the last bank line of the month.\n"
        "- **Receivables / payables**: gross amount of invoices not fully settled by Tally "
        "vouchers dated on or before month end.\n"
        "- **Unreconciled**: bank lines up to month end with no link to the books."
    )
