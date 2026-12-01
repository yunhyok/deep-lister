"""Join .spd entries, simulation byproducts, and parsed PowerSI logs into board & run rows."""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

from .models import FileEntry
from .spd import (
    AmmCsvInfo,
    AuxPowerSILogs,
    ErrLogInfo,
    OWindowRunInfo,
    ResourceProfileInfo,
    SimStatusInfo,
    SpdifLogInfo,
)

_BNP_END_RE = re.compile(
    r"^(.+)_(\d{6})_(\d{6})_(\d+)(?:_(dc|dcfitted|dcfitted_bbs|dcfittedmanually|diff|bbs)(?:_copy\d+)?)?\.bnp$",
    re.IGNORECASE,
)
_CKT_END_RE = re.compile(
    r"^(.+)_(\d{6})_(\d{6})_(\d+)(?:_([A-Za-z0-9_]+))?\.ckt$",
    re.IGNORECASE,
)
_SNP_END_RE = re.compile(
    r"^(.+)_(\d{6})_(\d{6})_(\d+)(?:_([A-Za-z0-9_]+))?\.s(\d+)p$",
    re.IGNORECASE,
)
_AUTO_END_RE = re.compile(
    r"^(.+)_(\d+)_SavedBeforeSimu\.spd\.auto$",
    re.IGNORECASE,
)
_PI_HINT_RE = re.compile(r"(?:^|[_\-\s\\])(?:pi|pdn|decap|power)(?:[_\-\s\\.]|$)", re.IGNORECASE)
_SI_HINT_RE = re.compile(
    r"(?:^|[_\-\s\\])(?:si|linedcr|serdes|ddr|mipi|pcie|raa)(?:[_\-\s\\.]|$)", re.IGNORECASE
)


def _parse_mmddyy_hhmmss(mdy: str, hms: str) -> datetime | None:
    try:
        return datetime(
            2000 + int(mdy[4:6]),
            int(mdy[0:2]),
            int(mdy[2:4]),
            int(hms[0:2]),
            int(hms[2:4]),
            int(hms[4:6]),
        )
    except ValueError:
        return None


def _effective_first_time(
    created_at: datetime | None, modified_at: datetime | None
) -> datetime | None:
    """Return earliest timestamp, correcting NTFS file copies where created_at > modified_at."""
    if created_at is not None and modified_at is not None:
        return created_at if created_at <= modified_at else modified_at
    return created_at if created_at is not None else modified_at


@dataclass(slots=True)
class SpdSimulationRow:
    """Consolidated per-.spd simulation complexity, resource, and raw timing record."""

    directory: str
    spd_name: str
    spd_size: int
    created_at: datetime | None
    modified_at: datetime | None
    active_nets: int
    port_count: int
    metal_layers: int
    component_types: int
    refdes_count: int
    modeled_types: int
    modeled_refdes: int
    model_source: str
    pi_si_type: str  # "PI", "SI", "PI_DC", "SI_DCR", "PI+SI", "Other"
    workflow: str
    run_count: int
    main_bnp_bytes: int | None
    total_bnp_bytes: int | None
    spdif_at: datetime | None
    spdif_match: str  # "ExactLog", "ExactFile", "ParentLog", "ParentFile", ""
    spdif_rank: int | None  # 1 = first setup in that spdif family, 2+ = subsequent/derived
    amm_csv_at: datetime | None
    amm_csv_bytes: int | None
    amm_mapped_refdes: int | None
    spdif_to_csv_sec: float | None
    csv_to_cfg_sec: float | None
    injected_spd_at: datetime | None
    injected_spd_bytes: int | None
    inject_elapsed_sec: float | None  # base.spd -> base_injected.spd seconds when paired
    cfg_first_at: datetime | None
    setup_cfg_sec: float | None  # raw (cfg_first_at - spdif_at) seconds
    sim_start_at: datetime | None
    solver_start_at: datetime | None
    sim_end_at: datetime | None
    setup_sec: float | None  # raw (first readiness/run start - spdif_at) seconds
    preproc_sec: float | None
    solve_sec: float | None
    log_sim_sec: float | None
    file_sim_sec: float | None
    rerun_median_sec: float | None
    mesh_triangles: int | None
    unknowns: int | None
    nonzeros: int | None
    sampling_points: int | None
    cpu_count: int | None
    peak_memory_mb: float | None
    host_name: str
    time_source: str


@dataclass(slots=True)
class SpdRunRow:
    """Individual simulation execution record (1 row per run, distinguishing Run 1 vs Reruns)."""

    directory: str
    spd_name: str
    spd_size: int
    pi_si_type: str
    workflow: str
    model_source: str
    active_nets: int
    port_count: int
    refdes_count: int
    modeled_refdes: int
    run_index: int  # 1 = first run, 2+ = rerun
    run_kind: str  # "최초 실행", "재실행"
    pid: str
    start_at: datetime | None
    start_source: str
    solver_start_at: datetime | None
    end_at: datetime | None
    preproc_sec: float | None  # ResourceProfile [T0] or (solver_start_at - start_at)
    solve_sec: float | None  # ResourceProfile [T5] or (end_at - solver_start_at)
    log_total_sec: float | None  # ResourceProfile [T7] / [Total Simulation Time]
    wall_total_sec: float | None  # raw (end_at - start_at)
    since_prev_end_sec: float | None  # raw (end_at - prev_run.end_at) for reruns
    main_bnp_bytes: int | None
    total_bnp_bytes: int | None
    mesh_triangles: int | None
    unknowns: int | None
    nonzeros: int | None
    sampling_points: int | None
    cpu_count: int | None
    peak_memory_mb: float | None
    host_name: str


