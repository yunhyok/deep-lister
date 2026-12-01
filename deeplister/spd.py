"""Streaming metadata and simulation log extractors for Cadence PowerSI (.spd)."""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO

_CHUNK_SIZE = 1024 * 1024
MAX_AUX_LOG_BYTES = 16 * 1024 * 1024  # 16 MB safety cap for text log parsing
MAX_AMM_CSV_BYTES = 2 * 1024 * 1024  # 2 MB cap so large S-parameter plot CSVs are skipped

_TITLE_WORKFLOW_RE = re.compile(r"^Title\s+WorkflowKey\s*=\s*(\S+)", re.IGNORECASE)
_PARTIAL_START_RE = re.compile(r"^\.PartialCkt(?:\s|$)", re.IGNORECASE)
_PARTIAL_RE = re.compile(r"^\.PartialCkt\s+(.+?)\s+ExtNode\s*=\s*(.*)$", re.IGNORECASE)
_END_PARTIAL_RE = re.compile(r"^\.EndPartialCkt(?:\s|$)", re.IGNORECASE)
_CONNECT_RE = re.compile(r"^\.Connect\s+(\S+)\s+(\S+)(.*)$", re.IGNORECASE)
_CHECKED_ZERO_RE = re.compile(r"\bChecked\s*=\s*0\b", re.IGNORECASE)
_NETLIST_START_RE = re.compile(r"^\.NetList(?:\s|$)", re.IGNORECASE)
_END_NETLIST_RE = re.compile(r"^\.EndNetList(?:\s|$)", re.IGNORECASE)
_NETLIST_DEFAULT_RE = re.compile(r"^(?:RiseTime|%Coupling)\s*=", re.IGNORECASE)
_NET_ARROW_RE = re.compile(r"^(\S+)\s*->\s*(\S+)")
_UNSELECTED_RE = re.compile(r"::Unselected(?=\s|::|\|\||$)", re.IGNORECASE)
_BRANCH_UNSEL_RE = re.compile(r"::BranchUnselected\b", re.IGNORECASE)
_VOLTAGE_KV_RE = re.compile(r"\bVoltage\s*=", re.IGNORECASE)

_PORT_START_RE = re.compile(r"^\.Port(?:\s|$)", re.IGNORECASE)
_END_PORT_RE = re.compile(r"^\.EndPort(?:\s|$)", re.IGNORECASE)
_SHAPE_RE = re.compile(r"^\.Shape\s+(?:Signal|Plane)\$([^\s]+?)(?:pkgshape)?(?:\s|$)", re.IGNORECASE)

# Inside .PartialCkt classification
_SUBCKT_OR_XCALL_RE = re.compile(r"^(?:\.subckt\b|xcall\b|x\S*\s+\S+)", re.IGNORECASE)
_EXTERNAL_MODEL_RE = re.compile(r"^(?:\.inc(?:lude)?\b|\.model\b|sparam\b|s_param\b)", re.IGNORECASE)
_SPICE_ELEM_RE = re.compile(r"^[RLCKGEFHIVDQMJWSTOUZB]\S*\s+\S+\s+\S+", re.IGNORECASE)

# Auxiliary PowerSI / PowerDC log patterns
_BRACKET_TS_RE = re.compile(r"\[(\d{4})/(\d{2})/(\d{2})-(\d{2}):(\d{2}):(\d{2})\]")
_SPDIF_FROM_RE = re.compile(r"^From\s+file\s*:\s*(.+)$", re.IGNORECASE)
_SPDIF_TO_RE = re.compile(r"^To\s+file\s*:\s*(.+)$", re.IGNORECASE)
_SPDIF_DATE_RE = re.compile(
    r"^(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+"
    r"([A-Za-z]+)\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})\s+(\d{4})\s*$",
    re.IGNORECASE,
)
_ERR_SPD_RE = re.compile(r'found\s+in\s+SPD\s+file\s+"([^"]+)"', re.IGNORECASE)

