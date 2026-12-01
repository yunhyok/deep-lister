"""Tests for Cadence PowerSI (.spd) extraction across folders, archives, and Excel export."""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path

import py7zr
from openpyxl import load_workbook

from deeplister.exporter import export_to_excel
from deeplister.models import ScanOptions
from deeplister.scanner import ScanEngine
from deeplister.spd import SpdCounter, parse_spd_file

SAMPLE_SPD = (
    "\ufeff* Cadence PowerSI board file\r\n"
    ".PartialCkt CAP_0402 ExtNode = 1 2\r\n"
    "* .Connect FAKE_REF FAKE_COMP\r\n"
    ".NetList\r\n"
    "FAKE_NET -> PowerNets\r\n"
    ".EndNetList\r\n"
    "C1 1 2 1u\r\n"
    ".EndPartialCkt\r\n"
    ".PARTIALCKT RES_0402 EXTNODE = A B\r\n"
    ".EndPartialCktExtra keep-me\r\n"
    "R1 A B 10\r\n"
    ".endpartialckt\r\n"
    ".PartialCkt UNUSED_MODEL ExtNode = 1 2\r\n"
    "L1 1 2 1n\r\n"
    ".EndPartialCkt\r\n"
    ".Connect C1 CAP_0402 Checked = 1\r\n"
    "1 $Package.Node1!!1::VDD_1V8\r\n"
    "2 $Package.Node2!!2::DGND\r\n"
    ".EndC\r\n"
    ".Connect C2 CAP_0402 Usage = 0b1000 Checked = 1\r\n"
    ".EndC\r\n"
    ".Connect R1 RES_0402 Usage = 0b111000 Checked = 1\r\n"
    ".EndC\r\n"
    ".Connect U1 DUT_BGA Checked = 1\r\n"
    ".EndC\r\n"
    ".NetList\r\n"
    "\t* Comment inside NetList\r\n"
    "\t::Unselected||DropShape RiseTime = 0ps %Coupling = 0\r\n"
    "\tSIG_OFF::Unselected||DropShape Color = RED\r\n"
    "\tSIG_ON||DropShape Color = RED\r\n"
    "\t+3_3V Color = GREEN\r\n"
    "\t+5V::Unselected Color = BLUE\r\n"
    "\tDGND -> GroundNets Color = YELLOW Voltage = 0\r\n"
    "\tAGND Color = YELLOW\r\n"
    "\tVDD_OFF -> PowerNets::Unselected||DropShape Voltage = 0.9 GroundNet = DGND\r\n"
    "\tVDD_1V8 Voltage = 1.8 GroundNet = DGND\r\n"
    "\tVDD_AUX::Unselected -> PowerNets Color = BLUE\r\n"
    "\t+ Voltage = 1.2\r\n"
    ".EndNetList\r\n"
)
# Expected counts for SAMPLE_SPD:
# active_nets: SIG_ON, +3_3V, DGND, AGND, VDD_1V8 -> 5
# component_types: CAP_0402, RES_0402, UNUSED_MODEL, DUT_BGA -> 4
# refdes_count: C1, C2, R1, U1 -> 4


def test_spd_counter_handles_chunk_boundaries_and_non_utf8(tmp_path: Path) -> None:
    raw = SAMPLE_SPD.encode("utf-8") + b"* vendor \xff\xfe comment\n"
    counter = SpdCounter()
    # Feed 7 bytes at a time to exercise arbitrary line splits across chunks
    for offset in range(0, len(raw), 7):
        counter.feed(raw[offset : offset + 7])
    info = counter.finish()

    assert info.active_nets == 5
    assert info.component_types == 4
    assert info.refdes_count == 4

    spd_path = tmp_path / "board.spd"
    spd_path.write_bytes(raw)
    assert parse_spd_file(spd_path) == info