def _classify_pi_si(
    entry: FileEntry,
    stem_low: str,
    err_kind: str | None,
    has_dc_bnp: bool,
    has_diff_bnp: bool,
    has_amm_csv: bool,
    has_sim_status: bool,
    has_ac_bnp: bool,
) -> str:
    """Classify .spd into PI / SI / PI_DC / SI_DCR / PI+SI without relying on pre-6/17 CSVs."""
    wf_key = (entry.spd_workflow_key or "").lower()
    is_dc_engine = (
        wf_key.endswith("68")
        or err_kind == "PowerDC"
        or (has_sim_status and not has_ac_bnp)
    )
    full_path = f"{entry.directory}\\{entry.name}"

    if is_dc_engine:
        if (
            "linedcr" in stem_low
            or bool(entry.spd_power_branch_disabled)
            or (_SI_HINT_RE.search(stem_low) and not _PI_HINT_RE.search(stem_low))
        ):
            return "SI_DCR"
        return "PI_DC"

    modeled_ref = entry.spd_modeled_refdes or 0
    pwr_nets = entry.spd_active_power_nets or 0
    sig_nets = entry.spd_active_signal_nets or 0

    strong_pi = has_dc_bnp or modeled_ref > 0 or has_amm_csv or ("inject" in stem_low)
    strong_si = has_diff_bnp or bool(entry.spd_power_branch_disabled)

    if strong_pi and has_diff_bnp:
        return "PI+SI"
    if strong_pi:
        return "PI"
    if strong_si:
        return "SI"

    if pwr_nets > 0 and sig_nets == 0:
        return "PI"
    if sig_nets > 0 and pwr_nets == 0:
        return "SI"
    if _PI_HINT_RE.search(full_path) and not _SI_HINT_RE.search(entry.name):
        return "PI"
    if _SI_HINT_RE.search(full_path) and not _PI_HINT_RE.search(entry.name):
        return "SI"
    if pwr_nets > 0 and sig_nets > 0:
        return "PI+SI"
    return "Other"


