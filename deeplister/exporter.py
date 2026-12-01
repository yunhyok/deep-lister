"""Streaming, formula-safe, atomic Excel (.xlsx) exporter for DeepLister."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .models import SOURCE_LABELS, FileEntry, ScanResult, format_datetime, format_size
from .spd_analysis import SpdRunRow, SpdSimulationRow, build_spd_analysis

# Excel allows 1,048,576 rows per sheet (1 header + 1,048,575 data rows)
MAX_DATA_ROWS_PER_SHEET = 1_048_575

# Characters that Excel may interpret as formula prefixes
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

HEADER_FILL = PatternFill(start_color="2B4C7E", end_color="2B4C7E", fill_type="solid")
SPD_HEADER_FILL = PatternFill(start_color="1F5A4C", end_color="1F5A4C", fill_type="solid")
SPD_RUN_HEADER_FILL = PatternFill(start_color="3A4F7A", end_color="3A4F7A", fill_type="solid")
SUBHEADER_FILL = PatternFill(start_color="386CB0", end_color="386CB0", fill_type="solid")
ZEBRA_FILL = PatternFill(start_color="F5F7FA", end_color="F5F7FA", fill_type="solid")
SUMMARY_KEY_FILL = PatternFill(start_color="EBF0F7", end_color="EBF0F7", fill_type="solid")
WARN_HEADER_FILL = PatternFill(start_color="8C3D2B", end_color="8C3D2B", fill_type="solid")

HEADER_FONT = Font(name="Segoe UI", size=10, bold=True, color="FFFFFF")
BODY_FONT = Font(name="Segoe UI", size=10, color="1E2229")
BOLD_FONT = Font(name="Segoe UI", size=10, bold=True, color="1E2229")
TITLE_FONT = Font(name="Segoe UI", size=13, bold=True, color="2B4C7E")

THIN_BORDER = Border(
    left=Side(style="thin", color="D5DCE6"),
    right=Side(style="thin", color="D5DCE6"),
    top=Side(style="thin", color="D5DCE6"),
    bottom=Side(style="thin", color="D5DCE6"),
)

ALIGN_LEFT = Alignment(horizontal="left", vertical="center")
ALIGN_CENTER = Alignment(horizontal="center", vertical="center")
ALIGN_RIGHT = Alignment(horizontal="right", vertical="center")
ALIGN_MAP = {"left": ALIGN_LEFT, "center": ALIGN_CENTER, "right": ALIGN_RIGHT}

COLUMNS = [
    ("No.", 7, 12, "right"),
    ("디렉토리 이름", 24, 78, "left"),
    ("파일 이름", 18, 52, "left"),
    ("생성 날짜", 21, 23, "center"),
    ("수정된 날짜", 21, 23, "center"),
    ("용량 (Bytes)", 15, 20, "right"),
    ("구분", 16, 26, "center"),
    ("활성 NET 수", 14, 18, "right"),
    ("Component Type 수", 20, 24, "right"),
    ("RefDes 수", 13, 18, "right"),
    ("Port 수", 11, 15, "right"),
    ("SPICE 모델 Type 수", 20, 24, "right"),
    ("SPICE 모델 RefDes 수", 22, 26, "right"),
    ("모델 입력 방식", 15, 18, "center"),
]

SPD_ANALYSIS_COLUMNS = [
    ("No.", 7, 10, "right"),
    ("디렉토리 이름", 26, 78, "left"),
    ("SPD 파일 이름", 22, 54, "left"),
    ("SPD 용량 (Bytes)", 18, 22, "right"),
    ("생성 날짜", 21, 23, "center"),
    ("수정된 날짜", 21, 23, "center"),
    ("활성 NET 수", 14, 18, "right"),
    ("Port 수", 11, 15, "right"),
    ("금속 레이어 수", 15, 18, "right"),
    ("전체 Component Type 수", 23, 26, "right"),
    ("전체 RefDes 수", 16, 20, "right"),
    ("SPICE 모델 Type 수", 20, 24, "right"),
    ("SPICE 모델 RefDes 수", 22, 26, "right"),
    ("모델 입력 방식", 15, 18, "center"),
    ("PI/SI 유형", 13, 16, "center"),
    ("워크플로우 구분", 16, 20, "center"),
    ("시뮬레이션 실행 횟수", 20, 22, "right"),
    ("주 BNP 용량 (Bytes)", 20, 24, "right"),
    ("총 BNP 합산 용량 (Bytes)", 24, 28, "right"),
    ("도면 변환 시각 (spdif)", 22, 24, "center"),
    ("spdif 매칭 구분", 16, 18, "center"),
    ("도면 내 시뮬 순번", 18, 20, "right"),
    ("AMM CSV 시각", 21, 23, "center"),
    ("AMM CSV 용량 (Bytes)", 21, 24, "right"),
    ("AMM 매핑 RefDes 수", 20, 24, "right"),
    ("변환→CSV 소요 (초)", 20, 23, "right"),
    ("CSV→최초실행 소요 (초)", 23, 26, "right"),
    ("Injected SPD 시각", 21, 23, "center"),
    ("Injected SPD 용량 (Bytes)", 24, 28, "right"),
    ("모델 주입 소요 (초)", 19, 22, "right"),
    ("최초 CFG 시각", 21, 23, "center"),
    ("세팅 소요 - CFG 기준 (초)", 24, 27, "right"),
    ("시뮬레이션 시작 시각", 21, 23, "center"),
    ("솔버 진입 시각", 21, 23, "center"),
    ("시뮬레이션 완료 시각", 21, 23, "center"),
    ("세팅 소요 시간 (초)", 19, 22, "right"),
    ("전처리 T0/구간 (초)", 20, 23, "right"),
    ("솔버 T5/구간 (초)", 19, 22, "right"),
    ("순수 연산 - 로그 실측 (초)", 25, 28, "right"),
    ("순수 연산 - 파일 기준 (초)", 25, 28, "right"),
    ("재실행 간격 중앙값 (초)", 23, 26, "right"),
    ("FEM 메시 삼각형 수", 20, 24, "right"),
    ("행렬 미지수 수 (Unknowns)", 25, 28, "right"),
    ("행렬 비영원소 수 (Nonzeros)", 27, 30, "right"),
    ("주파수 샘플 수", 15, 18, "right"),
    ("할당 CPU 수", 13, 16, "right"),
    ("피크 메모리 (MB)", 17, 20, "right"),
    ("실행 호스트명", 16, 28, "center"),
    ("시간 출처 구분", 20, 36, "left"),
]

SPD_RUN_COLUMNS = [
    ("No.", 7, 10, "right"),
    ("디렉토리 이름", 26, 78, "left"),
    ("SPD 파일 이름", 22, 54, "left"),
    ("SPD 용량 (Bytes)", 18, 22, "right"),
    ("PI/SI 유형", 13, 16, "center"),
    ("워크플로우 구분", 16, 20, "center"),
    ("모델 입력 방식", 15, 18, "center"),
    ("활성 NET 수", 14, 18, "right"),
    ("Port 수", 11, 15, "right"),
    ("전체 RefDes 수", 16, 20, "right"),
    ("SPICE 모델 RefDes 수", 22, 26, "right"),
    ("실행 순번", 11, 14, "right"),
    ("실행 구분", 13, 16, "center"),
    ("프로세스 PID", 14, 18, "center"),
    ("실행 시작 시각", 21, 23, "center"),
    ("시작 시각 출처", 16, 22, "center"),
    ("솔버 진입 시각", 21, 23, "center"),
    ("시뮬레이션 완료 시각", 21, 23, "center"),
    ("전처리 T0/구간 (초)", 20, 23, "right"),
    ("솔버 T5/구간 (초)", 19, 22, "right"),
    ("순수 연산 - 로그 T7 (초)", 24, 28, "right"),
    ("총 연산 - 시각차 (초)", 22, 26, "right"),
    ("직전 실행 후 경과 (초)", 22, 26, "right"),
    ("주 BNP 용량 (Bytes)", 20, 24, "right"),
    ("총 BNP 합산 용량 (Bytes)", 24, 28, "right"),
    ("FEM 메시 삼각형 수", 20, 24, "right"),
    ("행렬 미지수 수 (Unknowns)", 25, 28, "right"),
    ("행렬 비영원소 수 (Nonzeros)", 27, 30, "right"),
    ("주파수 샘플 수", 15, 18, "right"),
    ("할당 CPU 수", 13, 16, "right"),
    ("피크 메모리 (MB)", 17, 20, "right"),
    ("실행 호스트명", 16, 28, "center"),
]

# Shown under the created-date table whenever some entries have no creation timestamp
CREATED_MISSING_NOTE = (
    "※ 생성 날짜가 빈 항목은 원본에 생성 시각이 저장되어 있지 않은 경우입니다.",
    "   7z는 압축할 때 생성 시각 저장 옵션(-mtc=on)을 켜야 생성 시각이 기록되며,",
    "   기본 설정으로 만든 7z에는 수정 시각만 들어 있습니다.",
)


def sanitize_excel_text(value: str) -> str:
    """Strip XML 1.0 illegal control characters and stray CR/LF so Excel rows stay valid."""
    if not value:
        return ""
    cleaned = ILLEGAL_CHARACTERS_RE.sub("", value)
    return cleaned.replace("\r", "").replace("\n", " ")


def _display_width(text: str) -> int:
    """Estimate Excel column character width accounting for CJK wide characters."""
    width = 0
    for ch in text:
        width += 2 if ord(ch) > 127 else 1
    return width


def _make_cell(
    ws,
    value: object,
    *,
    font: Font = BODY_FONT,
    alignment: Alignment = ALIGN_LEFT,
    fill: PatternFill | None = None,
    number_format: str | None = None,
    as_text: bool = False,
) -> WriteOnlyCell:
    """Create a styled WriteOnlyCell safely guarded against illegal chars and formula injection."""
    if isinstance(value, str):
        clean = sanitize_excel_text(value)
        cell = WriteOnlyCell(ws, value=clean)
        cell.data_type = "s"
        if clean.startswith(_FORMULA_PREFIXES):
            cell.quotePrefix = True
    else:
        cell = WriteOnlyCell(ws, value=value)
        if as_text:
            cell.data_type = "s"

    cell.font = font
    cell.alignment = alignment
    cell.border = THIN_BORDER
    if fill is not None:
        cell.fill = fill
    if number_format is not None:
        cell.number_format = number_format
    return cell


def _compute_column_widths(entries: list[FileEntry]) -> list[int]:
    """Pre-compute bounded column widths from headers and up to 2,000 sampled rows."""
    observed = [_display_width(title) + 4 for title, _, _, _ in COLUMNS]
    for idx, entry in enumerate(entries[:2000], start=1):
        row_samples = (
            str(idx),
            sanitize_excel_text(entry.directory),
            sanitize_excel_text(entry.name),
            format_datetime(entry.created_at),
            format_datetime(entry.modified_at),
            f"{entry.size:,}",
            entry.kind_label,
            f"{entry.spd_active_nets:,}" if entry.spd_active_nets is not None else "",
            f"{entry.spd_component_types:,}" if entry.spd_component_types is not None else "",
            f"{entry.spd_refdes_count:,}" if entry.spd_refdes_count is not None else "",
            f"{entry.spd_port_count:,}" if entry.spd_port_count is not None else "",
            f"{entry.spd_modeled_types:,}" if entry.spd_modeled_types is not None else "",
            f"{entry.spd_modeled_refdes:,}" if entry.spd_modeled_refdes is not None else "",
            entry.spd_model_source or "",
        )
        for col_idx, text in enumerate(row_samples):
            w = _display_width(text) + 3
            if w > observed[col_idx]:
                observed[col_idx] = w

    return [
        max(min_w, min(max_w, observed[col_idx]))
        for col_idx, (_, min_w, max_w, _) in enumerate(COLUMNS)
    ]


def _write_entries_sheets(wb: Workbook, entries: list[FileEntry]) -> None:
    """Stream entries into one or more '파일 목록' sheets respecting Excel's row limit."""
    widths = _compute_column_widths(entries)
    total = len(entries)
    sheet_count = max(1, (total + MAX_DATA_ROWS_PER_SHEET - 1) // MAX_DATA_ROWS_PER_SHEET)

    for sheet_idx in range(sheet_count):
        title = "파일 목록" if sheet_idx == 0 else f"파일 목록 ({sheet_idx + 1})"
        ws = wb.create_sheet(title=title)
        ws.views.sheetView[0].showGridLines = True

        # Column widths must be set before appending rows in write_only mode
        for col_idx, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(col_idx)].width = w

        start = sheet_idx * MAX_DATA_ROWS_PER_SHEET
        end = min(total, start + MAX_DATA_ROWS_PER_SHEET)
        rows_in_sheet = end - start

        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{max(1, rows_in_sheet + 1)}"

        header_cells = [
            _make_cell(ws, col_title, font=HEADER_FONT, alignment=ALIGN_CENTER, fill=HEADER_FILL)
            for col_title, _, _, _ in COLUMNS
        ]
        ws.append(header_cells)

        for local_i, entry in enumerate(entries[start:end], start=1):
            global_no = start + local_i
            fill = ZEBRA_FILL if (local_i % 2 == 0) else None
            row_cells = [
                _make_cell(
                    ws,
                    global_no,
                    alignment=ALIGN_RIGHT,
                    fill=fill,
                    number_format="#,##0",
                ),
                _make_cell(ws, entry.directory, alignment=ALIGN_LEFT, fill=fill),
                _make_cell(ws, entry.name, alignment=ALIGN_LEFT, fill=fill),
                _make_cell(
                    ws,
                    format_datetime(entry.created_at),
                    alignment=ALIGN_CENTER,
                    fill=fill,
                ),
                _make_cell(
                    ws,
                    format_datetime(entry.modified_at),
                    alignment=ALIGN_CENTER,
                    fill=fill,
                ),
                _make_cell(
                    ws,
                    entry.size,
                    alignment=ALIGN_RIGHT,
                    fill=fill,
                    number_format="#,##0",
                ),
                _make_cell(ws, entry.kind_label, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(
                    ws,
                    entry.spd_active_nets,
                    alignment=ALIGN_RIGHT,
                    fill=fill,
                    number_format="#,##0" if entry.spd_active_nets is not None else None,
                ),
                _make_cell(
                    ws,
                    entry.spd_component_types,
                    alignment=ALIGN_RIGHT,
                    fill=fill,
                    number_format="#,##0" if entry.spd_component_types is not None else None,
                ),
                _make_cell(
                    ws,
                    entry.spd_refdes_count,
                    alignment=ALIGN_RIGHT,
                    fill=fill,
                    number_format="#,##0" if entry.spd_refdes_count is not None else None,
                ),
                _make_cell(
                    ws,
                    entry.spd_port_count,
                    alignment=ALIGN_RIGHT,
                    fill=fill,
                    number_format="#,##0" if entry.spd_port_count is not None else None,
                ),
                _make_cell(
                    ws,
                    entry.spd_modeled_types,
                    alignment=ALIGN_RIGHT,
                    fill=fill,
                    number_format="#,##0" if entry.spd_modeled_types is not None else None,
                ),
                _make_cell(
                    ws,
                    entry.spd_modeled_refdes,
                    alignment=ALIGN_RIGHT,
                    fill=fill,
                    number_format="#,##0" if entry.spd_modeled_refdes is not None else None,
                ),
                _make_cell(
                    ws,
                    entry.spd_model_source if entry.spd_model_source is not None else None,
                    alignment=ALIGN_CENTER,
                    fill=fill,
                ),
            ]
            ws.append(row_cells)


def _write_spd_analysis_sheet(wb: Workbook, spd_rows: list[SpdSimulationRow]) -> None:
    """Write consolidated per-.spd simulation timing, complexity, and solver metrics sheet."""
    if not spd_rows:
        return

    ws = wb.create_sheet(title="SPD 시뮬레이션 분석")
    ws.views.sheetView[0].showGridLines = True

    observed = [_display_width(title) + 4 for title, _, _, _ in SPD_ANALYSIS_COLUMNS]
    for idx, r in enumerate(spd_rows[:2000], start=1):
        samples = (
            str(idx),
            sanitize_excel_text(r.directory),
            sanitize_excel_text(r.spd_name),
            f"{r.spd_size:,}",
            format_datetime(r.created_at),
            format_datetime(r.modified_at),
            f"{r.active_nets:,}",
            f"{r.port_count:,}",
            f"{r.metal_layers:,}",
            f"{r.component_types:,}",
            f"{r.refdes_count:,}",
            f"{r.modeled_types:,}",
            f"{r.modeled_refdes:,}",
            r.model_source,
            r.pi_si_type,
            r.workflow,
            f"{r.run_count:,}",
            f"{r.main_bnp_bytes:,}" if r.main_bnp_bytes is not None else "",
            f"{r.total_bnp_bytes:,}" if r.total_bnp_bytes is not None else "",
            format_datetime(r.spdif_at),
            r.spdif_match,
            str(r.spdif_rank or ""),
            format_datetime(r.amm_csv_at),
            f"{r.amm_csv_bytes:,}" if r.amm_csv_bytes is not None else "",
            f"{r.amm_mapped_refdes:,}" if r.amm_mapped_refdes is not None else "",
            f"{r.spdif_to_csv_sec:,.1f}" if r.spdif_to_csv_sec is not None else "",
            f"{r.csv_to_cfg_sec:,.1f}" if r.csv_to_cfg_sec is not None else "",
            format_datetime(r.injected_spd_at),
            f"{r.injected_spd_bytes:,}" if r.injected_spd_bytes is not None else "",
            f"{r.inject_elapsed_sec:,.1f}" if r.inject_elapsed_sec is not None else "",
            format_datetime(r.cfg_first_at),
            f"{r.setup_cfg_sec:,.1f}" if r.setup_cfg_sec is not None else "",
            format_datetime(r.sim_start_at),
            format_datetime(r.solver_start_at),
            format_datetime(r.sim_end_at),
            f"{r.setup_sec:,.1f}" if r.setup_sec is not None else "",
            f"{r.preproc_sec:,.1f}" if r.preproc_sec is not None else "",
            f"{r.solve_sec:,.1f}" if r.solve_sec is not None else "",
            f"{r.log_sim_sec:,.2f}" if r.log_sim_sec is not None else "",
            f"{r.file_sim_sec:,.1f}" if r.file_sim_sec is not None else "",
            f"{r.rerun_median_sec:,.1f}" if r.rerun_median_sec is not None else "",
            f"{r.mesh_triangles:,}" if r.mesh_triangles is not None else "",
            f"{r.unknowns:,}" if r.unknowns is not None else "",
            f"{r.nonzeros:,}" if r.nonzeros is not None else "",
            f"{r.sampling_points:,}" if r.sampling_points is not None else "",
            f"{r.cpu_count:,}" if r.cpu_count is not None else "",
            f"{r.peak_memory_mb:,.1f}" if r.peak_memory_mb is not None else "",
            r.host_name,
            r.time_source,
        )
        for col_idx, text in enumerate(samples):
            w = _display_width(text) + 3
            if w > observed[col_idx]:
                observed[col_idx] = w

    for col_idx, (_, min_w, max_w, _) in enumerate(SPD_ANALYSIS_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(
            min_w, min(max_w, observed[col_idx - 1])
        )

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(SPD_ANALYSIS_COLUMNS))}{len(spd_rows) + 1}"

    ws.append(
        [
            _make_cell(ws, col_title, font=HEADER_FONT, alignment=ALIGN_CENTER, fill=SPD_HEADER_FILL)
            for col_title, _, _, _ in SPD_ANALYSIS_COLUMNS
        ]
    )

    def _num(val: int | float | None, fmt: str, fill) -> WriteOnlyCell:
        return _make_cell(
            ws,
            val,
            alignment=ALIGN_RIGHT,
            fill=fill,
            number_format=fmt if val is not None else None,
        )

    for i, r in enumerate(spd_rows, start=1):
        fill = ZEBRA_FILL if (i % 2 == 0) else None
        ws.append(
            [
                _num(i, "#,##0", fill),
                _make_cell(ws, r.directory, alignment=ALIGN_LEFT, fill=fill),
                _make_cell(ws, r.spd_name, alignment=ALIGN_LEFT, fill=fill),
                _num(r.spd_size, "#,##0", fill),
                _make_cell(ws, format_datetime(r.created_at), alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, format_datetime(r.modified_at), alignment=ALIGN_CENTER, fill=fill),
                _num(r.active_nets, "#,##0", fill),
                _num(r.port_count, "#,##0", fill),
                _num(r.metal_layers, "#,##0", fill),
                _num(r.component_types, "#,##0", fill),
                _num(r.refdes_count, "#,##0", fill),
                _num(r.modeled_types, "#,##0", fill),
                _num(r.modeled_refdes, "#,##0", fill),
                _make_cell(ws, r.model_source, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, r.pi_si_type, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, r.workflow, alignment=ALIGN_CENTER, fill=fill),
                _num(r.run_count, "#,##0", fill),
                _num(r.main_bnp_bytes, "#,##0", fill),
                _num(r.total_bnp_bytes, "#,##0", fill),
                _make_cell(ws, format_datetime(r.spdif_at), alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, r.spdif_match, alignment=ALIGN_CENTER, fill=fill),
                _num(r.spdif_rank, "#,##0", fill),
                _make_cell(ws, format_datetime(r.amm_csv_at), alignment=ALIGN_CENTER, fill=fill),
                _num(r.amm_csv_bytes, "#,##0", fill),
                _num(r.amm_mapped_refdes, "#,##0", fill),
                _num(r.spdif_to_csv_sec, "#,##0.0", fill),
                _num(r.csv_to_cfg_sec, "#,##0.0", fill),
                _make_cell(ws, format_datetime(r.injected_spd_at), alignment=ALIGN_CENTER, fill=fill),
                _num(r.injected_spd_bytes, "#,##0", fill),
                _num(r.inject_elapsed_sec, "#,##0.0", fill),
                _make_cell(ws, format_datetime(r.cfg_first_at), alignment=ALIGN_CENTER, fill=fill),
                _num(r.setup_cfg_sec, "#,##0.0", fill),
                _make_cell(ws, format_datetime(r.sim_start_at), alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, format_datetime(r.solver_start_at), alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, format_datetime(r.sim_end_at), alignment=ALIGN_CENTER, fill=fill),
                _num(r.setup_sec, "#,##0.0", fill),
                _num(r.preproc_sec, "#,##0.0", fill),
                _num(r.solve_sec, "#,##0.0", fill),
                _num(r.log_sim_sec, "#,##0.00", fill),
                _num(r.file_sim_sec, "#,##0.0", fill),
                _num(r.rerun_median_sec, "#,##0.0", fill),
                _num(r.mesh_triangles, "#,##0", fill),
                _num(r.unknowns, "#,##0", fill),
                _num(r.nonzeros, "#,##0", fill),
                _num(r.sampling_points, "#,##0", fill),
                _num(r.cpu_count, "#,##0", fill),
                _num(r.peak_memory_mb, "#,##0.0", fill),
                _make_cell(ws, r.host_name, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, r.time_source, alignment=ALIGN_LEFT, fill=fill),
            ]
        )


