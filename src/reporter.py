"""reporter.py — 공사이행보증서 실무용 통합 산출물 생성기.

월간/분기 수집 결과를 두 트랙(체결계약 / 입찰공고 파이프라인)으로 정리하여
다음 4종의 산출물을 생성한다:
  1. output/all_contracts_{label}.csv         — 전체 소스 통합 100억↑ 체결 공사계약
  2. output/all_notices_pipeline_{label}.csv  — 전체 소스 통합 100억↑ 공사 입찰공고(+누적 낙찰·계약 조인)
     (하위 호환을 위해 output/all_joined_{label}.csv 도 동일 내용으로 저장)
  3. output/procurement_summary_{label}.xlsx  — 4시트 엑셀 리포트 (요약 / 체결계약 / 파이프라인 / 미공개)
  4. output/summary_{label}.md                — GitHub Actions Step Summary용 마크다운 요약
"""
import logging
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .guarantee_classifier import TIER_ORDER, effective_contract_price

logger = logging.getLogger(__name__)

CONTRACT_REPORT_COLS = [
    "guarantee_tier",
    "guarantee_reason",
    "source",
    "contracted_at",
    "demand_inst",
    "contract_name",
    "contract_price",
    "total_contract_price",
    "effective_price",
    "is_long_term",
    "contract_method",
    "contract_status",
    "contract_ord",
    "is_joint_contract",
    "contractor_name",
    "contractor_bizno",
    "joint_contractors",
    "start_date",
    "end_date",
    "contract_period",
    "contract_no",
    "notice_no",
]

PIPELINE_REPORT_COLS = [
    "guarantee_tier",
    "guarantee_reason",
    "source",
    "notice_no",
    "notice_rev",
    "demand_inst",
    "notice_inst",
    "title",
    "construction_type",
    "bid_method",
    "is_long_term_continuing",
    "estimated_price",
    "posted_at",
    "bid_open_at",
    "status",
    "winner_name",
    "winner_biz_no",
    "award_price",
    "award_rate",
    "expect_price",
    "contract_name",
    "contract_price",
    "contracted_at",
    "contractor_name",
    "start_date",
    "end_date",
    "notice_url",
    "zone_hq",
    "license_conditions",
    "vendor_restrictions",
]

UNPRICED_REPORT_COLS = [
    "source",
    "notice_no",
    "demand_inst",
    "notice_inst",
    "title",
    "construction_type",
    "bid_method",
    "is_long_term_continuing",
    "posted_at",
    "bid_open_at",
    "status",
    "notice_url",
]

_PRICE_COLUMNS = {
    "contract_price",
    "total_contract_price",
    "effective_price",
    "estimated_price",
    "award_price",
    "expect_price",
}

_HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
_HEADER_FONT = Font(color="FFFFFF", bold=True)
_TIER_FILLS = {
    "의무(법정)": PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid"),
    "유력(선택)": PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid"),
}


def _ensure_cols(df: pd.DataFrame, cols: List[str]) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=cols)
    out = df.copy()
    for c in cols:
        if c not in out.columns:
            out[c] = None
    return out[cols]


def prepare_contracts_df(contracts: List[dict]) -> pd.DataFrame:
    """계약 목록을 실질규모 계산 + 보증등급·금액순으로 정렬된 DataFrame으로 변환."""
    if not contracts:
        return pd.DataFrame(columns=CONTRACT_REPORT_COLS)
    enriched = []
    for c in contracts:
        row = dict(c)
        row["effective_price"] = effective_contract_price(row)
        enriched.append(row)
    df = pd.DataFrame(enriched)
    df = _ensure_cols(df, CONTRACT_REPORT_COLS)
    df["_tier_rank"] = df["guarantee_tier"].map(lambda x: TIER_ORDER.get(x, 99))
    df["_eff_sort"] = pd.to_numeric(df["effective_price"], errors="coerce").fillna(0)
    df = df.sort_values(
        by=["_tier_rank", "_eff_sort"], ascending=[True, False]
    ).drop(columns=["_tier_rank", "_eff_sort"]).reset_index(drop=True)
    return df


