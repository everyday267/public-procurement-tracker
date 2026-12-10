"""reporter.py 단위 테스트 — 통합 계약 CSV, 파이프라인 CSV, 4시트 Excel, Markdown 요약."""
from pathlib import Path

import openpyxl
import pandas as pd

from src.reporter import generate_reports


def test_generate_reports_creates_all_outputs(tmp_path):
    contracts = [
        {
            "source": "lh",
            "contract_no": "LH-1",
            "contract_name": "○○지구 아파트 건설공사",
            "contract_price": 18_000_000_000,
            "total_contract_price": None,
            "contracted_at": "2026-06-10",
            "demand_inst": "한국토지주택공사",
            "contractor_name": "A건설",
            "guarantee_tier": "유력(선택)",
            "guarantee_reason": "계약액 100억~300억",
            "contract_ord": 0,
            "is_joint_contract": False,
        },
        {
            "source": "g2b",
            "contract_no": "G2B-1",
            "contract_name": "고속철도 노반신설공사(1차)",
            "contract_price": 5_000_000_000,
            "total_contract_price": 48_000_000_000,
            "contracted_at": "2026-06-15",
            "demand_inst": "국가철도공단",
            "contractor_name": "현대건설(주)",
            "joint_contractors": "현대건설(주)(60%), 대우건설(주)(40%)",
            "guarantee_tier": "의무(법정)",
            "guarantee_reason": "총계약/계약액 300억↑ + 장기계속/계속비",
            "contract_ord": 0,
            "is_joint_contract": True,
        },
    ]
    joined_df = pd.DataFrame([
        {
            "source": "g2b",
            "notice_no": "N1",
            "title": "대형 교량 건설공사",
            "estimated_price": 35_000_000_000,
            "guarantee_tier": "의무(법정)",
            "guarantee_reason": "추정가격 300억↑",
            "demand_inst": "국토교통부",
        }
    ])
    unpriced = [
        {
            "source": "kepco",
            "notice_no": "K-U1",
            "title": "변전소 신설공사",
            "demand_inst": "한국전력공사",
            "posted_at": "2026-06-02",
        }
    ]
    run_summary = [
        {"source": "g2b", "status": "success", "notices_100b": 1, "contracts_100b": 1, "unpriced": 0, "note": ""},
        {"source": "lh", "status": "success", "notices_100b": 0, "contracts_100b": 1, "unpriced": 0, "note": ""},
    ]

    paths = generate_reports(
        contracts=contracts,
        joined_frames=[joined_df],
        unpriced=unpriced,
        run_summary=run_summary,
        output_dir=str(tmp_path),
        label="202606",
        period_str="2026-06-01 ~ 2026-06-30",
    )

    for key in ("all_contracts_csv", "all_notices_pipeline_csv", "all_joined_csv", "summary_xlsx", "summary_md"):
        assert Path(paths[key]).is_file(), f"missing {key}"

    # 계약 정렬 확인: 의무(법정)가 유력(선택)보다 먼저 나와야 함
    cdf = pd.read_csv(paths["all_contracts_csv"])
    assert list(cdf["guarantee_tier"]) == ["의무(법정)", "유력(선택)"]
    assert list(cdf["effective_price"]) == [48_000_000_000, 18_000_000_000]

    # 엑셀 4개 시트 확인
    wb = openpyxl.load_workbook(paths["summary_xlsx"])
    assert wb.sheetnames == [
        "요약",
        "체결계약(100억↑)",
        "입찰공고_파이프라인(100억↑)",
        "금액미공개_공사공고",
    ]
    assert wb["체결계약(100억↑)"].max_row == 3  # 헤더 + 2건

    # 마크다운 요약 내용 확인
    md = Path(paths["summary_md"]).read_text(encoding="utf-8")
    assert "2026-06-01 ~ 2026-06-30" in md
    assert "고속철도 노반신설공사" in md
    assert "의무(법정)" in md