def _write_spd_runs_sheet(wb: Workbook, run_rows: list[SpdRunRow]) -> None:
    """Write individual per-execution simulation history rows (1 row per run)."""
    if not run_rows:
        return

    ws = wb.create_sheet(title="SPD 실행 이력")
    ws.views.sheetView[0].showGridLines = True

    observed = [_display_width(title) + 4 for title, _, _, _ in SPD_RUN_COLUMNS]
    for idx, r in enumerate(run_rows[:2000], start=1):
        samples = (
            str(idx),
            sanitize_excel_text(r.directory),
            sanitize_excel_text(r.spd_name),
            f"{r.spd_size:,}",
            r.pi_si_type,
            r.workflow,
            r.model_source,
            f"{r.active_nets:,}",
            f"{r.port_count:,}",
            f"{r.refdes_count:,}",
            f"{r.modeled_refdes:,}",
            str(r.run_index),
            r.run_kind,
            r.pid,
            format_datetime(r.start_at),
            r.start_source,
            format_datetime(r.solver_start_at),
            format_datetime(r.end_at),
            f"{r.preproc_sec:,.1f}" if r.preproc_sec is not None else "",
            f"{r.solve_sec:,.1f}" if r.solve_sec is not None else "",
            f"{r.log_total_sec:,.2f}" if r.log_total_sec is not None else "",
            f"{r.wall_total_sec:,.1f}" if r.wall_total_sec is not None else "",
            f"{r.since_prev_end_sec:,.1f}" if r.since_prev_end_sec is not None else "",
            f"{r.main_bnp_bytes:,}" if r.main_bnp_bytes is not None else "",
            f"{r.total_bnp_bytes:,}" if r.total_bnp_bytes is not None else "",
            f"{r.mesh_triangles:,}" if r.mesh_triangles is not None else "",
            f"{r.unknowns:,}" if r.unknowns is not None else "",
            f"{r.nonzeros:,}" if r.nonzeros is not None else "",
            f"{r.sampling_points:,}" if r.sampling_points is not None else "",
            f"{r.cpu_count:,}" if r.cpu_count is not None else "",
            f"{r.peak_memory_mb:,.1f}" if r.peak_memory_mb is not None else "",
            r.host_name,
        )
        for col_idx, text in enumerate(samples):
            w = _display_width(text) + 3
            if w > observed[col_idx]:
                observed[col_idx] = w

    for col_idx, (_, min_w, max_w, _) in enumerate(SPD_RUN_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(
            min_w, min(max_w, observed[col_idx - 1])
        )

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(SPD_RUN_COLUMNS))}{len(run_rows) + 1}"

    ws.append(
        [
            _make_cell(
                ws, col_title, font=HEADER_FONT, alignment=ALIGN_CENTER, fill=SPD_RUN_HEADER_FILL
            )
            for col_title, _, _, _ in SPD_RUN_COLUMNS
        ]
    )

    def _num(val: int | float | None, fmt: str, fill) -> WriteOnlyCell:
        return _make_cell(
            ws,
            val,
            alignment=ALIGN_RIGHT,
            fill=fill,
            number_format=fmt if val is not None else None,
        )

    for i, r in enumerate(run_rows, start=1):
        fill = ZEBRA_FILL if (i % 2 == 0) else None
        ws.append(
            [
                _num(i, "#,##0", fill),
                _make_cell(ws, r.directory, alignment=ALIGN_LEFT, fill=fill),
                _make_cell(ws, r.spd_name, alignment=ALIGN_LEFT, fill=fill),
                _num(r.spd_size, "#,##0", fill),
                _make_cell(ws, r.pi_si_type, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, r.workflow, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, r.model_source, alignment=ALIGN_CENTER, fill=fill),
                _num(r.active_nets, "#,##0", fill),
                _num(r.port_count, "#,##0", fill),
                _num(r.refdes_count, "#,##0", fill),
                _num(r.modeled_refdes, "#,##0", fill),
                _num(r.run_index, "#,##0", fill),
                _make_cell(ws, r.run_kind, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, r.pid, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, format_datetime(r.start_at), alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, r.start_source, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, format_datetime(r.solver_start_at), alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws, format_datetime(r.end_at), alignment=ALIGN_CENTER, fill=fill),
                _num(r.preproc_sec, "#,##0.0", fill),
                _num(r.solve_sec, "#,##0.0", fill),
                _num(r.log_total_sec, "#,##0.00", fill),
                _num(r.wall_total_sec, "#,##0.0", fill),
                _num(r.since_prev_end_sec, "#,##0.0", fill),
                _num(r.main_bnp_bytes, "#,##0", fill),
                _num(r.total_bnp_bytes, "#,##0", fill),
                _num(r.mesh_triangles, "#,##0", fill),
                _num(r.unknowns, "#,##0", fill),
                _num(r.nonzeros, "#,##0", fill),
                _num(r.sampling_points, "#,##0", fill),
                _num(r.cpu_count, "#,##0", fill),
                _num(r.peak_memory_mb, "#,##0.0", fill),
                _make_cell(ws, r.host_name, alignment=ALIGN_CENTER, fill=fill),
            ]
        )