def prepare_pipeline_df(joined_frames: List[pd.DataFrame]) -> pd.DataFrame:
    """소스별 공고 조인 DataFrame들을 통합하고 보증등급·추정가격순으로 정렬."""
    non_empty = [f for f in joined_frames if f is not None and not f.empty]
    if not non_empty:
        return pd.DataFrame(columns=PIPELINE_REPORT_COLS)
    df = pd.concat(non_empty, ignore_index=True)
    df = _ensure_cols(df, PIPELINE_REPORT_COLS)
    df["_tier_rank"] = df["guarantee_tier"].map(lambda x: TIER_ORDER.get(x, 99))
    df["_ep_sort"] = pd.to_numeric(df["estimated_price"], errors="coerce").fillna(0)
    df = df.sort_values(
        by=["_tier_rank", "_ep_sort"], ascending=[True, False]
    ).drop(columns=["_tier_rank", "_ep_sort"]).reset_index(drop=True)
    return df


def prepare_unpriced_df(unpriced: List[dict]) -> pd.DataFrame:
    if not unpriced:
        return pd.DataFrame(columns=UNPRICED_REPORT_COLS)
    df = pd.DataFrame(unpriced)
    df = _ensure_cols(df, UNPRICED_REPORT_COLS)
    return df.drop_duplicates(subset=["source", "notice_no"]).reset_index(drop=True)


def _fmt_eok(amount: Optional[float]) -> str:
    if amount is None or pd.isna(amount):
        return "-"
    return f"{amount / 100_000_000:,.1f}억"


def _style_sheet(ws, df: pd.DataFrame) -> None:
    """엑셀 시트에 헤더 스타일, 숫자 서식, 열 너비 자동 조정, 필터, 틀 고정 적용."""
    ws.freeze_panes = "A2"
    if ws.max_row >= 1 and ws.max_column >= 1:
        ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{ws.max_row}"

    col_names = list(df.columns)
    for col_idx, name in enumerate(col_names, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")

        max_len = len(str(name))
        is_price = name in _PRICE_COLUMNS
        is_tier = name == "guarantee_tier"

        for row_idx in range(2, ws.max_row + 1):
            c = ws.cell(row=row_idx, column=col_idx)
            if is_price and isinstance(c.value, (int, float)):
                c.number_format = "#,##0"
            if is_tier and c.value in _TIER_FILLS:
                c.fill = _TIER_FILLS[c.value]
            val_len = len(str(c.value or ""))
            if val_len > max_len:
                max_len = val_len

        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 4, 10), 48)