_RP_LAYOUT_RE = re.compile(r"\[Layout File Name\]\s*(.+)$", re.IGNORECASE)
_RP_HOST_RE = re.compile(r"\[Computer Host Name\]\s*(\S+)", re.IGNORECASE)
_RP_CPU_RE = re.compile(r"\[Number of CPU\]\s*(\d+)", re.IGNORECASE)
_RP_PORTS_RE = re.compile(r"\[Number of Ports\]\s*(\d+)", re.IGNORECASE)
_RP_UNKNOWNS_RE = re.compile(
    r"\[Number of (?:Total )?Unknowns in the Sparse Matrix Equation\]\s*\.+\s*(\d+)",
    re.IGNORECASE,
)
_RP_NONZEROS_RE = re.compile(
    r"\[Number of Nonzeros in the Sparse Matrix Equation\]\s*\.+\s*(\d+)", re.IGNORECASE
)
_RP_SAMPLES_RE = re.compile(r"Total Sampling Points\s*=\s*(\d+)", re.IGNORECASE)
_RP_PSI_MEM_RE = re.compile(r"\[PSI Peak memory usage\]\s*\.+\s*([\d.]+)", re.IGNORECASE)
_RP_PDC_MEM_RE = re.compile(r"\[Peak Memory\]\s*([\d.]+)\s*M", re.IGNORECASE)
_RP_T0_RE = re.compile(r"\[T0\]\s*Time used for preprocessing\s*\.+\s*(.+)$", re.IGNORECASE)
_RP_T5_RE = re.compile(
    r"\[T5\]\s*Time used for solving package and circuits\s*\.+\s*(.+)$", re.IGNORECASE
)
_RP_T6_RE = re.compile(
    r"\[T6\]\s*Total engine time used for this project\s*\.+\s*(.+)$", re.IGNORECASE
)
_RP_T7_RE = re.compile(
    r"\[T7\]\s*Total simulation time used for this project\s*\.+\s*(.+)$", re.IGNORECASE
)
_RP_PDC_TOTAL_RE = re.compile(r"\[Total Simulation Time\]\s*([\d.]+)\s*s", re.IGNORECASE)
_RP_PDC_STEP_RE = re.compile(
    r"\[(Initialization Time|Geometry Processing Time|Mesh Generation Time|Resistance Measurement Time)\]\s*([\d.]+)\s*s",
    re.IGNORECASE,
)

_OW_SOLVING_RE = re.compile(r"--Solving Layout and Circuits", re.IGNORECASE)
_OW_DONE_RE = re.compile(
    r"--(?:PowerSI simulation completed|PowerDC simulation completed|AFS Finished|Linear Frequency Sweep Finished)",
    re.IGNORECASE,
)
_MESH_TRI_RE = re.compile(r"^\[Triangle Count\]\s*(\d+)", re.IGNORECASE)
_MESH_NODE_RE = re.compile(r"^\[FEM Node Count\]\s*(\d+)", re.IGNORECASE)
_AMM_TS_RE = re.compile(
    r"^(\d{1,2})/(\d{1,2})/(\d{4})\s*,\s*(\d{1,2}):(\d{1,2}):(\d{1,2})\s*$"
)

_HMS_TOKEN_RE = re.compile(r"([\d.]+)\s*(hr|min|sec)\b", re.IGNORECASE)

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4,
    "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
}


@dataclass(frozen=True, slots=True)
class SpdInfo:
    """Extracted summary counts and SPICE model metadata from a Cadence PowerSI .spd file."""

    active_nets: int
    component_types: int
    refdes_count: int
    port_count: int = 0
    metal_layers: int = 0
    modeled_types: int = 0
    modeled_refdes: int = 0
    model_source: str = "None"  # "Injector", "GUI", "Mixed", "Ideal", "None"
    workflow_key: str = ""
    power_branch_disabled: bool = False
    active_power_nets: int = 0
    active_signal_nets: int = 0


@dataclass(slots=True)
class SpdifLogInfo:
    """Metadata parsed from a BRDExtractor *.spdif.log file."""

    directory: str
    log_name: str
    from_file: str = ""
    to_spd_name: str = ""
    translated_at: datetime | None = None
    file_time: datetime | None = None