def _write_summary_sheet(wb: Workbook, result: ScanResult) -> None:
    ws_sum = wb.create_sheet(title="요약")
    ws_sum.column_dimensions["A"].width = 26
    ws_sum.column_dimensions["B"].width = 74

    title_cell = WriteOnlyCell(ws_sum, value="DeepLister 스캔 요약")
    title_cell.font = TITLE_FONT
    ws_sum.append([title_cell])
    ws_sum.append([])

    stats = result.stats
    summary_rows: list[tuple[str, object]] = [
        ("생성 일시", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("총 항목 수", f"{stats.total_entries:,} 개"),
        ("일반 파일 수", f"{stats.regular_files:,} 개"),
        ("목록 내 압축 파일 수", f"{stats.archive_files:,} 개"),
        ("탐색한 압축 파일 수", f"{stats.archives_scanned:,} 개"),
        ("압축 내부 파일 수", f"{stats.archive_members:,} 개"),
        ("빈 폴더 수", f"{stats.directories:,} 개"),
        ("SPD 분석 파일 수", f"{stats.spd_files:,} 개"),
        ("PowerSI 리소스 로그 수", f"{len(result.aux_logs.resource_profiles):,} 개"),
        ("도면 번역 로그(spdif) 수", f"{len(result.aux_logs.spdif_logs):,} 개"),
        ("AMM 모델 맵(CSV) 수", f"{len(result.aux_logs.amm_csvs):,} 개"),
        ("생성 날짜 기록 항목 수", f"{stats.created_present:,} 개"),
        ("생성 날짜 없는 항목 수", f"{stats.created_missing:,} 개"),
        ("생성 시각 미저장 압축파일 수", f"{stats.archives_without_created:,} 개"),
        ("총 용량 (Bytes)", stats.total_size),
        ("총 용량 (표시)", format_size(stats.total_size)),
        ("최대 압축 중첩 깊이", f"{stats.max_depth_seen} 단계"),
        ("사용 워커 스레드 수", f"{stats.worker_count} 개"),
        (
            "임시 공간 사용 한도",
            format_size(stats.temp_limit_bytes)
            if stats.temp_limit_bytes is not None
            else "제한 없음",
        ),
        (
            "임시 공간 최대 사용량",
            f"{format_size(stats.temp_peak_bytes)} (공간 대기 {stats.temp_wait_count:,} 회)",
        ),
        ("스캔 소요 시간", f"{stats.elapsed_seconds:.2f} 초"),
        ("경고 / 오류 수", f"{len(result.warnings):,} 건"),
        ("완료 상태", "사용자 중지됨" if stats.cancelled else "정상 완료"),
    ]
    if stats.log_path:
        summary_rows.append(("로그 파일", stats.log_path))

    for label, val in summary_rows:
        c_key = _make_cell(ws_sum, label, font=BOLD_FONT, alignment=ALIGN_LEFT, fill=SUMMARY_KEY_FILL)
        if isinstance(val, int):
            c_val = _make_cell(ws_sum, val, alignment=ALIGN_RIGHT, number_format="#,##0")
        else:
            c_val = _make_cell(ws_sum, str(val), alignment=ALIGN_LEFT)
        ws_sum.append([c_key, c_val])

    if stats.created_by_source:
        ws_sum.append([])
        cov_cell = WriteOnlyCell(ws_sum, value="생성 날짜 기록 현황")
        cov_cell.font = BOLD_FONT
        ws_sum.append([cov_cell])
        ws_sum.append(
            [
                _make_cell(
                    ws_sum, "원본", font=HEADER_FONT, alignment=ALIGN_CENTER, fill=SUBHEADER_FILL
                ),
                _make_cell(
                    ws_sum,
                    "생성 날짜 기록됨 / 전체 항목",
                    font=HEADER_FONT,
                    alignment=ALIGN_CENTER,
                    fill=SUBHEADER_FILL,
                ),
            ]
        )
        for source, (present, total) in stats.created_by_source.items():
            ws_sum.append(
                [
                    _make_cell(ws_sum, SOURCE_LABELS.get(source, source), alignment=ALIGN_LEFT),
                    _make_cell(ws_sum, f"{present:,} / {total:,} 개", alignment=ALIGN_LEFT),
                ]
            )
        if stats.created_missing:
            for line in CREATED_MISSING_NOTE:
                note_cell = WriteOnlyCell(ws_sum, value=line)
                note_cell.font = BODY_FONT
                ws_sum.append([note_cell])

    ws_sum.append([])
    sec_cell = WriteOnlyCell(ws_sum, value="스캔 입력 대상")
    sec_cell.font = BOLD_FONT
    ws_sum.append([sec_cell])
    ws_sum.append(
        [
            _make_cell(ws_sum, "No.", font=HEADER_FONT, alignment=ALIGN_CENTER, fill=SUBHEADER_FILL),
            _make_cell(ws_sum, "경로", font=HEADER_FONT, alignment=ALIGN_CENTER, fill=SUBHEADER_FILL),
        ]
    )
    for i, path_str in enumerate(stats.input_paths, start=1):
        ws_sum.append(
            [
                _make_cell(ws_sum, i, alignment=ALIGN_CENTER),
                _make_cell(ws_sum, path_str, alignment=ALIGN_LEFT),
            ]
        )


def _write_warnings_sheet(wb: Workbook, result: ScanResult) -> None:
    if not result.warnings:
        return
    ws_warn = wb.create_sheet(title="경고 및 오류")
    ws_warn.column_dimensions["A"].width = 8
    ws_warn.column_dimensions["B"].width = 66
    ws_warn.column_dimensions["C"].width = 54
    ws_warn.freeze_panes = "A2"

    ws_warn.append(
        [
            _make_cell(ws_warn, "No.", font=HEADER_FONT, alignment=ALIGN_CENTER, fill=WARN_HEADER_FILL),
            _make_cell(ws_warn, "경로", font=HEADER_FONT, alignment=ALIGN_CENTER, fill=WARN_HEADER_FILL),
            _make_cell(ws_warn, "사유", font=HEADER_FONT, alignment=ALIGN_CENTER, fill=WARN_HEADER_FILL),
        ]
    )
    for i, w in enumerate(result.warnings, start=1):
        fill = ZEBRA_FILL if (i % 2 == 0) else None
        ws_warn.append(
            [
                _make_cell(ws_warn, i, alignment=ALIGN_CENTER, fill=fill),
                _make_cell(ws_warn, w.path, alignment=ALIGN_LEFT, fill=fill),
                _make_cell(ws_warn, w.reason, alignment=ALIGN_LEFT, fill=fill),
            ]
        )


def export_to_excel(result: ScanResult, output_path: str | Path) -> Path:
    """Write scan entries, SPD simulation analysis, summary, and warnings atomically to .xlsx."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    spd_rows, run_rows = build_spd_analysis(result.entries, result.aux_logs)

    wb = Workbook(write_only=True)
    _write_entries_sheets(wb, result.entries)
    _write_spd_analysis_sheet(wb, spd_rows)
    _write_spd_runs_sheet(wb, run_rows)
    _write_summary_sheet(wb, result)
    _write_warnings_sheet(wb, result)

    # Atomic write: save to sibling temp file, then replace target path
    fd, tmp_name = tempfile.mkstemp(prefix=".deeplister_", suffix=".xlsx.tmp", dir=str(out.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(tmp_path)
        os.replace(tmp_path, out)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return out