def test_spd_scanned_from_folder_zip_tar_and_7z_and_exported_to_excel(tmp_path: Path) -> None:
    root = tmp_path / "sim_root"
    root.mkdir()
    spd_bytes = SAMPLE_SPD.encode("utf-8")

    # 1. Direct filesystem .spd (uppercase extension too)
    (root / "direct.SPD").write_bytes(spd_bytes)
    (root / "notes.txt").write_text("plain", encoding="utf-8")

    # 2. .spd inside nested zip -> tar.gz -> 7z
    inner_zip_buf = io.BytesIO()
    with zipfile.ZipFile(inner_zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pkg/in_zip.spd", spd_bytes)
    inner_zip_bytes = inner_zip_buf.getvalue()

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        ti_spd = tarfile.TarInfo("tar_sub/in_tar.spd")
        ti_spd.size = len(spd_bytes)
        tf.addfile(ti_spd, io.BytesIO(spd_bytes))

        ti_zip = tarfile.TarInfo("nested/inner.zip")
        ti_zip.size = len(inner_zip_bytes)
        tf.addfile(ti_zip, io.BytesIO(inner_zip_bytes))
    tar_bytes = tar_buf.getvalue()

    sevenz_path = root / "bundle.7z"
    with py7zr.SevenZipFile(sevenz_path, "w") as sz:
        sz.writestr(spd_bytes, "boards/in_7z.spd")
        sz.writestr(tar_bytes, "archives/mid.tar.gz")
        sz.writestr(b"hello", "readme.txt")

    result = ScanEngine(ScanOptions(max_workers=4)).scan([root])
    assert not result.warnings
    assert result.stats.spd_files == 4

    by_name = {e.name: e for e in result.entries}
    for spd_name in ("direct.SPD", "in_7z.spd", "in_tar.spd", "in_zip.spd"):
        entry = by_name[spd_name]
        assert entry.spd_active_nets == 5, spd_name
        assert entry.spd_component_types == 4, spd_name
        assert entry.spd_refdes_count == 4, spd_name

    assert by_name["notes.txt"].spd_active_nets is None
    assert by_name["notes.txt"].spd_component_types is None
    assert by_name["notes.txt"].spd_refdes_count is None

    # Verify Excel output
    xlsx_path = tmp_path / "out.xlsx"
    export_to_excel(result, xlsx_path)
    wb = load_workbook(xlsx_path)
    ws = wb["파일 목록"]
    headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    assert headers[7:] == [
        "활성 NET 수",
        "Component Type 수",
        "RefDes 수",
        "Port 수",
        "SPICE 모델 Type 수",
        "SPICE 모델 RefDes 수",
        "모델 입력 방식",
    ]
    assert "SPD 시뮬레이션 분석" in wb.sheetnames

    row_by_name = {ws.cell(r, 3).value: r for r in range(2, ws.max_row + 1)}
    for spd_name in ("direct.SPD", "in_7z.spd", "in_tar.spd", "in_zip.spd"):
        r = row_by_name[spd_name]
        assert (ws.cell(r, 8).value, ws.cell(r, 9).value, ws.cell(r, 10).value) == (5, 4, 4)

    notes_row = row_by_name["notes.txt"]
    assert (ws.cell(notes_row, 8).value, ws.cell(notes_row, 9).value, ws.cell(notes_row, 10).value) == (
        None,
        None,
        None,
    )

    summary = {
        row[0]: row[1] for row in wb["요약"].iter_rows(values_only=True) if row[0] is not None
    }
    assert summary["SPD 분석 파일 수"] == "4 개"
    wb.close()


def test_spd_direct_file_empty_7z_member_and_gui_columns(tmp_path: Path) -> None:
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from deeplister.ui import FileEntryTableModel

    direct = tmp_path / "single.spd"
    direct.write_text(SAMPLE_SPD, encoding="utf-8")

    empty_7z = tmp_path / "empty_spd.7z"
    with py7zr.SevenZipFile(empty_7z, "w") as sz:
        sz.writestr(b"", "empty.spd")

    result = ScanEngine(ScanOptions(max_workers=2)).scan([direct, empty_7z])
    assert not result.warnings
    by_name = {e.name: e for e in result.entries}
    assert (
        by_name["single.spd"].spd_active_nets,
        by_name["single.spd"].spd_component_types,
        by_name["single.spd"].spd_refdes_count,
    ) == (5, 4, 4)
    assert (
        by_name["empty.spd"].spd_active_nets,
        by_name["empty.spd"].spd_component_types,
        by_name["empty.spd"].spd_refdes_count,
    ) == (0, 0, 0)

    _ = QApplication.instance() or QApplication([])
    model = FileEntryTableModel()
    model.set_entries(result.entries)
    row = next(r for r in range(model.rowCount()) if model.entry_at(r).name == "single.spd")
    assert [model.data(model.index(row, c)) for c in (7, 8, 9, 10, 11, 12, 13)] == [
        "5",
        "4",
        "4",
        "0",
        "0",
        "0",
        "Ideal",
    ]
    arc_row = next(r for r in range(model.rowCount()) if model.entry_at(r).name == "empty_spd.7z")
    assert [model.data(model.index(arc_row, c)) for c in (7, 8, 9, 10, 11, 12, 13)] == [
        "",
        "",
        "",
        "",
        "",
        "",
        "",
    ]


def test_spd_injector_vs_gui_and_7z_log_timeline_analysis(tmp_path: Path) -> None:
    """Verify SPICE model source classification, port/layer counts, and 7z ctime-free log timing."""
    gui_spd = (
        ".Shape Signal$TOPpkgshape\n"
        ".Shape Plane$GNDpkgshape\n"
        ".PartialCkt CAP_100N ExtNode = 1 2\n"
        "xcall 1 2 sub_GRM155\n"
        ".SUBCKT sub_GRM155 p1 p2\n"
        "C1 p1 11 100n\n"
        "L1 11 p2 100p\n"
        ".ENDS\n"
        ".EndPartialCkt\n"
        ".PartialCkt EMPTY_PAD ExtNode = 1\n"
        ".EndPartialCkt\n"
        ".Connect C1 CAP_100N Checked = 1\n"
        ".EndC\n"
        ".Connect C2 CAP_100N Checked = 1\n"
        ".EndC\n"
        ".Connect C3 CAP_100N Checked = 0\n"
        ".EndC\n"
        ".Connect P1 EMPTY_PAD Checked = 1\n"
        ".EndC\n"
        ".Port\n"
        "Port1_U1::VDD Auto\n"
        "+ PositiveTerminal $Package.Node1\n"
        "Port2_U1::VDD Auto\n"
        "Port3_OFF::Unselected Auto\n"
        ".EndPort\n"
        ".NetList\n"
        "VDD Voltage = 0.8\n"
        "DGND -> GroundNets Voltage = 0\n"
        ".EndNetList\n"
    ).encode("utf-8")

    inj_spd = (
        ".Shape Signal$TOPpkgshape\n"
        ".Shape Plane$L02pkgshape\n"
        ".Shape Signal$BOTpkgshape\n"
        ".PartialCkt CAP_0402_1UF ExtNode = 1 2\n"
        "* Murata inline model\n"
        "C1 1 11 1e-6\n"
        "L2 11 12 1.2e-10\n"
        "R3 12 2 0.015\n"
        ".EndPartialCkt\n"
        ".Connect C10 CAP_0402_1UF Usage = 0b1000 Checked = 1\n"
        ".EndC\n"
        ".Connect C11 CAP_0402_1UF Usage = 0b1000 Checked = 1\n"
        ".EndC\n"
        ".Port\n"
        "Port1_SITE0::VDD Auto\n"
        ".EndPort\n"
        ".NetList\n"
        "VDD Voltage = 0.8\n"
        ".EndNetList\n"
    ).encode("utf-8")

    spdif_log = (
        "BRDExtractor Version 'asi_spd 25.1'\r\n"
        "From file : D:/Works/proj/board.brd\r\n"
        "To file : D:/Works/proj/board.spd\r\n"
        "Thursday  November 5  15:32:09  2026\r\n"
    ).encode("utf-8")

    err_log = (
        "[2026/11/05-15:57:59]--Error Checking with Options:\r\n"
        '0 error(s) 0 warning(s) found in SPD file "board_injected.spd"\r\n'
    ).encode("utf-8")

    rp_log = (
        "[2026/11/05-16:01:55]--[Layout File Name]        D:\\Works\\proj\\board_injected.spd\r\n"
        "                       [Computer Host Name]      WORKSTATION-01\r\n"
        "                       [Number of CPU]           16\r\n"
        "[2026/11/05-16:01:55]--[Number of Ports]                                            20\r\n"
        "[2026/11/05-16:01:55]--[T0] Time used for preprocessing ........................... 3min:56.00sec\r\n"
        "                                 [Number of Total Unknowns in the Sparse Matrix Equation] ...... 2365677\r\n"
        "                                 [Number of Nonzeros in the Sparse Matrix Equation] ............ 26369433\r\n"
        "                                 [PSI Peak memory usage] ....................................... 26109.4 (MB)\r\n"
        "[2026/11/05-17:02:52]--Total Sampling Points = 56\r\n"
        "[2026/11/05-17:02:52]--[T5] Time used for solving package and circuits ............ 48min:53.00sec\r\n"
        "[2026/11/05-17:02:52]--[T7] Total simulation time used for this project .................. 1hr:04min:53.00sec\r\n"
    ).encode("utf-8")

    # Pack everything into a 7z without ctime (simulating real workstation 7z backups)
    arc_path = tmp_path / "proj_backup.7z"
    with py7zr.SevenZipFile(arc_path, "w") as sz:
        sz.writestr(gui_spd, "proj/manual_gui.spd")
        sz.writestr(inj_spd, "proj/board_injected.spd")
        sz.writestr(spdif_log, "proj/board.spdif.log")
        sz.writestr(err_log, "proj/board_injected_PowerSI.err")
        sz.writestr(rp_log, "proj/ResourceProfile.log")
        sz.writestr(b"bnp_payload" * 100, "proj/board_injected_110526_170252_62216.bnp")
        # Post-modified .s20p file whose timestamp must NOT distort simulation end time
        sz.writestr(b"! touchstone", "proj/board_injected_110526_170252_62216_S.s20p")

    result = ScanEngine(ScanOptions(max_workers=2)).scan([arc_path])
    assert not result.warnings

    by_name = {e.name: e for e in result.entries}
    g = by_name["manual_gui.spd"]
    assert (g.spd_model_source, g.spd_modeled_types, g.spd_modeled_refdes, g.spd_port_count, g.spd_metal_layers) == (
        "GUI",
        1,
        2,  # C3 has Checked = 0 so excluded!
        2,  # Port3_OFF::Unselected excluded!
        2,
    )

    inj = by_name["board_injected.spd"]
    assert (inj.spd_model_source, inj.spd_modeled_types, inj.spd_modeled_refdes, inj.spd_port_count, inj.spd_metal_layers) == (
        "Injector",
        1,
        2,
        1,
        3,
    )

    xlsx_path = tmp_path / "spd_analysis.xlsx"
    export_to_excel(result, xlsx_path)
    wb = load_workbook(xlsx_path)
    ws_spd = wb["SPD 시뮬레이션 분석"]
    col_idx = {ws_spd.cell(1, c).value: c for c in range(1, ws_spd.max_column + 1)}
    spd_row_map = {ws_spd.cell(r, col_idx["SPD 파일 이름"]).value: r for r in range(2, ws_spd.max_row + 1)}

    r_inj = spd_row_map["board_injected.spd"]
    assert ws_spd.cell(r_inj, col_idx["모델 입력 방식"]).value == "Injector"
    assert ws_spd.cell(r_inj, col_idx["도면 변환 시각 (spdif)"]).value == "2026-11-05 15:32:09"
    assert ws_spd.cell(r_inj, col_idx["spdif 매칭 구분"]).value == "ParentLog"
    assert ws_spd.cell(r_inj, col_idx["순수 연산 - 로그 실측 (초)"]).value == 3893.0
    # Setup time = (17:02:52 - 3893s = 15:57:59) - 15:32:09 = 1550.0s (25m 50s)!
    assert ws_spd.cell(r_inj, col_idx["세팅 소요 시간 (초)"]).value == 1550.0
    assert ws_spd.cell(r_inj, col_idx["행렬 미지수 수 (Unknowns)"]).value == 2365677
    assert ws_spd.cell(r_inj, col_idx["할당 CPU 수"]).value == 16
    assert ws_spd.cell(r_inj, col_idx["실행 호스트명"]).value == "WORKSTATION-01"
    assert "SPD 실행 이력" in wb.sheetnames
    wb.close()


def test_spd_amm_csv_multirun_copy_and_pisi_classification(tmp_path: Path) -> None:
    """Verify AMM MAP FILE CSV, NTFS copy ctime>mtime correction, multi-run rows, overnight setup, and PI/SI."""
    import os
    from datetime import datetime

    proj = tmp_path / "proj_multirun"
    proj.mkdir()
    (proj / "Trace_Pad_Library").mkdir()
    res_dir = proj / "pi_board_Result_Files_061626_091500"
    res_dir.mkdir()

    # 1. PI board with GUI model
    pi_spd = (
        "Title WorkflowKey = 0x100000067 - LayoutWorkbench file for version 2000.20\r\n"
        ".PartialCkt CAP_100N ExtNode = 1 2\r\n"
        "xcall 1 2 sub_100n\r\n"
        ".SUBCKT sub_100n p1 p2\r\n"
        "C1 p1 p2 100n\r\n"
        ".ENDS\r\n"
        ".EndPartialCkt\r\n"
        ".Connect C1 CAP_100N Checked = 1\r\n"
        ".EndC\r\n"
        ".Connect C2 CAP_100N Checked = 1\r\n"
        ".EndC\r\n"
        ".Connect C3 CAP_100N Checked = 1\r\n"
        ".EndC\r\n"
        ".Port\r\n"
        "Port1::VDD Auto\r\n"
        ".EndPort\r\n"
        ".NetList\r\n"
        "GroundNets Color = LIME\r\n"
        "PowerNets Color = RED\r\n"
        "DGND -> GroundNets Voltage = 0\r\n"
        "VDD -> PowerNets Voltage = 0.8\r\n"
        "SIG_D0::Unselected||DropShape Color = BLUE\r\n"
        ".EndNetList\r\n"
    ).encode("utf-8")
    (proj / "pi_board.spd").write_bytes(pi_spd)

    # 2. SI board with PowerNets::BranchUnselected
    si_spd = (
        "Title WorkflowKey = 0x100000067 - LayoutWorkbench file for version 2000.20\r\n"
        ".NetList\r\n"
        "GroundNets Color = LIME\r\n"
        "PowerNets::BranchUnselected||DropShape Color = RED\r\n"
        "SIG_CLK Color = DARKGREEN\r\n"
        "SIG_DATA0 Color = DARKBLUE\r\n"
        "DGND -> GroundNets Voltage = 0\r\n"
        "VDD -> PowerNets||DropShape Color = BLUE\r\n"
        ".EndNetList\r\n"
    ).encode("utf-8")
    (proj / "si_channel.spd").write_bytes(si_spd)

    # 3. SI_DCR board with WorkflowKey 0x1000000068 (PowerDC)
    dcr_spd = (
        "Title WorkflowKey = 0x1000000068 ProductInfo = 0x10 - LayoutWorkbench file\r\n"
        ".NetList\r\n"
        "PowerNets::BranchUnselected||DropShape Color = RED\r\n"
        "SIG_CLK Color = DARKGREEN\r\n"
        "DGND -> GroundNets Voltage = 0\r\n"
        ".EndNetList\r\n"
    ).encode("utf-8")
    (proj / "si_lineDCR.spd").write_bytes(dcr_spd)

    # spdif translated at 2026-06-15 23:30:00 (late night)
    (proj / "pi_board.spdif.log").write_text(
        "BRDExtractor Version 'asi_spd 25.1'\n"
        "From file : D:/Works/pi_board.brd\n"
        "To file : D:/Works/pi_board.spd\n"
        "Monday  June 15  23:30:00  2026\n",
        encoding="utf-8",
    )

    # AMM MAP FILE CSV saved at 2026-06-15 23:45:00 (+900s after spdif)
    (proj / "pi_board.csv").write_text(
        "D:\\Works\\pi_board.csv,1.00\n"
        "AMM MAP FILE\n"
        "Device Type,Reference Designator,Model Name,Library,SubModel\n"
        "CAP_100N,C1 C2 C3 ,GRM155R61E104KA87,1005_0402,\n\n"
        "6/15/2026,23:45:00\n",
        encoding="utf-8",
    )

    # .cfg created on Run 1 next morning 2026-06-16 09:15:00 (overnight 9h45m = 35,100s after spdif!),
    # Note: on Windows filesystem ctime defaults to current test time (> June 2026 mtime), which directly
    # exercises NTFS copied-file correction (created_at > modified_at -> uses modified_at = 09:15:00)!
    cfg_path = proj / "pi_board.cfg"
    cfg_path.write_text('{"resources": [{"cpus": 24}]}', encoding="utf-8")
    t_cfg = datetime(2026, 6, 16, 9, 15, 0).timestamp()
    os.utime(cfg_path, (t_cfg, t_cfg))

    # CPU_Info.log appended on Run 1 solver start (09:25:00) and Run 2 solver start (14:08:00)
    (proj / "CPU_Info.log").write_text(
        "[2026/06/16-09:25:00]--Number of available CPUs = 24\n"
        "[2026/06/16-14:08:00]--Number of available CPUs = 24\n",
        encoding="utf-8",
    )

    # Run 2 overwrote _PowerSI.err at 2026-06-16 14:00:00
    (proj / "pi_board_PowerSI.err").write_text(
        "[2026/06/16-14:00:00]--Error Checking with Options:\n"
        '0 error(s) 0 warning(s) found in SPD file "pi_board.spd"\n',
        encoding="utf-8",
    )

    # LayerMeshesSummary.txt inside child Result_Files directory
    (res_dir / "LayerMeshesSummary.txt").write_text(
        "[Layer Name] Signal$TOP\n[Triangle Count] 120000\n\n"
        "[Layer Name] Signal$GND\n[Triangle Count] 180000\n",
        encoding="utf-8",
    )

    # Run 1 BNP (PID 11111, finished 2026-06-16 10:15:00) & Run 2 BNP (PID 22222, finished 2026-06-16 14:40:00)
    bnp1 = proj / "pi_board_061626_101500_11111.bnp"
    bnp1.write_bytes(b"x" * 1000)
    t_bnp1 = datetime(2026, 6, 16, 10, 15, 0).timestamp()
    os.utime(bnp1, (t_bnp1, t_bnp1))

    bnp2 = proj / "pi_board_061626_144000_22222.bnp"
    bnp2.write_bytes(b"y" * 1200)
    t_bnp2 = datetime(2026, 6, 16, 14, 40, 0).timestamp()
    os.utime(bnp2, (t_bnp2, t_bnp2))

    result = ScanEngine(ScanOptions(max_workers=2)).scan([proj])
    assert not result.warnings

    xlsx_path = tmp_path / "multirun_out.xlsx"
    export_to_excel(result, xlsx_path)
    wb = load_workbook(xlsx_path)

    ws_spd = wb["SPD 시뮬레이션 분석"]
    c_spd = {ws_spd.cell(1, c).value: c for c in range(1, ws_spd.max_column + 1)}
    r_map = {ws_spd.cell(r, c_spd["SPD 파일 이름"]).value: r for r in range(2, ws_spd.max_row + 1)}

    assert ws_spd.cell(r_map["pi_board.spd"], c_spd["PI/SI 유형"]).value == "PI"
    assert ws_spd.cell(r_map["si_channel.spd"], c_spd["PI/SI 유형"]).value == "SI"
    assert ws_spd.cell(r_map["si_lineDCR.spd"], c_spd["PI/SI 유형"]).value == "SI_DCR"

    r_pi = r_map["pi_board.spd"]
    assert ws_spd.cell(r_pi, c_spd["AMM CSV 시각"]).value == "2026-06-15 23:45:00"
    assert ws_spd.cell(r_pi, c_spd["AMM 매핑 RefDes 수"]).value == 3
    assert ws_spd.cell(r_pi, c_spd["변환→CSV 소요 (초)"]).value == 900.0
    # Overnight 23:45 -> 09:15 = 34,200s (unclipped!)
    assert ws_spd.cell(r_pi, c_spd["CSV→최초실행 소요 (초)"]).value == 34200.0
    # NTFS copy corrected cfg_first_at = 09:15:00 -> setup = 35,100s (not Run 2's 14:00:00!)
    assert ws_spd.cell(r_pi, c_spd["최초 CFG 시각"]).value == "2026-06-16 09:15:00"
    assert ws_spd.cell(r_pi, c_spd["세팅 소요 - CFG 기준 (초)"]).value == 35100.0
    assert ws_spd.cell(r_pi, c_spd["세팅 소요 시간 (초)"]).value == 35100.0
    assert ws_spd.cell(r_pi, c_spd["FEM 메시 삼각형 수"]).value == 300000

    # Verify Run-level sheet ("SPD 실행 이력") distinguishes Run 1 vs Run 2
    ws_runs = wb["SPD 실행 이력"]
    c_run = {ws_runs.cell(1, c).value: c for c in range(1, ws_runs.max_column + 1)}
    assert ws_runs.max_row == 3  # header + 2 runs
    assert ws_runs.cell(2, c_run["실행 순번"]).value == 1
    assert ws_runs.cell(2, c_run["실행 구분"]).value == "최초 실행"
    assert ws_runs.cell(2, c_run["프로세스 PID"]).value == "11111"
    assert ws_runs.cell(2, c_run["실행 시작 시각"]).value == "2026-06-16 09:15:00"
    assert ws_runs.cell(2, c_run["솔버 진입 시각"]).value == "2026-06-16 09:25:00"
    assert ws_runs.cell(2, c_run["전처리 T0/구간 (초)"]).value == 600.0
    assert ws_runs.cell(2, c_run["솔버 T5/구간 (초)"]).value == 3000.0
    assert ws_runs.cell(2, c_run["총 연산 - 시각차 (초)"]).value == 3600.0

    assert ws_runs.cell(3, c_run["실행 순번"]).value == 2
    assert ws_runs.cell(3, c_run["실행 구분"]).value == "재실행"
    assert ws_runs.cell(3, c_run["프로세스 PID"]).value == "22222"
    assert ws_runs.cell(3, c_run["실행 시작 시각"]).value == "2026-06-16 14:00:00"
    assert ws_runs.cell(3, c_run["솔버 진입 시각"]).value == "2026-06-16 14:08:00"
    assert ws_runs.cell(3, c_run["총 연산 - 시각차 (초)"]).value == 2400.0
    assert ws_runs.cell(3, c_run["직전 실행 후 경과 (초)"]).value == 15900.0
    wb.close()