@dataclass(slots=True)
class ErrLogInfo:
    """Metadata parsed from a *_PowerSI.err or *_PowerDC.err pre-simulation check log."""

    directory: str
    log_name: str
    spd_name: str = ""
    checked_at: datetime | None = None
    kind: str = "PowerSI"  # "PowerSI" or "PowerDC"


@dataclass(slots=True)
class ResourceProfileInfo:
    """Simulation timing and solver resource metrics parsed from *ResourceProfile.log."""

    directory: str
    log_name: str
    spd_name: str = ""
    host_name: str = ""
    cpu_count: int | None = None
    ports: int | None = None
    unknowns: int | None = None
    nonzeros: int | None = None
    sampling_points: int | None = None
    peak_memory_mb: float | None = None
    preproc_sec: float | None = None
    solve_sec: float | None = None
    total_sim_sec: float | None = None
    sim_start_at: datetime | None = None
    sim_end_at: datetime | None = None


@dataclass(slots=True)
class AmmCsvInfo:
    """Metadata parsed from a PowerSI Associate Model Manager (<spd>.csv) map file."""

    directory: str
    csv_name: str
    size_bytes: int
    saved_at: datetime | None = None
    file_time: datetime | None = None
    mapped_types: int = 0
    mapped_refdes: int = 0


@dataclass(slots=True)
class OWindowRunInfo:
    """Per-launch execution markers parsed from OWindowContents.log."""

    directory: str
    spd_name: str
    start_at: datetime | None = None
    solver_start_at: datetime | None = None
    end_at: datetime | None = None


@dataclass(slots=True)
class SimStatusInfo:
    """Start/end timestamps parsed from *_SimulationStatus.log inside *_Result_Files_*."""

    directory: str
    log_name: str
    spd_stem: str
    start_at: datetime | None = None
    end_at: datetime | None = None


@dataclass(slots=True)
class AuxPowerSILogs:
    """Thread-merged collection of parsed auxiliary PowerSI logs across a scan."""

    spdif_logs: list[SpdifLogInfo] = field(default_factory=list)
    err_logs: list[ErrLogInfo] = field(default_factory=list)
    resource_profiles: list[ResourceProfileInfo] = field(default_factory=list)
    amm_csvs: list[AmmCsvInfo] = field(default_factory=list)
    owindow_runs: list[OWindowRunInfo] = field(default_factory=list)
    sim_statuses: list[SimStatusInfo] = field(default_factory=list)
    mesh_triangles_by_dir: dict[str, int] = field(default_factory=dict)  # dir -> total triangles
    cfg_cpus: dict[tuple[str, str], int] = field(default_factory=dict)  # (dir, cfg_lower) -> cpus
    cpu_info_timestamps: dict[str, list[datetime]] = field(default_factory=dict)  # dir -> [dt]


def is_spd_file(filename: str) -> bool:
    """Return True if filename has a Cadence PowerSI .spd extension."""
    return filename.lower().endswith(".spd")


def is_powersi_aux_file(filename: str, size: int | None = None) -> bool:
    """Return True if filename is a lightweight PowerSI auxiliary log/config/AMM-CSV worth parsing."""
    low = filename.lower()
    if low.endswith(".csv"):
        if size is not None and (size <= 0 or size > MAX_AMM_CSV_BYTES):
            return False
        if low in ("resis.csv", "stackup.csv") or low.startswith(("s parameter plot", "stackup_")):
            return False
        return True
    return (
        low.endswith(".spdif.log")
        or low.endswith("_powersi.err")
        or low.endswith("_powerdc.err")
        or low.endswith("resourceprofile.log")
        or low == "owindowcontents.log"
        or low.endswith("_simulationstatus.log")
        or low == "layermeshessummary.txt"
        or low == "cpu_info.log"
        or low.endswith(".cfg")
    )


def parse_duration_hms(text: str) -> float | None:
    """Parse PowerSI duration string like '1hr:18min:51.73sec' or '26.47sec' into seconds."""
    total = 0.0
    matched = False
    for val_s, unit in _HMS_TOKEN_RE.findall(text):
        try:
            val = float(val_s)
        except ValueError:
            continue
        matched = True
        u = unit.lower()
        if u == "hr":
            total += val * 3600.0
        elif u == "min":
            total += val * 60.0
        else:
            total += val
    return round(total, 3) if matched else None


