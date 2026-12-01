"""The CI fixture gate skips only tests that read machine-local paths."""

from pathlib import Path

from tests.ci_fixtures import STALE_DB_NODEIDS, fixture_dependencies

ROOT = Path(__file__).resolve().parents[1]


def test_batch236_json_gate_is_separate_from_unit_tests() -> None:
    deps = fixture_dependencies(ROOT / "tests/data/test_filings_batch236.py")
    assert "test_continuation_after_wrapped_opener" not in deps
    assert "test_tail_truncation_clause" not in deps
    assert deps["test_gate_explainable_bmy_2025_03_31"] == {"guidance_json"}
    assert deps["test_gate_explainable_carr_2026_09_30"] == {"guidance_json"}


def test_batch190_shipped_exhibit_pin_does_not_need_the_cache() -> None:
    deps = fixture_dependencies(ROOT / "tests/data/test_filings_batch190.py")
    assert "test_compact_period_fragments_are_not_data_rows" not in deps
    assert "test_ajg_q4_extraction_unchanged" not in deps


def test_batch259_synthetic_tests_do_not_need_the_cache() -> None:
    deps = fixture_dependencies(ROOT / "tests/data/test_filings_batch259.py")
    assert "test_bullet_run_serves_all_ten_bullets" not in deps
    assert "test_prose_lede_keeps_six_line_cap" not in deps
    assert "test_chd_q1_2024_real_exhibit_serves_ten_bullets" not in deps
    assert deps["test_chd_q3_2025_real_exhibit_serves_ten_bullets"] == {"blast_html"}
    assert deps["test_el_q3_2025_real_exhibit_no_heading_leak"] == {"blast_html"}


def test_dal_2024_pin_uses_shipped_exhibit_sibling_quarter_does_not() -> None:
    deps = fixture_dependencies(ROOT / "tests/data/test_filings_batch217.py")
    assert "test_dal_q4_2024_guidance_drops_wrapped_heading" not in deps
    assert deps["test_dal_q2_2025_guidance_unchanged"] == {"blast_html"}


def test_stale_db_list_leaves_passing_snapshot_checks_alone() -> None:
    assert (
        "tests/data/test_batch300_repairs.py::test_etr_googl_awk_stored_labels_unchanged"
        not in STALE_DB_NODEIDS
    )
    assert (
        "tests/data/test_freshness_batch291.py::test_delisted_ticker_resolves_via_stored_mapping"
        not in STALE_DB_NODEIDS
    )
    assert len(STALE_DB_NODEIDS) == 30