def build_spd_analysis(
    entries: Iterable[FileEntry],
    aux_logs: AuxPowerSILogs | None = None,
) -> tuple[list[SpdSimulationRow], list[SpdRunRow]]:
    """Build consolidated per-.spd rows and per-execution run rows."""
    if aux_logs is None:
        aux_logs = AuxPowerSILogs()

    by_dir: dict[str, list[FileEntry]] = defaultdict(list)
    spd_entries: list[FileEntry] = []
    for e in entries:
        by_dir[e.directory].append(e)
        if e.spd_active_nets is not None:
            spd_entries.append(e)

    if not spd_entries:
        return [], []

    spdif_by_dir: dict[str, list[SpdifLogInfo]] = defaultdict(list)
    for sl in aux_logs.spdif_logs:
        spdif_by_dir[sl.directory].append(sl)

    err_by_dir_spd: dict[tuple[str, str], ErrLogInfo] = {}
    for el in aux_logs.err_logs:
        err_by_dir_spd[(el.directory, el.spd_name.lower())] = el

    amm_by_dir_csv: dict[tuple[str, str], AmmCsvInfo] = {}
    amm_by_dir: dict[str, list[AmmCsvInfo]] = defaultdict(list)
    for ac in aux_logs.amm_csvs:
        amm_by_dir_csv[(ac.directory, ac.csv_name.lower())] = ac
        amm_by_dir[ac.directory].append(ac)

    ow_by_dir_spd: dict[tuple[str, str], list[OWindowRunInfo]] = defaultdict(list)
    for ow in aux_logs.owindow_runs:
        ow_by_dir_spd[(ow.directory, ow.spd_name.lower())].append(ow)

    # ResourceProfile, SimulationStatus, and LayerMeshesSummary may live in d OR child *_Result_Files_*
    rp_by_dir_spd: dict[tuple[str, str], list[ResourceProfileInfo]] = defaultdict(list)
    for rp in aux_logs.resource_profiles:
        spd_low = rp.spd_name.lower()
        rp_by_dir_spd[(rp.directory, spd_low)].append(rp)
        parent_dir = (
            rp.directory.replace("/", "\\").rsplit("\\", 1)[0]
            if ("\\" in rp.directory or "/" in rp.directory)
            else ""
        )
        if parent_dir:
            rp_by_dir_spd[(parent_dir, spd_low)].append(rp)

    sim_status_by_parent_stem: dict[tuple[str, str], list[SimStatusInfo]] = defaultdict(list)
    for ss in aux_logs.sim_statuses:
        stem_l = ss.spd_stem.lower()
        sim_status_by_parent_stem[(ss.directory, stem_l)].append(ss)
        parent_dir = (
            ss.directory.replace("/", "\\").rsplit("\\", 1)[0]
            if ("\\" in ss.directory or "/" in ss.directory)
            else ""
        )
        if parent_dir:
            sim_status_by_parent_stem[(parent_dir, stem_l)].append(ss)

    mesh_by_parent_prefix: list[tuple[str, str, int]] = []
    for m_dir, tri in aux_logs.mesh_triangles_by_dir.items():
        norm = m_dir.replace("/", "\\")
        if "\\" in norm:
            p_dir, leaf = norm.rsplit("\\", 1)
            mesh_by_parent_prefix.append((p_dir, leaf.lower(), tri))

    rows: list[SpdSimulationRow] = []
    run_rows: list[SpdRunRow] = []

    for e in spd_entries:
        d = e.directory
        fn = e.name
        fn_low = fn.lower()
        stem = fn[:-4] if fn_low.endswith(".spd") else fn
        stem_low = stem.lower()
        dfiles = by_dir[d]

        cfg_ct = cfg_mt = opt_ct = opt_mt = err_ct = err_mt = tcl_at = None
        raw_csv_entry: FileEntry | None = None
        err_kind: str | None = None
        file_spdif_exact: tuple[datetime | None, datetime | None] | None = None
        file_spdif_all: list[tuple[str, datetime | None, datetime | None]] = []
        autos_by_pid: dict[str, datetime] = {}
        autos_all: list[datetime] = []
        bnps: list[tuple[datetime | None, str, str, datetime | None, int]] = []
        ckts: list[tuple[datetime | None, str, str, datetime | None]] = []
        snps: list[tuple[datetime | None, str, int]] = []
        spd_siblings: dict[str, FileEntry] = {}

        for x in dfiles:
            xfn = x.name
            xlow = xfn.lower()
            if xlow.endswith(".spd"):
                spd_siblings[xfn[:-4].lower()] = x
            elif xlow.endswith(".spdif.log"):
                s_base = xfn[:-10]
                file_spdif_all.append((s_base, x.created_at, x.modified_at))
                if xlow == stem_low + ".spdif.log":
                    file_spdif_exact = (x.created_at, x.modified_at)
            elif xlow == stem_low + ".cfg":
                cfg_ct, cfg_mt = x.created_at, x.modified_at
            elif xlow == stem_low + ".csv":
                raw_csv_entry = x
            elif xlow == stem_low + "_options.xml":
                opt_ct, opt_mt = x.created_at, x.modified_at
            elif xlow == stem_low + "_powersi.err":
                err_ct, err_mt, err_kind = x.created_at, x.modified_at, "PowerSI"
            elif xlow == stem_low + "_powerdc.err" and err_kind != "PowerSI":
                err_ct, err_mt, err_kind = x.created_at, x.modified_at, "PowerDC"
            elif xlow == stem_low + "_temppdc_2dem.tcl":
                tcl_at = _effective_first_time(x.created_at, x.modified_at)

            if xlow.endswith(".spd.auto"):
                m = _AUTO_END_RE.match(xfn)
                if m and m.group(1).lower() == stem_low:
                    at = x.modified_at or x.created_at
                    if at is not None:
                        autos_by_pid[m.group(2)] = at
                        autos_all.append(at)
            elif xlow.endswith(".bnp"):
                m = _BNP_END_RE.match(xfn)
                if m and m.group(1).lower() == stem_low:
                    ndt = _parse_mmddyy_hhmmss(m.group(2), m.group(3))
                    bnps.append(
                        (ndt, m.group(4), (m.group(5) or "plain").lower(), x.modified_at, x.size)
                    )
                elif xlow == stem_low + ".bnp":
                    bnps.append((x.modified_at, "none", "plain", x.modified_at, x.size))
            elif xlow.endswith(".ckt"):
                m = _CKT_END_RE.match(xfn)
                if m and m.group(1).lower() == stem_low:
                    ndt = _parse_mmddyy_hhmmss(m.group(2), m.group(3))
                    ckts.append((ndt, m.group(4), (m.group(5) or "plain").lower(), x.modified_at))
            elif ".s" in xlow and xlow.endswith("p"):
                # Never use .sNp modified_at for timing (post-edited for Ansys); only extract port count N and filename Run ID
                m = _SNP_END_RE.match(xfn)
                if m and m.group(1).lower() == stem_low:
                    ndt = _parse_mmddyy_hhmmss(m.group(2), m.group(3))
                    snps.append((ndt, m.group(4), int(m.group(6))))

        # Check Trace_Pad_Library\<stem>_lossy.lib for preprocessing-end / solver-entry marker
        lossy_lib_at: datetime | None = None
        target_lib = stem_low + "_lossy.lib"
        for sub_sep in ("\\", "/"):
            sub_entries = by_dir.get(f"{d}{sub_sep}Trace_Pad_Library")
            if sub_entries:
                for lx in sub_entries:
                    if lx.name.lower() == target_lib:
                        lossy_lib_at = _effective_first_time(lx.created_at, lx.modified_at)
                        break
            if lossy_lib_at is not None:
                break

        # Cluster BNPs into distinct Simulation Runs (grouping DC -> DCfitted -> DCfitted_bbs -> plain under same PID)
        by_pid: dict[str, list[tuple[datetime | None, str, str, datetime | None, int]]] = (
            defaultdict(list)
        )
        for b in bnps:
            by_pid[b[1]].append(b)

        runs: list[dict] = []
        for pid, blist in by_pid.items():
            blist.sort(key=lambda b: (b[0] or b[3] or datetime.min, b[2] != "plain"))
            cur: list[tuple[datetime | None, str, str, datetime | None, int]] = []
            has_plain = False
            for b in blist:
                t, sfx = b[0] or b[3], b[2]
                if not cur:
                    cur.append(b)
                    has_plain = sfx == "plain"
                else:
                    prev_t = cur[-1][0] or cur[-1][3]
                    gap = (t - prev_t).total_seconds() if (t and prev_t) else 0.0
                    if gap <= 30 and not (sfx == "plain" and has_plain):
                        cur.append(b)
                        has_plain = has_plain or (sfx == "plain")
                    elif (
                        not has_plain
                        and sfx in ("dcfitted", "dcfitted_bbs", "plain", "diff", "bbs")
                        and gap <= 12 * 3600
                    ):
                        cur.append(b)
                        has_plain = has_plain or (sfx == "plain")
                    else:
                        runs.append(_summarize_bnp_run(pid, cur, ckts, snps))
                        cur = [b]
                        has_plain = sfx == "plain"
            if cur:
                runs.append(_summarize_bnp_run(pid, cur, ckts, snps))

        # Fallback if BNPs were cleaned up leaving timestamped .ckt files
        if not runs and ckts:
            by_pid_ckt: dict[tuple[str, datetime | None], list] = defaultdict(list)
            for c in ckts:
                by_pid_ckt[(c[1], c[0])].append(c)
            for (pid, ndt), clist in by_pid_ckt.items():
                times = [c[3] or c[0] for c in clist if (c[3] or c[0])]
                end_t = max(times) if times else ndt
                rel_ports = [s[2] for s in snps if s[1] == pid]
                runs.append(
                    {
                        "pid": pid,
                        "first_bnp_t": ndt,
                        "end_t": end_t,
                        "main_bnp_bytes": None,
                        "total_bnp_bytes": None,
                        "has_dc": any("dc" in c[2] for c in clist),
                        "has_diff": any("diff" in c[2] for c in clist),
                        "ports": max(rel_ports) if rel_ports else None,
                    }
                )

        runs.sort(key=lambda r: r["end_t"] or datetime.min)

        # Auxiliary logs for this SPD
        rp_list = rp_by_dir_spd.get((d, fn_low), [])
        rp_with_sim = [r for r in rp_list if r.total_sim_sec is not None]
        rp_best: ResourceProfileInfo | None = (
            rp_with_sim[-1] if rp_with_sim else (rp_list[-1] if rp_list else None)
        )

        ow_list = sorted(
            ow_by_dir_spd.get((d, fn_low), []),
            key=lambda o: o.start_at or datetime.min,
        )
        ss_list = sorted(
            sim_status_by_parent_stem.get((d, stem_low), []),
            key=lambda s: s.start_at or datetime.min,
        )
        cpu_dts = sorted(aux_logs.cpu_info_timestamps.get(d, []))

        # FEM mesh triangles (either in d directly or child <stem>_Result_Files_* folder)
        mesh_triangles = aux_logs.mesh_triangles_by_dir.get(d)
        if mesh_triangles is None:
            cand_tris = [
                tri
                for p_dir, leaf_low, tri in mesh_by_parent_prefix
                if p_dir == d and leaf_low.startswith(stem_low + "_result_files")
            ]
            if cand_tris:
                mesh_triangles = max(cand_tris)

        # Match AMM CSV (<stem>.csv exact first, then parent prefix AMM CSV if derived stem)
        amm_info = amm_by_dir_csv.get((d, stem_low + ".csv"))
        if amm_info is None and amm_by_dir.get(d):
            pref_amms = [
                ac
                for ac in amm_by_dir[d]
                if stem_low.startswith(ac.csv_name[:-4].lower() + "_")
            ]
            if pref_amms:
                pref_amms.sort(key=lambda a: -len(a.csv_name))
                amm_info = pref_amms[0]

        amm_csv_at: datetime | None = None
        amm_csv_bytes: int | None = None
        amm_mapped_refdes: int | None = None
        if amm_info is not None:
            amm_csv_at = amm_info.saved_at or amm_info.file_time
            amm_csv_bytes = amm_info.size_bytes
            amm_mapped_refdes = amm_info.mapped_refdes
        elif raw_csv_entry is not None:
            amm_csv_at = _effective_first_time(
                raw_csv_entry.created_at, raw_csv_entry.modified_at
            )
            amm_csv_bytes = raw_csv_entry.size

        # Match spdif.log
        spdif_at: datetime | None = None
        spdif_match = ""
        dir_spdif_logs = spdif_by_dir.get(d, [])
        exact_logs = [
            sl
            for sl in dir_spdif_logs
            if sl.to_spd_name.lower() == fn_low or sl.log_name.lower() == stem_low + ".spdif.log"
        ]
        if exact_logs:
            sl = exact_logs[0]
            if sl.translated_at is not None:
                spdif_at, spdif_match = sl.translated_at, "ExactLog"
            elif sl.file_time is not None:
                spdif_at, spdif_match = sl.file_time, "ExactFile"

        if spdif_at is None and file_spdif_exact is not None:
            ft = _effective_first_time(file_spdif_exact[0], file_spdif_exact[1])
            if ft is not None:
                spdif_at, spdif_match = ft, "ExactFile"

        if spdif_at is None and dir_spdif_logs:
            parent_cands: list[tuple[int, datetime, str]] = []
            for sl in dir_spdif_logs:
                base_s = sl.log_name[:-10].lower()
                if base_s and stem_low.startswith(base_s):
                    if sl.translated_at is not None:
                        parent_cands.append((len(base_s), sl.translated_at, "ParentLog"))
                    elif sl.file_time is not None:
                        parent_cands.append((len(base_s), sl.file_time, "ParentFile"))
            if parent_cands:
                parent_cands.sort(key=lambda z: (-z[0], z[1]))
                spdif_at, spdif_match = parent_cands[0][1], parent_cands[0][2]

        if spdif_at is None and file_spdif_all:
            f_cands: list[tuple[int, datetime]] = []
            for s_base, s_ct, s_mt in file_spdif_all:
                if s_base and stem_low.startswith(s_base.lower()):
                    ft = _effective_first_time(s_ct, s_mt)
                    if ft is not None:
                        f_cands.append((len(s_base), ft))
            if f_cands:
                f_cands.sort(key=lambda z: (-z[0], z[1]))
                spdif_at, spdif_match = f_cands[0][1], "ParentFile"

        # Paired _injected.spd timestamp, size, and base -> injected elapsed seconds
        injected_spd_at: datetime | None = None
        injected_spd_bytes: int | None = None
        inject_elapsed_sec: float | None = None
        if "inject" in stem_low or e.spd_model_source == "Injector":
            if "inject" in stem_low:
                injected_spd_at = _effective_first_time(e.created_at, e.modified_at)
                injected_spd_bytes = e.size
                base_stem = re.sub(r"_injected.*$", "", stem_low, flags=re.IGNORECASE)
                base_entry = spd_siblings.get(base_stem)
                if base_entry is not None and base_entry is not e:
                    bt = _effective_first_time(base_entry.created_at, base_entry.modified_at)
                    if bt and injected_spd_at:
                        inject_elapsed_sec = round((injected_spd_at - bt).total_seconds(), 1)
        else:
            inj_sibs = [
                sib
                for s_k, sib in spd_siblings.items()
                if s_k.startswith(stem_low + "_inject")
            ]
            if inj_sibs:
                inj_sibs.sort(
                    key=lambda s: _effective_first_time(s.created_at, s.modified_at)
                    or datetime.max
                )
                s0 = inj_sibs[0]
                injected_spd_at = _effective_first_time(s0.created_at, s0.modified_at)
                injected_spd_bytes = s0.size

        # Match ErrLogInfo internal timestamp
        err_info = err_by_dir_spd.get((d, fn_low))
        err_log_dt = err_info.checked_at if err_info else None
        if err_info and err_kind is None:
            err_kind = err_info.kind

        # Workflow & PI/SI classification
        has_dc_bnp = any(r["has_dc"] for r in runs)
        has_dc = has_dc_bnp or err_kind == "PowerDC" or (tcl_at is not None) or bool(ss_list)
        has_diff = any(r["has_diff"] for r in runs)
        pi_si_type = _classify_pi_si(
            entry=e,
            stem_low=stem_low,
            err_kind=err_kind,
            has_dc_bnp=has_dc_bnp,
            has_diff_bnp=has_diff,
            has_amm_csv=(amm_csv_at is not None),
            has_sim_status=bool(ss_list),
            has_ac_bnp=bool(runs),
        )

        if not runs and rp_best is None and not ss_list:
            workflow = "PowerDC" if err_kind == "PowerDC" else "Unrun"
        elif (err_kind == "PowerDC" or ss_list) and not runs:
            workflow = "PowerDC"
        elif has_diff and not has_dc:
            workflow = "SI_Diff"
        elif has_dc:
            workflow = "PI_DCfitted"
        else:
            workflow = "Standard_AC"

        # CFG first-run timestamp (NTFS copy-corrected: min(ctime, mtime))
        cfg_first_at = _effective_first_time(cfg_ct, cfg_mt)
        opt_eff_first = _effective_first_time(opt_ct, opt_mt)
        err_eff_first = _effective_first_time(err_ct, err_mt)

        # Port count & default CPU count
        ports = e.spd_port_count or 0
        if ports == 0 and rp_best and rp_best.ports:
            ports = rp_best.ports
        if ports == 0 and runs and runs[0]["ports"]:
            ports = runs[0]["ports"]
        cfg_cpu = aux_logs.cfg_cpus.get((d, stem_low + ".cfg"))

        # Build per-execution run records (1 row per run)
        spd_run_records: list[SpdRunRow] = []

        if runs:
            total_runs = len(runs)
            for idx0, r_item in enumerate(runs):
                r_num = idx0 + 1
                is_first = r_num == 1
                is_last = r_num == total_runs
                prev_end = runs[idx0 - 1]["end_t"] if idx0 > 0 else None
                end_t = r_item["end_t"]
                bound_t = r_item["first_bnp_t"] or end_t
                pid = r_item["pid"]

                # Match ResourceProfile to this specific run
                rp_m: ResourceProfileInfo | None = None
                for cand_rp in rp_list:
                    if (
                        cand_rp.sim_end_at is not None
                        and end_t is not None
                        and abs((cand_rp.sim_end_at - end_t).total_seconds()) <= 600
                    ):
                        rp_m = cand_rp
                        break
                if rp_m is None and is_last and rp_best is not None and rp_best.sim_end_at is None:
                    rp_m = rp_best

                # Match OWindowRunInfo to this specific run
                ow_m: OWindowRunInfo | None = None
                for cand_ow in ow_list:
                    if cand_ow.start_at is None:
                        continue
                    if bound_t and cand_ow.start_at > bound_t:
                        continue
                    if prev_end and cand_ow.start_at <= prev_end:
                        continue
                    ow_m = cand_ow

                # Determine run start timestamp & source (strictly distinguishing Run 1 vs Rerun)
                st_at: datetime | None = None
                st_src = ""
                pid_auto = autos_by_pid.get(pid)

                if rp_m is not None and rp_m.sim_start_at is not None:
                    st_at, st_src = rp_m.sim_start_at, "RP_Start"
                elif ow_m is not None and ow_m.start_at is not None:
                    st_at, st_src = ow_m.start_at, "OWindow"
                elif pid_auto is not None and (not bound_t or pid_auto <= bound_t):
                    st_at, st_src = pid_auto, "AutoSpd_PID"
                elif total_runs == 1:
                    # Note: _PowerSI.err and _Options.xml may reflect an aborted retry after cfg creation,
                    # so for actual solver duration of the completed run check ErrLog -> ErrFile -> OptFile -> CfgFirst -> AutoSpd
                    for lbl, cand in (
                        ("ErrLog", err_log_dt),
                        ("ErrFile", err_mt),
                        ("OptFile", opt_mt),
                        ("CfgFirst", cfg_first_at),
                        ("AutoSpd", max(autos_all) if autos_all else None),
                    ):
                        if cand is not None and bound_t is not None and cand <= bound_t:
                            st_at, st_src = cand, lbl
                            break
                elif is_first:
                    # Multi-run Run 1: never use overwritten _PowerSI.err / _Options.xml mtime!
                    for lbl, cand in (
                        ("CfgFirst", cfg_first_at),
                        ("OptCTime", opt_eff_first if (opt_ct and opt_mt and opt_ct < opt_mt) else None),
                        ("ErrCTime", err_eff_first if (err_ct and err_mt and err_ct < err_mt) else None),
                    ):
                        if cand is not None and bound_t is not None and cand <= bound_t:
                            st_at, st_src = cand, lbl
                            break
                elif is_last:
                    # Multi-run Latest Run: _PowerSI.err and _Options.xml reflect the latest execution
                    for lbl, cand in (
                        ("ErrLog", err_log_dt),
                        ("ErrFile", err_mt),
                        ("OptFile", opt_mt),
                        ("CfgMTime", cfg_mt),
                    ):
                        if (
                            cand is not None
                            and bound_t is not None
                            and cand <= bound_t
                            and (prev_end is None or cand > prev_end)
                        ):
                            st_at, st_src = cand, lbl
                            break

                # Solver entry timestamp (end of preprocessing)
                solv_at: datetime | None = ow_m.solver_start_at if ow_m else None
                low_bound = st_at or prev_end
                if solv_at is None and cpu_dts and end_t is not None:
                    c_matches = [
                        ct_d
                        for ct_d in cpu_dts
                        if ct_d <= end_t and (low_bound is None or ct_d >= low_bound)
                    ]
                    if c_matches:
                        solv_at = c_matches[-1] if is_last else c_matches[0]
                if solv_at is None and is_last and end_t is not None:
                    for lib_cand in (lossy_lib_at, tcl_at):
                        if (
                            lib_cand is not None
                            and lib_cand <= end_t
                            and (low_bound is None or lib_cand >= low_bound)
                        ):
                            solv_at = lib_cand
                            break

                pre_s = rp_m.preproc_sec if (rp_m and rp_m.preproc_sec is not None) else None
                if pre_s is None and st_at and solv_at and solv_at >= st_at:
                    pre_s = round((solv_at - st_at).total_seconds(), 1)

                sol_s = rp_m.solve_sec if (rp_m and rp_m.solve_sec is not None) else None
                if sol_s is None and solv_at and end_t and end_t >= solv_at:
                    sol_s = round((end_t - solv_at).total_seconds(), 1)

                log_tot_s = rp_m.total_sim_sec if rp_m else None
                wall_tot_s = (
                    round((end_t - st_at).total_seconds(), 1) if (st_at and end_t) else None
                )
                since_prev_s = (
                    round((end_t - prev_end).total_seconds(), 1)
                    if (prev_end and end_t)
                    else None
                )

                r_ports = r_item["ports"] or ports
                r_cpu = (rp_m.cpu_count if (rp_m and rp_m.cpu_count) else None) or cfg_cpu

                spd_run_records.append(
                    SpdRunRow(
                        directory=d,
                        spd_name=fn,
                        spd_size=e.size,
                        pi_si_type=pi_si_type,
                        workflow=workflow,
                        model_source=e.spd_model_source or "None",
                        active_nets=e.spd_active_nets or 0,
                        port_count=r_ports,
                        refdes_count=e.spd_refdes_count or 0,
                        modeled_refdes=e.spd_modeled_refdes or 0,
                        run_index=r_num,
                        run_kind="최초 실행" if is_first else "재실행",
                        pid=pid,
                        start_at=st_at,
                        start_source=st_src,
                        solver_start_at=solv_at,
                        end_at=end_t,
                        preproc_sec=pre_s,
                        solve_sec=sol_s,
                        log_total_sec=log_tot_s,
                        wall_total_sec=wall_tot_s,
                        since_prev_end_sec=since_prev_s,
                        main_bnp_bytes=r_item["main_bnp_bytes"],
                        total_bnp_bytes=r_item["total_bnp_bytes"],
                        mesh_triangles=mesh_triangles,
                        unknowns=rp_m.unknowns if rp_m else None,
                        nonzeros=rp_m.nonzeros if rp_m else None,
                        sampling_points=rp_m.sampling_points if rp_m else None,
                        cpu_count=r_cpu,
                        peak_memory_mb=round(rp_m.peak_memory_mb, 1)
                        if (rp_m and rp_m.peak_memory_mb is not None)
                        else None,
                        host_name=rp_m.host_name if rp_m else "",
                    )
                )

        elif rp_list or ss_list:
            # PowerDC or log-only runs without .bnp/.ckt
            log_runs_src = rp_list if rp_list else ss_list
            for idx0, lr in enumerate(log_runs_src):
                r_num = idx0 + 1
                if isinstance(lr, ResourceProfileInfo):
                    st_at = lr.sim_start_at
                    ed_at = lr.sim_end_at
                    pre_s = lr.preproc_sec
                    sol_s = lr.solve_sec
                    ltot_s = lr.total_sim_sec
                    wtot_s = (
                        round((ed_at - st_at).total_seconds(), 1) if (st_at and ed_at) else None
                    )
                    st_src = "RP_Only"
                    unk = lr.unknowns
                    nnz = lr.nonzeros
                    smp = lr.sampling_points
                    rcpu = lr.cpu_count or cfg_cpu
                    rmem = round(lr.peak_memory_mb, 1) if lr.peak_memory_mb is not None else None
                    rhost = lr.host_name
                else:
                    st_at = lr.start_at
                    ed_at = lr.end_at
                    pre_s = None
                    sol_s = None
                    ltot_s = None
                    wtot_s = (
                        round((ed_at - st_at).total_seconds(), 1) if (st_at and ed_at) else None
                    )
                    st_src = "SimStatus"
                    unk = nnz = smp = None
                    rcpu = cfg_cpu
                    rmem = None
                    rhost = ""
                spd_run_records.append(
                    SpdRunRow(
                        directory=d,
                        spd_name=fn,
                        spd_size=e.size,
                        pi_si_type=pi_si_type,
                        workflow=workflow,
                        model_source=e.spd_model_source or "None",
                        active_nets=e.spd_active_nets or 0,
                        port_count=ports,
                        refdes_count=e.spd_refdes_count or 0,
                        modeled_refdes=e.spd_modeled_refdes or 0,
                        run_index=r_num,
                        run_kind="최초 실행" if r_num == 1 else "재실행",
                        pid="log",
                        start_at=st_at,
                        start_source=st_src,
                        solver_start_at=tcl_at or lossy_lib_at,
                        end_at=ed_at,
                        preproc_sec=pre_s,
                        solve_sec=sol_s,
                        log_total_sec=ltot_s,
                        wall_total_sec=wtot_s,
                        since_prev_end_sec=None,
                        main_bnp_bytes=None,
                        total_bnp_bytes=None,
                        mesh_triangles=mesh_triangles,
                        unknowns=unk,
                        nonzeros=nnz,
                        sampling_points=smp,
                        cpu_count=rcpu,
                        peak_memory_mb=rmem,
                        host_name=rhost,
                    )
                )

        run_rows.extend(spd_run_records)

        # Summarize board-level timing on SpdSimulationRow
        src_parts: list[str] = []
        if spdif_match:
            src_parts.append(spdif_match)

        sim_start_at: datetime | None = None
        solver_start_at: datetime | None = None
        sim_end_at: datetime | None = None
        file_sim_sec: float | None = None
        preproc_sec: float | None = rp_best.preproc_sec if rp_best else None
        solve_sec: float | None = rp_best.solve_sec if rp_best else None
        log_sim_sec: float | None = rp_best.total_sim_sec if rp_best else None

        if spd_run_records:
            first_r = spd_run_records[0]
            sim_start_at = first_r.start_at
            solver_start_at = first_r.solver_start_at
            sim_end_at = first_r.end_at
            if preproc_sec is None:
                preproc_sec = first_r.preproc_sec
            if solve_sec is None:
                solve_sec = first_r.solve_sec
            if first_r.wall_total_sec is not None:
                file_sim_sec = first_r.wall_total_sec
            elif spd_run_records[-1].wall_total_sec is not None:
                file_sim_sec = spd_run_records[-1].wall_total_sec
            if first_r.start_source:
                src_parts.append(first_r.start_source)
            src_parts.append(
                "BNP_End"
                if len(runs) == 1
                else (f"BNP_Multi({len(runs)})" if runs else first_r.start_source)
            )
        else:
            pre_cands = [
                t
                for t in (
                    cfg_first_at,
                    err_log_dt,
                    err_eff_first,
                    opt_eff_first,
                    err_mt,
                    cfg_mt,
                    opt_mt,
                )
                if t is not None
            ]
            if pre_cands:
                sim_start_at = min(pre_cands)
                src_parts.append("ConfigOnly")

        rerun_median_sec: float | None = None
        if len(runs) >= 2:
            ivs = [
                (runs[i]["end_t"] - runs[i - 1]["end_t"]).total_seconds()
                for i in range(1, len(runs))
                if runs[i]["end_t"] and runs[i - 1]["end_t"] and runs[i]["end_t"] > runs[i - 1]["end_t"]
            ]
            if ivs:
                rerun_median_sec = round(float(statistics.median(ivs)), 1)

        # Raw unclipped setup intervals (no lunch/overnight/8h exclusion!)
        setup_cfg_sec: float | None = (
            round((cfg_first_at - spdif_at).total_seconds(), 1)
            if (spdif_at is not None and cfg_first_at is not None)
            else None
        )

        # Primary setup readiness anchor: prefer cfg_first_at when available (never overwritten on reruns!),
        # else first run's sim_start_at, else injected .spd save timestamp when unrun
        setup_ready_at = cfg_first_at or sim_start_at
        if setup_ready_at is None and e.spd_model_source == "Injector":
            setup_ready_at = _effective_first_time(e.created_at, e.modified_at)
        setup_sec: float | None = (
            round((setup_ready_at - spdif_at).total_seconds(), 1)
            if (spdif_at is not None and setup_ready_at is not None)
            else None
        )

        spdif_to_csv_sec: float | None = (
            round((amm_csv_at - spdif_at).total_seconds(), 1)
            if (spdif_at is not None and amm_csv_at is not None)
            else None
        )
        first_exec_anchor = cfg_first_at or sim_start_at
        csv_to_cfg_sec: float | None = (
            round((first_exec_anchor - amm_csv_at).total_seconds(), 1)
            if (amm_csv_at is not None and first_exec_anchor is not None)
            else None
        )

        cpu_count = (rp_best.cpu_count if (rp_best and rp_best.cpu_count) else None) or cfg_cpu
        run_count = len(spd_run_records)
        main_bnp = runs[0]["main_bnp_bytes"] if runs else None
        total_bnp = runs[0]["total_bnp_bytes"] if runs else None

        rows.append(
            SpdSimulationRow(
                directory=d,
                spd_name=fn,
                spd_size=e.size,
                created_at=e.created_at,
                modified_at=e.modified_at,
                active_nets=e.spd_active_nets or 0,
                port_count=ports,
                metal_layers=e.spd_metal_layers or 0,
                component_types=e.spd_component_types or 0,
                refdes_count=e.spd_refdes_count or 0,
                modeled_types=e.spd_modeled_types or 0,
                modeled_refdes=e.spd_modeled_refdes or 0,
                model_source=e.spd_model_source or "None",
                pi_si_type=pi_si_type,
                workflow=workflow,
                run_count=run_count,
                main_bnp_bytes=main_bnp,
                total_bnp_bytes=total_bnp,
                spdif_at=spdif_at,
                spdif_match=spdif_match,
                spdif_rank=None,
                amm_csv_at=amm_csv_at,
                amm_csv_bytes=amm_csv_bytes,
                amm_mapped_refdes=amm_mapped_refdes,
                spdif_to_csv_sec=spdif_to_csv_sec,
                csv_to_cfg_sec=csv_to_cfg_sec,
                injected_spd_at=injected_spd_at,
                injected_spd_bytes=injected_spd_bytes,
                inject_elapsed_sec=inject_elapsed_sec,
                cfg_first_at=cfg_first_at,
                setup_cfg_sec=setup_cfg_sec,
                sim_start_at=sim_start_at,
                solver_start_at=solver_start_at,
                sim_end_at=sim_end_at,
                setup_sec=setup_sec,
                preproc_sec=preproc_sec,
                solve_sec=solve_sec,
                log_sim_sec=log_sim_sec,
                file_sim_sec=file_sim_sec,
                rerun_median_sec=rerun_median_sec,
                mesh_triangles=mesh_triangles,
                unknowns=rp_best.unknowns if rp_best else None,
                nonzeros=rp_best.nonzeros if rp_best else None,
                sampling_points=rp_best.sampling_points if rp_best else None,
                cpu_count=cpu_count,
                peak_memory_mb=round(rp_best.peak_memory_mb, 1)
                if (rp_best and rp_best.peak_memory_mb is not None)
                else None,
                host_name=rp_best.host_name if rp_best else "",
                time_source="+".join(src_parts),
            )
        )

    # Assign spdif_rank (1, 2, ...) within each (directory, spdif_at) family for valid (>=0) setups
    families: dict[tuple[str, datetime], list[SpdSimulationRow]] = defaultdict(list)
    for r in rows:
        if r.spdif_at is not None and r.setup_sec is not None and r.setup_sec >= 0:
            families[(r.directory, r.spdif_at)].append(r)

    for grp in families.values():
        grp.sort(
            key=lambda x: (
                0
                if (
                    x.run_count > 0
                    or x.model_source == "Injector"
                    or x.cfg_first_at is not None
                    or x.sim_start_at is not None
                )
                else 1,
                x.setup_sec if x.setup_sec is not None else float("inf"),
                x.spd_name.lower(),
            )
        )
        for rank_idx, item in enumerate(grp, start=1):
            item.spdif_rank = rank_idx

    return rows, run_rows