def _parse_bracket_ts(line: str) -> datetime | None:
    m = _BRACKET_TS_RE.search(line)
    if not m:
        return None
    try:
        y, mo, d, h, mi, s = (int(x) for x in m.groups())
        return datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None


def _basename_any_sep(path_text: str) -> str:
    clean = path_text.strip().strip('"').strip("'")
    clean = clean.replace("/", "\\")
    return clean.rsplit("\\", 1)[-1] if clean else ""


def parse_powersi_aux_bytes(
    directory: str,
    filename: str,
    data: bytes,
    file_time: datetime | None = None,
    out: AuxPowerSILogs | None = None,
) -> AuxPowerSILogs:
    """Parse a small PowerSI auxiliary file's bytes into structured timing/resource records."""
    if out is None:
        out = AuxPowerSILogs()
    if not data:
        return out

    low = filename.lower()

    if low.endswith(".csv"):
        if len(data) > MAX_AMM_CSV_BYTES or b"AMM MAP FILE" not in data[:384].upper():
            return out
        text = data.decode("utf-8", errors="replace")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) < 2 or lines[1].upper() != "AMM MAP FILE":
            return out
        saved_dt: datetime | None = None
        if m_ts := _AMM_TS_RE.match(lines[-1]):
            mo, dy, yr, hh, mm, ss = (int(x) for x in m_ts.groups())
            try:
                saved_dt = datetime(yr, mo, dy, hh, mm, ss)
            except ValueError:
                pass
            data_lines = lines[3:-1]
        else:
            data_lines = lines[3:]

        mapped_types = 0
        mapped_refdes = 0
        for row_s in data_lines:
            parts = row_s.split(",")
            if len(parts) >= 3 and parts[2].strip():
                mapped_types += 1
                mapped_refdes += len(parts[1].split())
        out.amm_csvs.append(
            AmmCsvInfo(
                directory=directory,
                csv_name=filename,
                size_bytes=len(data),
                saved_at=saved_dt,
                file_time=file_time,
                mapped_types=mapped_types,
                mapped_refdes=mapped_refdes,
            )
        )
        return out

    text = data.decode("utf-8", errors="replace")

    if low.endswith(".spdif.log"):
        from_f = ""
        to_spd = ""
        trans_dt: datetime | None = None
        for raw_line in text.splitlines()[:30]:
            line = raw_line.strip()
            if not line:
                continue
            if m := _SPDIF_FROM_RE.match(line):
                from_f = _basename_any_sep(m.group(1))
            elif m := _SPDIF_TO_RE.match(line):
                to_spd = _basename_any_sep(m.group(1))
            elif m := _SPDIF_DATE_RE.match(line):
                mon_name, day_s, hh_s, mm_s, ss_s, yyyy_s = m.groups()
                mon = _MONTHS.get(mon_name.lower())
                if mon:
                    try:
                        trans_dt = datetime(
                            int(yyyy_s), mon, int(day_s), int(hh_s), int(mm_s), int(ss_s)
                        )
                    except ValueError:
                        pass
        if not to_spd:
            to_spd = filename[:-10] + ".spd"
        out.spdif_logs.append(
            SpdifLogInfo(
                directory=directory,
                log_name=filename,
                from_file=from_f,
                to_spd_name=to_spd,
                translated_at=trans_dt,
                file_time=file_time,
            )
        )
        return out

    if low.endswith(("_powersi.err", "_powerdc.err")):
        kind = "PowerDC" if low.endswith("_powerdc.err") else "PowerSI"
        first_ts: datetime | None = None
        last_ts: datetime | None = None
        spd_name = ""
        for raw_line in text.splitlines():
            ts = _parse_bracket_ts(raw_line)
            if ts is not None:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts
            if m := _ERR_SPD_RE.search(raw_line):
                spd_name = _basename_any_sep(m.group(1))
        if not spd_name:
            stem = filename[:-12] if kind == "PowerSI" else filename[:-12]
            spd_name = stem + ".spd"
        out.err_logs.append(
            ErrLogInfo(
                directory=directory,
                log_name=filename,
                spd_name=spd_name,
                checked_at=first_ts or last_ts,
                kind=kind,
            )
        )
        return out

    if low.endswith("resourceprofile.log"):
        current: ResourceProfileInfo | None = None
        first_ts: datetime | None = None
        last_ts: datetime | None = None
        pdc_pre_acc = 0.0
        has_pdc_pre = False

        def _flush_current() -> None:
            nonlocal current, first_ts, last_ts, pdc_pre_acc, has_pdc_pre
            if current is None:
                return
            if current.preproc_sec is None and has_pdc_pre:
                current.preproc_sec = round(pdc_pre_acc, 3)
            if current.total_sim_sec is not None:
                if last_ts is not None and current.sim_end_at is None:
                    current.sim_end_at = last_ts
                if current.sim_end_at is not None and current.sim_start_at is None:
                    current.sim_start_at = current.sim_end_at - timedelta(
                        seconds=current.total_sim_sec
                    )
                elif first_ts is not None and current.sim_start_at is None:
                    current.sim_start_at = first_ts
                    current.sim_end_at = first_ts + timedelta(seconds=current.total_sim_sec)
            else:
                current.sim_start_at = first_ts
                current.sim_end_at = last_ts
            out.resource_profiles.append(current)
            current = None
            first_ts = None
            last_ts = None
            pdc_pre_acc = 0.0
            has_pdc_pre = False

        for raw_line in text.splitlines():
            ts = _parse_bracket_ts(raw_line)
            if m_lay := _RP_LAYOUT_RE.search(raw_line):
                _flush_current()
                current = ResourceProfileInfo(
                    directory=directory,
                    log_name=filename,
                    spd_name=_basename_any_sep(m_lay.group(1)),
                )
                first_ts = ts
                last_ts = ts
                continue

            if current is None:
                continue
            if ts is not None:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts

            if m := _RP_HOST_RE.search(raw_line):
                current.host_name = m.group(1).strip()
            elif m := _RP_CPU_RE.search(raw_line):
                current.cpu_count = int(m.group(1))
            elif m := _RP_PORTS_RE.search(raw_line):
                if current.ports is None:
                    current.ports = int(m.group(1))
            elif m := _RP_UNKNOWNS_RE.search(raw_line):
                val = int(m.group(1))
                if current.unknowns is None or val > current.unknowns:
                    current.unknowns = val
            elif m := _RP_NONZEROS_RE.search(raw_line):
                val = int(m.group(1))
                if current.nonzeros is None or val > current.nonzeros:
                    current.nonzeros = val
            elif m := _RP_SAMPLES_RE.search(raw_line):
                current.sampling_points = int(m.group(1))
            elif m := _RP_PSI_MEM_RE.search(raw_line):
                mem = float(m.group(1))
                if current.peak_memory_mb is None or mem > current.peak_memory_mb:
                    current.peak_memory_mb = mem
            elif m := _RP_PDC_MEM_RE.search(raw_line):
                mem = float(m.group(1))
                if current.peak_memory_mb is None or mem > current.peak_memory_mb:
                    current.peak_memory_mb = mem
            elif m := _RP_T0_RE.search(raw_line):
                current.preproc_sec = parse_duration_hms(m.group(1))
            elif m := _RP_T5_RE.search(raw_line):
                current.solve_sec = parse_duration_hms(m.group(1))
            elif m := _RP_T7_RE.search(raw_line):
                current.total_sim_sec = parse_duration_hms(m.group(1))
                if ts is not None:
                    current.sim_end_at = ts
            elif m := _RP_T6_RE.search(raw_line):
                if current.total_sim_sec is None:
                    current.total_sim_sec = parse_duration_hms(m.group(1))
            elif m := _RP_PDC_TOTAL_RE.search(raw_line):
                current.total_sim_sec = round(float(m.group(1)), 3)
                if ts is not None:
                    current.sim_end_at = ts
            elif m := _RP_PDC_STEP_RE.search(raw_line):
                step_name = m.group(1).lower()
                sec_v = float(m.group(2))
                if "resistance" in step_name:
                    current.solve_sec = round(sec_v, 3)
                else:
                    pdc_pre_acc += sec_v
                    has_pdc_pre = True

        _flush_current()
        return out

    if low == "owindowcontents.log":
        cur_ow: OWindowRunInfo | None = None
        for raw_line in text.splitlines():
            ts = _parse_bracket_ts(raw_line)
            if m_lay := _RP_LAYOUT_RE.search(raw_line):
                if cur_ow is not None:
                    out.owindow_runs.append(cur_ow)
                cur_ow = OWindowRunInfo(
                    directory=directory,
                    spd_name=_basename_any_sep(m_lay.group(1)),
                    start_at=ts,
                )
                continue
            if cur_ow is None or ts is None:
                continue
            if _OW_SOLVING_RE.search(raw_line):
                if cur_ow.solver_start_at is None:
                    cur_ow.solver_start_at = ts
            elif _OW_DONE_RE.search(raw_line):
                # Only treat completion >5s after start (or after solver_start) as this run's end
                if cur_ow.solver_start_at is not None or (
                    cur_ow.start_at is not None and (ts - cur_ow.start_at).total_seconds() >= 0
                ):
                    cur_ow.end_at = ts
        if cur_ow is not None:
            out.owindow_runs.append(cur_ow)
        return out

    if low.endswith("_simulationstatus.log"):
        first_ts: datetime | None = None
        last_ts: datetime | None = None
        for raw_line in text.splitlines():
            ts = _parse_bracket_ts(raw_line)
            if ts is not None:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts
        if first_ts is not None:
            stem = filename[: -len("_SimulationStatus.log")]
            out.sim_statuses.append(
                SimStatusInfo(
                    directory=directory,
                    log_name=filename,
                    spd_stem=stem,
                    start_at=first_ts,
                    end_at=last_ts,
                )
            )
        return out

    if low == "layermeshessummary.txt":
        tri_total = 0
        has_tri = False
        for raw_line in text.splitlines():
            if m_tri := _MESH_TRI_RE.match(raw_line.strip()):
                tri_total += int(m_tri.group(1))
                has_tri = True
        if has_tri:
            prev = out.mesh_triangles_by_dir.get(directory, 0)
            if tri_total > prev:
                out.mesh_triangles_by_dir[directory] = tri_total
        return out

    if low == "cpu_info.log":
        dts: list[datetime] = []
        for raw_line in text.splitlines():
            ts = _parse_bracket_ts(raw_line)
            if ts is not None:
                dts.append(ts)
        if dts:
            out.cpu_info_timestamps.setdefault(directory, []).extend(dts)
        return out

    if low.endswith(".cfg") and len(data) <= 65536:
        stripped = text.lstrip()
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
                res = obj.get("resources")
                if isinstance(res, list) and res and isinstance(res[0], dict):
                    cpus = res[0].get("cpus")
                    if cpus is not None:
                        out.cfg_cpus[(directory, low)] = int(cpus)
            except Exception:
                pass
        return out

    return out