def generate_reports(
    contracts: List[dict],
    joined_frames: List[pd.DataFrame],
    unpriced: List[dict],
    run_summary: List[dict],
    output_dir: str,
    label: str,
    period_str: str,
) -> Dict[str, str]:
    """통합 CSV 3종(계약/파이프라인/호환 joined) + 엑셀 + 마크다운 요약을 생성한다."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    contracts_df = prepare_contracts_df(contracts)
    pipeline_df = prepare_pipeline_df(joined_frames)
    unpriced_df = prepare_unpriced_df(unpriced)

    paths: Dict[str, str] = {}

    # 1) 통합 체결계약 CSV
    contracts_path = out / f"all_contracts_{label}.csv"
    contracts_df.to_csv(contracts_path, index=False, encoding="utf-8-sig")
    paths["all_contracts_csv"] = str(contracts_path)

    # 2) 통합 입찰공고 파이프라인 CSV (+ 하위호환 all_joined CSV)
    pipeline_path = out / f"all_notices_pipeline_{label}.csv"
    joined_compat_path = out / f"all_joined_{label}.csv"
    pipeline_df.to_csv(pipeline_path, index=False, encoding="utf-8-sig")
    pipeline_df.to_csv(joined_compat_path, index=False, encoding="utf-8-sig")
    paths["all_notices_pipeline_csv"] = str(pipeline_path)
    paths["all_joined_csv"] = str(joined_compat_path)

    # 3) 4시트 엑셀 리포트
    xlsx_path = out / f"procurement_summary_{label}.xlsx"
    _write_excel(xlsx_path, contracts_df, pipeline_df, unpriced_df, run_summary, period_str)
    paths["summary_xlsx"] = str(xlsx_path)

    # 4) Markdown 요약 (GitHub Actions Step Summary용)
    md_path = out / f"summary_{label}.md"
    md_text = _build_markdown(contracts_df, pipeline_df, unpriced_df, run_summary, period_str)
    md_path.write_text(md_text, encoding="utf-8")
    paths["summary_md"] = str(md_path)

    logger.info(
        "통합 리포트 생성 완료: 체결계약=%d건, 공고파이프라인=%d건, 금액미공개=%d건 → %s",
        len(contracts_df), len(pipeline_df), len(unpriced_df), xlsx_path,
    )
    return paths


def _write_excel(
    xlsx_path: Path,
    contracts_df: pd.DataFrame,
    pipeline_df: pd.DataFrame,
    unpriced_df: pd.DataFrame,
    run_summary: List[dict],
    period_str: str,
) -> None:
    def _sum_col(df: pd.DataFrame, col: str, mask=None) -> int:
        if df.empty or col not in df.columns:
            return 0
        sub = df[mask] if mask is not None else df
        return int(pd.to_numeric(sub[col], errors="coerce").fillna(0).sum())

    c_mand_mask = (contracts_df["guarantee_tier"] == "의무(법정)") if not contracts_df.empty else None
    c_opt_mask = (contracts_df["guarantee_tier"] == "유력(선택)") if not contracts_df.empty else None
    n_mand_mask = (pipeline_df["guarantee_tier"] == "의무(법정)") if not pipeline_df.empty else None
    n_opt_mask = (pipeline_df["guarantee_tier"] == "유력(선택)") if not pipeline_df.empty else None

    kpi_rows = [
        {"항목": "수집 기간", "건수": "-", "금액(원)": None, "금액(억원)": period_str},
        {
            "항목": "[체결계약] 의무(법정) — 300억↑·대형공사",
            "건수": int(c_mand_mask.sum()) if c_mand_mask is not None else 0,
            "금액(원)": _sum_col(contracts_df, "effective_price", c_mand_mask),
            "금액(억원)": _fmt_eok(_sum_col(contracts_df, "effective_price", c_mand_mask)),
        },
        {
            "항목": "[체결계약] 유력(선택) — 100억~300억 경쟁",
            "건수": int(c_opt_mask.sum()) if c_opt_mask is not None else 0,
            "금액(원)": _sum_col(contracts_df, "effective_price", c_opt_mask),
            "금액(억원)": _fmt_eok(_sum_col(contracts_df, "effective_price", c_opt_mask)),
        },
        {
            "항목": "[체결계약] 전체 100억↑ 공사계약",
            "건수": len(contracts_df),
            "금액(원)": _sum_col(contracts_df, "effective_price"),
            "금액(억원)": _fmt_eok(_sum_col(contracts_df, "effective_price")),
        },
        {
            "항목": "[입찰공고] 의무(법정) — 300억↑·대형공사",
            "건수": int(n_mand_mask.sum()) if n_mand_mask is not None else 0,
            "금액(원)": _sum_col(pipeline_df, "estimated_price", n_mand_mask),
            "금액(억원)": _fmt_eok(_sum_col(pipeline_df, "estimated_price", n_mand_mask)),
        },
        {
            "항목": "[입찰공고] 유력(선택) — 100억~300억 경쟁",
            "건수": int(n_opt_mask.sum()) if n_opt_mask is not None else 0,
            "금액(원)": _sum_col(pipeline_df, "estimated_price", n_opt_mask),
            "금액(억원)": _fmt_eok(_sum_col(pipeline_df, "estimated_price", n_opt_mask)),
        },
        {
            "항목": "[입찰공고] 전체 파이프라인 (취소 제외)",
            "건수": len(pipeline_df),
            "금액(원)": _sum_col(pipeline_df, "estimated_price"),
            "금액(억원)": _fmt_eok(_sum_col(pipeline_df, "estimated_price")),
        },
        {
            "항목": "[참고] 금액미공개 공사공고",
            "건수": len(unpriced_df),
            "금액(원)": None,
            "금액(억원)": "-",
        },
    ]
    kpi_df = pd.DataFrame(kpi_rows)
    src_df = pd.DataFrame(run_summary) if run_summary else pd.DataFrame(
        columns=["source", "status", "notices_100b", "contracts_100b", "unpriced", "note"]
    )

    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        kpi_df.to_excel(writer, sheet_name="요약", index=False, startrow=0)
        start_src = len(kpi_df) + 3
        src_df.to_excel(writer, sheet_name="요약", index=False, startrow=start_src)

        contracts_df.to_excel(writer, sheet_name="체결계약(100억↑)", index=False)
        pipeline_df.to_excel(writer, sheet_name="입찰공고_파이프라인(100억↑)", index=False)
        unpriced_df.to_excel(writer, sheet_name="금액미공개_공사공고", index=False)

        wb = writer.book
        _style_sheet(wb["체결계약(100억↑)"], contracts_df)
        _style_sheet(wb["입찰공고_파이프라인(100억↑)"], pipeline_df)
        _style_sheet(wb["금액미공개_공사공고"], unpriced_df)

        ws_sum = wb["요약"]
        for col_idx in range(1, 5):
            cell = ws_sum.cell(row=1, column=col_idx)
            cell.fill = _HEADER_FILL
            cell.font = _HEADER_FONT
        for row_idx in range(2, len(kpi_df) + 2):
            c = ws_sum.cell(row=row_idx, column=3)
            if isinstance(c.value, (int, float)):
                c.number_format = "#,##0"
        ws_sum.column_dimensions["A"].width = 42
        ws_sum.column_dimensions["B"].width = 14
        ws_sum.column_dimensions["C"].width = 20
        ws_sum.column_dimensions["D"].width = 24
        ws_sum.column_dimensions["E"].width = 14
        ws_sum.column_dimensions["F"].width = 40


def _build_markdown(
    contracts_df: pd.DataFrame,
    pipeline_df: pd.DataFrame,
    unpriced_df: pd.DataFrame,
    run_summary: List[dict],
    period_str: str,
) -> str:
    def _cnt_sum(df: pd.DataFrame, col: str, tier: Optional[str] = None):
        if df.empty:
            return 0, 0
        sub = df[df["guarantee_tier"] == tier] if tier else df
        total = int(pd.to_numeric(sub[col], errors="coerce").fillna(0).sum())
        return len(sub), total

    c_all_n, c_all_s = _cnt_sum(contracts_df, "effective_price")
    c_m_n, c_m_s = _cnt_sum(contracts_df, "effective_price", "의무(법정)")
    c_o_n, c_o_s = _cnt_sum(contracts_df, "effective_price", "유력(선택)")
    n_all_n, n_all_s = _cnt_sum(pipeline_df, "estimated_price")
    n_m_n, n_m_s = _cnt_sum(pipeline_df, "estimated_price", "의무(법정)")
    n_o_n, n_o_s = _cnt_sum(pipeline_df, "estimated_price", "유력(선택)")

    lines = [
        f"## 공사이행보증서 대상 수집 요약 ({period_str})",
        "",
        "### 핵심 지표",
        "| 구분 | 건수 | 합계 규모 |",
        "|---|---:|---:|",
        f"| **체결계약 — 의무(법정, 300억↑·대형)** | {c_m_n}건 | {_fmt_eok(c_m_s)} |",
        f"| **체결계약 — 유력(선택, 100~300억)** | {c_o_n}건 | {_fmt_eok(c_o_s)} |",
        f"| **체결계약 전체 (100억↑)** | **{c_all_n}건** | **{_fmt_eok(c_all_s)}** |",
        f"| 입찰공고 파이프라인 — 의무(법정) | {n_m_n}건 | {_fmt_eok(n_m_s)} |",
        f"| 입찰공고 파이프라인 — 유력(선택) | {n_o_n}건 | {_fmt_eok(n_o_s)} |",
        f"| 입찰공고 파이프라인 전체 (취소 제외) | {n_all_n}건 | {_fmt_eok(n_all_s)} |",
        f"| 금액미공개 공사공고 | {len(unpriced_df)}건 | - |",
        "",
    ]

    if not contracts_df.empty:
        lines.extend([
            "### 주요 체결계약 상위 15건",
            "| 보증등급 | 소스 | 발주처 | 계약명 | 실질계약액 | 대표시공사 | 체결일 |",
            "|---|---|---|---|---:|---|---|",
        ])
        for _, r in contracts_df.head(15).iterrows():
            name = str(r.get("contract_name") or "").replace("|", "/")[:45]
            inst = str(r.get("demand_inst") or "").replace("|", "/")[:22]
            corp = str(r.get("contractor_name") or "-").replace("|", "/")[:18]
            eff = _fmt_eok(r.get("effective_price"))
            dt = str(r.get("contracted_at") or "-")[:10]
            lines.append(
                f"| {r.get('guarantee_tier') or '-'} | {r.get('source')} | {inst} | {name} | {eff} | {corp} | {dt} |"
            )
        lines.append("")

    if run_summary:
        lines.extend([
            "### 소스별 수집 현황",
            "| 소스 | 상태 | 공고(100억↑) | 체결계약(100억↑) | 미공개 | 비고 |",
            "|---|---|---:|---:|---:|---|",
        ])
        for s in run_summary:
            note = str(s.get("note") or "").replace("|", "/").replace("\n", " ")[:80]
            lines.append(
                f"| {s.get('source')} | {s.get('status')} | {s.get('notices_100b', 0)} | "
                f"{s.get('contracts_100b', 0)} | {s.get('unpriced', 0)} | {note} |"
            )
        lines.append("")

    return "\n".join(lines)