def build_spd_simulation_rows(
    entries: Iterable[FileEntry],
    aux_logs: AuxPowerSILogs | None = None,
) -> list[SpdSimulationRow]:
    """Build consolidated per-.spd simulation rows (backward-compatible wrapper)."""
    spd_rows, _ = build_spd_analysis(entries, aux_logs)
    return spd_rows


def _summarize_bnp_run(
    pid: str,
    cur: list[tuple[datetime | None, str, str, datetime | None, int]],
    ckts: list[tuple[datetime | None, str, str, datetime | None]],
    snps: list[tuple[datetime | None, str, int]],
) -> dict:
    times = [b[3] or b[0] for b in cur if (b[3] or b[0])]
    name_times = [b[0] for b in cur if b[0]]
    end_t = max(times) if times else None
    first_bnp_t = min(name_times) if name_times else (min(times) if times else None)
    plain_sz = sum(b[4] for b in cur if b[2] == "plain")
    total_sz = sum(b[4] for b in cur)
    rel_ckts = [
        c[3]
        for c in ckts
        if c[1] == pid and c[3] and end_t and abs((c[3] - end_t).total_seconds()) <= 300
    ]
    if rel_ckts and end_t:
        end_t = max([end_t] + rel_ckts)
    rel_ports = [s[2] for s in snps if s[1] == pid]
    ports = (
        max(rel_ports)
        if rel_ports
        else (max((s[2] for s in snps), default=None) if snps else None)
    )
    return {
        "pid": pid,
        "first_bnp_t": first_bnp_t,
        "end_t": end_t,
        "main_bnp_bytes": plain_sz if plain_sz > 0 else total_sz,
        "total_bnp_bytes": total_sz,
        "has_dc": any("dc" in b[2] for b in cur),
        "has_diff": any("diff" in b[2] for b in cur),
        "ports": ports,
    }