def _parse_component_name(line: str) -> str:
    match = _PARTIAL_RE.match(line)
    if match:
        return match.group(1).strip()
    parts = line.split(None, 2)
    return parts[1].strip() if len(parts) >= 2 else ""


def _net_token_name(token: str) -> str:
    return token.split("::", 1)[0].split("||", 1)[0]


class SpdCounter:
    """Chunk-fed streaming parser extracting NETs, ports, layers, and SPICE model details."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._first_line = True
        self._workflow_key = ""
        self._in_partial = False
        self._current_partial_comp = ""
        self._partial_stmt_count = 0
        self._partial_has_subckt = False
        self._partial_has_ext = False

        self._in_netlist = False
        self._net_group = ""
        self._power_branch_disabled = False
        self._in_port = False

        self._active_nets: set[str] = set()
        self._active_power_nets: set[str] = set()
        self._active_signal_nets: set[str] = set()
        self._metal_layers: set[str] = set()
        self._port_count = 0

        self._component_types: set[str] = set()
        self._gui_subckt_types: set[str] = set()
        self._injector_inline_types: set[str] = set()
        self._ideal_types: set[str] = set()

        self._refdes_count = 0
        self._active_refdes_by_comp: dict[str, int] = {}

    def feed(self, chunk: bytes | bytearray | memoryview) -> None:
        if not chunk:
            return
        data = bytes(chunk)
        start = 0
        if self._buf:
            nl = data.find(b"\n")
            if nl < 0:
                self._buf.extend(data)
                return
            self._buf.extend(data[:nl])
            self._process_line(bytes(self._buf))
            self._buf.clear()
            start = nl + 1

        last_nl = data.rfind(b"\n", start)
        if last_nl < 0:
            if start < len(data):
                self._buf.extend(data[start:])
            return

        for raw_line in data[start:last_nl].split(b"\n"):
            self._process_line(raw_line)
        if last_nl + 1 < len(data):
            self._buf.extend(data[last_nl + 1 :])

    def finish(self) -> SpdInfo:
        if self._buf:
            self._process_line(bytes(self._buf))
            self._buf.clear()

        modeled_set = self._gui_subckt_types | self._injector_inline_types
        modeled_refdes = sum(
            cnt for comp, cnt in self._active_refdes_by_comp.items() if comp in modeled_set
        )

        has_gui = bool(self._gui_subckt_types)
        has_inj = bool(self._injector_inline_types)
        if has_inj and has_gui:
            model_source = "Mixed"
        elif has_inj:
            model_source = "Injector"
        elif has_gui:
            model_source = "GUI"
        elif self._ideal_types:
            model_source = "Ideal"
        else:
            model_source = "None"

        return SpdInfo(
            active_nets=len(self._active_nets),
            component_types=len(self._component_types),
            refdes_count=self._refdes_count,
            port_count=self._port_count,
            metal_layers=len(self._metal_layers),
            modeled_types=len(modeled_set),
            modeled_refdes=modeled_refdes,
            model_source=model_source,
            workflow_key=self._workflow_key,
            power_branch_disabled=self._power_branch_disabled,
            active_power_nets=len(self._active_power_nets),
            active_signal_nets=len(self._active_signal_nets),
        )

    def _finalize_partial(self) -> None:
        comp = self._current_partial_comp
        if comp:
            if self._partial_has_subckt:
                self._gui_subckt_types.add(comp)
            elif self._partial_has_ext or self._partial_stmt_count >= 2:
                self._injector_inline_types.add(comp)
            elif self._partial_stmt_count == 1:
                self._ideal_types.add(comp)
        self._in_partial = False
        self._current_partial_comp = ""
        self._partial_stmt_count = 0
        self._partial_has_subckt = False
        self._partial_has_ext = False

    def _process_line(self, raw: bytes) -> None:
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        if self._first_line:
            self._first_line = False
            if raw.startswith(b"\xef\xbb\xbf"):
                raw = raw[3:]
            if raw.startswith((b"Title ", b"title ", b"TITLE ")):
                hdr = raw.decode("utf-8", errors="replace")
                if m_wf := _TITLE_WORKFLOW_RE.match(hdr):
                    self._workflow_key = m_wf.group(1)
                return

        if self._in_partial:
            stripped_b = raw.lstrip()
            if not stripped_b or stripped_b.startswith((b"*", b"+")):
                return
            if raw.startswith(b"."):
                line = raw.decode("utf-8", errors="replace")
                if _END_PARTIAL_RE.match(line):
                    self._finalize_partial()
                    return
            line_s = stripped_b.decode("utf-8", errors="replace").strip()
            # Ignore stray .NetList/.EndNetList or .EndPartialCktExtra directives inside tests/partial
            if line_s.startswith("."):
                if _SUBCKT_OR_XCALL_RE.match(line_s):
                    self._partial_has_subckt = True
                elif _EXTERNAL_MODEL_RE.match(line_s):
                    self._partial_has_ext = True
                return
            if _SUBCKT_OR_XCALL_RE.match(line_s):
                self._partial_has_subckt = True
            elif _EXTERNAL_MODEL_RE.match(line_s):
                self._partial_has_ext = True
            elif "->" not in line_s and _SPICE_ELEM_RE.match(line_s):
                self._partial_stmt_count += 1
            return

        if self._in_netlist:
            line = raw.decode("utf-8", errors="replace")
            stripped = line.strip()
            if not stripped or stripped.startswith("*"):
                return
            if stripped.startswith("."):
                if _END_NETLIST_RE.match(stripped):
                    self._in_netlist = False
                    self._net_group = ""
                return
            first_token = stripped.split(None, 1)[0]
            if (
                first_token.startswith(("::", "||"))
                or first_token == "+"
                or _NETLIST_DEFAULT_RE.match(stripped)
            ):
                return
            net_name = _net_token_name(first_token)
            if not net_name:
                return
            net_low = net_name.lower()
            if net_low == "powernets" and _BRANCH_UNSEL_RE.search(first_token):
                self._power_branch_disabled = True
            arrow = _NET_ARROW_RE.match(stripped)
            if arrow:
                self._net_group = _net_token_name(arrow.group(2)).lower()
            disabled = bool(
                _UNSELECTED_RE.search(first_token)
                or (arrow and _UNSELECTED_RE.search(arrow.group(2)))
            )
            if not disabled:
                self._active_nets.add(net_name)
                if net_low not in ("powernets", "groundnets"):
                    is_pg = (
                        self._net_group in ("powernets", "groundnets")
                        or bool(_VOLTAGE_KV_RE.search(stripped))
                    )
                    if is_pg:
                        if not (self._net_group == "powernets" and self._power_branch_disabled):
                            self._active_power_nets.add(net_name)
                    else:
                        self._active_signal_nets.add(net_name)
            return

        if self._in_port:
            stripped_b = raw.lstrip()
            if not stripped_b or stripped_b.startswith((b"*", b"+")):
                return
            if stripped_b.startswith(b"."):
                line = stripped_b.decode("utf-8", errors="replace")
                if _END_PORT_RE.match(line):
                    self._in_port = False
                return
            line = stripped_b.decode("utf-8", errors="replace")
            low = line.lower()
            if low.startswith(("positiveterminal", "negativeterminal")):
                return
            if (
                not _UNSELECTED_RE.search(line)
                and "disabled" not in low
                and not _CHECKED_ZERO_RE.search(line)
            ):
                self._port_count += 1
            return

        # Outside .PartialCkt, .NetList, and .Port, only dot directives at column 0 matter.
        if not raw.startswith(b"."):
            return
        line = raw.decode("utf-8", errors="replace")
        if _PARTIAL_START_RE.match(line):
            self._in_partial = True
            comp = _parse_component_name(line)
            self._current_partial_comp = comp
            self._partial_stmt_count = 0
            self._partial_has_subckt = False
            self._partial_has_ext = False
            if comp:
                self._component_types.add(comp)
            return
        connect_match = _CONNECT_RE.match(line)
        if connect_match:
            comp = connect_match.group(2)
            tail = connect_match.group(3) or ""
            self._refdes_count += 1
            self._component_types.add(comp)
            if not _CHECKED_ZERO_RE.search(tail):
                self._active_refdes_by_comp[comp] = self._active_refdes_by_comp.get(comp, 0) + 1
            return
        if _NETLIST_START_RE.match(line):
            self._in_netlist = True
            self._net_group = ""
            return
        if _PORT_START_RE.match(line):
            self._in_port = True
            return
        shape_match = _SHAPE_RE.match(line)
        if shape_match:
            self._metal_layers.add(shape_match.group(1).upper())


def parse_spd_stream(
    stream: BinaryIO,
    cancel_event: threading.Event | None = None,
) -> SpdInfo | None:
    """Parse a binary stream for SPD counts; returns None if cancelled mid-read."""
    counter = SpdCounter()
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return None
        chunk = stream.read(_CHUNK_SIZE)
        if not chunk:
            break
        counter.feed(chunk)
    return counter.finish()


def parse_spd_file(
    path: Path,
    cancel_event: threading.Event | None = None,
) -> SpdInfo | None:
    """Parse a filesystem .spd file without loading it into memory."""
    with path.open("rb", buffering=_CHUNK_SIZE) as fp:
        return parse_spd_stream(fp, cancel_event=cancel_event)
