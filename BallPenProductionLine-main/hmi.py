"""
hmi.py
======
Tkinter HMI for the chair production line.

Features:
  - Start / Stop controls
  - Production speed at 1/10 of original (STEP_DELAY per stage)
  - Pipeline stage indicator — same workflow as anim.py, station boxes
    light up in the component's colour as work passes through them
  - Live counters: assembled chairs and total rejects
  - Rejection log: item, station, and reason for every reject
  - Powder-coat oven temperature control: PID-controlled gas burner
    with live gauges and a fault alarm that halts production

Run:
    python hmi.py
"""

from __future__ import annotations

import os
import queue
import random
import sys
import threading
import time
import tkinter as tk
from datetime import datetime, timezone
from tkinter import ttk

sys.path.insert(0, os.path.dirname(__file__))
from prod import ProductionLine

# ---------------------------------------------------------------------------
# Colour palette
# ---------------------------------------------------------------------------
BG     = "#0b1220"
PANEL  = "#111c2f"
CARD   = "#142238"
ACCENT = "#38bdf8"
GREEN  = "#34d399"
RED    = "#fb7185"
AMBER  = "#fbbf24"
FG     = "#e5eefb"
FG_DIM = "#94a3b8"
HEADER = "#0f172a"
BORDER = "#26364f"

COMP_COLORS = {
    "Frame": "#74cefe",
    "Hexagonal_Screw": "#01b86e",
    "Washer": "#005a26",
    "Flat_Head_Screw": "#e74c3c",
    "Rubber_feet": "#f4a261",
    "Wooden_Back_Rest": "#3b27ae",
    "Wooden_Seat": "#faf21a",
    "Chair":       "#1225f3",
}

# ---------------------------------------------------------------------------
# Pipeline canvas layout  (mirrors anim.py station positions)
# ---------------------------------------------------------------------------
_CW, _CH = 800, 300
_BHW, _BHH = 28, 12

_LANE_Y = {
    "Frame": 28,
    "Hexagonal_Screw": 67,
    "Washer": 106,
    "Flat_Head_Screw": 145,
    "Rubber_feet": 184,
    "Wooden_Back_Rest": 223,
    "Wooden_Seat": 262,
}
_CTR_Y = 145

_X_MAKE = 48
_X_QC = 155
_X_BIN = 260
_X_ASSM = 390
_X_FQC = 510
_X_PACK = 625
_X_SHIP = 745

# ---------------------------------------------------------------------------
# Timing  — each stage takes STEP_DELAY seconds, giving ~1/10 original speed
# ---------------------------------------------------------------------------
STEP_DELAY = 0.40

# ---------------------------------------------------------------------------
# Powder-coat cure oven parameters
# ---------------------------------------------------------------------------
TEMP_SETPOINT   = 190.0  # °C
TEMP_MIN_FAULT  = 185.0  # °C
AMBIENT_TEMP    = 20.0   # °C


PROCESS_GAIN    = 2.5    # °C per % heater output
PROCESS_TAU     = 300.0  # s
DEAD_TIME       = 20.0   # s
SAMPLE_TIME     = 0.5    # s

# PID parameters (SIMC tuning)
PID_KC = 3.0
PID_TI = 160.0
PID_TD = 8.0
PID_TF = 0.8
SETPOINT_WEIGHT = 0.6
ANTI_WINDUP_TIME = 36.0
OUTPUT_MIN, OUTPUT_MAX = 5.0, 100.0

# Simulated heater hardware failure
HEATER_FAIL_AT  = 600  # ticks = 300 s at 0.5 s sample time

# ---------------------------------------------------------------------------
# Internal event protocol  (worker threads → UI thread via queue)
# ---------------------------------------------------------------------------
EVT_ASSEMBLED = "assembled"
EVT_REJECTED  = "rejected"
EVT_STAGE     = "stage"
EVT_STATUS    = "status"
EVT_STOPPED   = "stopped"
EVT_TEMP           = "temp"
EVT_FAULT          = "fault"
EVT_RECOVERED      = "recovered"
EVT_HEATER_TRIPPED = "heater_tripped"

# ---------------------------------------------------------------------------
# InfluxDB / Grafana settings  (match docker-compose.yml)
# ---------------------------------------------------------------------------
INFLUX_URL    = "http://localhost:8086"
INFLUX_TOKEN  = "my-super-secret-token"
INFLUX_ORG    = "lecture"
INFLUX_BUCKET = "factory"
INFLUX_LINE   = "A"


# ---------------------------------------------------------------------------
# InfluxDB writer (background thread)
# ---------------------------------------------------------------------------

class InfluxDBWriter(threading.Thread):
    """Forwards HMI data points to InfluxDB in a background thread.

    Uses a bounded queue so a slow or unavailable InfluxDB never blocks
    the UI thread.  If the influxdb-client package is not installed, or
    the server is unreachable, the thread exits silently and the HMI
    continues to work without Grafana integration.
    """

    def __init__(self) -> None:
        super().__init__(daemon=True, name="InfluxDBWriter")
        self._q: queue.Queue = queue.Queue(maxsize=120)   # ~1 min buffer at 0.5 s/sample

    # called from UI thread — must never block
    def push(self, data: dict) -> None:
        try:
            self._q.put_nowait(data)
        except queue.Full:
            pass   # drop oldest-not-written point; dashboard will show a gap

    def stop(self) -> None:
        self._q.put(None)   # sentinel

    def run(self) -> None:
        try:
            from influxdb_client import InfluxDBClient, Point
            from influxdb_client.client.write_api import SYNCHRONOUS
            client    = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
            write_api = client.write_api(write_options=SYNCHRONOUS)
        except Exception:
            return   # package missing or server unreachable — exit silently

        try:
            while True:
                data = self._q.get()
                if data is None:
                    break
                try:
                    point = (
                        Point("machine")
                        .tag("line", INFLUX_LINE)
                        .field("temperature",   float(data["temperature"]))
                        .field("temp_setpoint", float(TEMP_SETPOINT))
                        .field("heater_output", float(data["heater_output"]))
                        .field("heater_on",     int(data["manual_on"]))
                        .field("pid_state",     data["pid_state"])
                        .field("fault",         int(data["fault"]))
                        .field("parts_total",   int(data["parts_total"]))
                        .field("rejects",       int(data["rejects"]))
                        .field("state",         data["state"])
                        .time(datetime.now(timezone.utc))
                    )
                    write_api.write(bucket=INFLUX_BUCKET, record=point)
                except Exception:
                    pass   # drop failed write; keep running
        finally:
            try:
                client.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Instrumented production line
# ---------------------------------------------------------------------------

class InstrumentedLine(ProductionLine):
    """ProductionLine that emits stage/counter events and respects a stop flag."""

    def __init__(self, event_queue: queue.Queue, stop_event: threading.Event):
        super().__init__()
        self._q    = event_queue
        self._stop = stop_event

    def _stage(self, key: str, component: str) -> None:
        if not self._stop.is_set():
            self._q.put({"type": EVT_STAGE, "stage": key, "component": component})
            time.sleep(STEP_DELAY)

    def _refill_bins(self) -> None:
        for name in self.COMPONENT_NAMES:
            while not self.bins[name]:
                if self._stop.is_set():
                    return
                self._stage(f"make_{name}", name)
                raw = self.makers[name].process()

                self._stage(f"qc_{name}", name)
                inspected = self.qcs[name].process(raw)

                if inspected is None:
                    self._q.put({
                        "type":    EVT_REJECTED,
                        "item":    f"{name.capitalize()} #{raw.serial}",
                        "station": f"QC – {name}",
                        "reason":  "Defective component",
                    })
                else:
                    self._stage(f"bin_{name}", name)
                    self.bins[name].append(inspected)

    def _assemble_one(self):
        if self._stop.is_set():
            return None

        self._stage("assembly", "chair")
        parts  = {n: self.bins[n].popleft() for n in self.COMPONENT_NAMES}
        chair    = self.assembly.process(parts)

        self._stage("final_qc", "chair")
        chair_ok = self.final_qc.process(chair)
        if chair_ok is None:
            self._q.put({
                "type":    EVT_REJECTED,
                "item":    f"Chair #{chair.serial}",
                "station": "Final QC",
                "reason":  "Assembly defect",
            })
            return None

        self._stage("packaging", "chair")
        result = self.packaging.process(chair_ok)
        self._q.put({"type": EVT_ASSEMBLED, "serial": result.serial})

        self._stage("shipped", "chair")
        return result

    def run_until_stopped(self) -> None:
        self._q.put({"type": EVT_STATUS, "msg": "● Running"})
        while not self._stop.is_set():
            self._refill_bins()
            if self._stop.is_set():
                break
            chair = self._assemble_one()
            if chair is not None:
                self.shipped.append(chair)
        self._q.put({
            "type": EVT_STATUS,
            "msg":  f"■ Stopped  —  {len(self.shipped)} chairs shipped",
        })
        self._q.put({"type": EVT_STOPPED})


# ---------------------------------------------------------------------------
# PID Controller
# ---------------------------------------------------------------------------

class PIDController:
    """Two-degree-of-freedom PID with filtered derivative and anti-windup."""

    def __init__(self, kp: float, ki: float, kd: float, setpoint: float,
                 out_min: float = 0.0, out_max: float = 100.0,
                 initial_integral: float = 0.0, setpoint_weight: float = 1.0,
                 derivative_filter_time: float = 0.0,
                 anti_windup_time: float = 0.0):
        self.kp, self.ki, self.kd = kp, ki, kd
        self.setpoint = setpoint
        self.out_min, self.out_max = out_min, out_max
        self._integral   = initial_integral
        self._prev_error = 0.0
        self._b = setpoint_weight
        self._tf = derivative_filter_time
        self._tt = anti_windup_time
        self._filtered_derivative = 0.0

    def compute(self, measured: float, dt: float) -> float:
        error = self.setpoint - measured
        derivative_raw = (self._prev_error - error) / dt if dt > 0 else 0.0
        alpha = dt / (self._tf + dt) if self._tf > 0.0 and dt > 0 else 1.0
        self._filtered_derivative += alpha * (derivative_raw - self._filtered_derivative)
        derivative = self._filtered_derivative

        proportional = self.kp * (self._b * self.setpoint - measured)
        integral = self.ki * self._integral
        output = proportional + integral - self.kd * derivative
        bounded = max(self.out_min, min(self.out_max, output))

        if self._tt > 0.0:
            self._integral += (
                error * dt / (self.kp / self.ki if self.ki > 0 else 1.0)
                + (bounded - output) * dt / self._tt
            )
        else:
            self._integral += error * dt
        self._prev_error = error
        return bounded


# ---------------------------------------------------------------------------
# Thermal Controller thread
# ---------------------------------------------------------------------------

class ThermalController(threading.Thread):
    """Simulates powder-coat oven temperature with a PID-controlled heater.

    Posts EVT_TEMP every SAMPLE_TIME seconds and a single EVT_FAULT when
    temperature drops below TEMP_MIN_FAULT. At HEATER_FAIL_AT, simulates a
    hardware trip that the PID cannot compensate.
    """

    def __init__(self, event_queue: queue.Queue, thermal_stop: threading.Event,
                 heater_enabled: threading.Event):
        super().__init__(daemon=True)
        self._q               = event_queue
        self._stop            = thermal_stop
        self._heater_enabled  = heater_enabled
        steady_output = (TEMP_SETPOINT - AMBIENT_TEMP) / PROCESS_GAIN
        proportional_at_setpoint = PID_KC * (
            SETPOINT_WEIGHT * TEMP_SETPOINT - TEMP_SETPOINT
        )
        ss_integral = (steady_output - proportional_at_setpoint) / (PID_KC / PID_TI)
        self._pid = PIDController(
            kp=PID_KC,
            ki=PID_KC / PID_TI,
            kd=PID_KC * PID_TD,
            setpoint=TEMP_SETPOINT,
            out_min=OUTPUT_MIN,
            out_max=OUTPUT_MAX,
            initial_integral=ss_integral,
            setpoint_weight=SETPOINT_WEIGHT,
            derivative_filter_time=PID_TF,
            anti_windup_time=ANTI_WINDUP_TIME,
        )
        self.temperature   = TEMP_SETPOINT
        self.heater_output = steady_output
        self._heater_history = [steady_output] * (int(DEAD_TIME / SAMPLE_TIME) + 1)
        self._fault      = False
        self._tick       = 0
        self._hw_tripped = False   # tracks whether the auto-trip has fired

    def run(self) -> None:
        while not self._stop.is_set():
            self._tick += 1
            dt = SAMPLE_TIME

            # At HEATER_FAIL_AT, simulate a hardware trip by clearing the
            # heater-enabled flag — the operator must press ON to recover.
            if self._tick == HEATER_FAIL_AT and not self._hw_tripped:
                self._hw_tripped = True
                self._heater_enabled.clear()
                self._q.put({"type": EVT_HEATER_TRIPPED})

            manual_on      = self._heater_enabled.is_set()
            self.heater_output = self._pid.compute(self.temperature, dt)
            effective_output = self.heater_output if manual_on else 0.0
            self._heater_history.append(effective_output)
            delayed_output = self._heater_history.pop(0)

            equilibrium = AMBIENT_TEMP + PROCESS_GAIN * delayed_output
            dT = (equilibrium - self.temperature) * dt / PROCESS_TAU
            dT += random.uniform(-0.05, 0.05) * dt
            if dT > 0:
                dT = min(dT, 15.0 / 60.0 * dt)
            self.temperature = max(AMBIENT_TEMP, self.temperature + dT)

            if not self._fault:
                if self.temperature < TEMP_MIN_FAULT:
                    self._fault        = True
                    self.heater_output = 0.0
                    self._q.put({"type": EVT_FAULT, "temp": self.temperature})
            else:
                # Fault active — keep simulating so the heater can recover.
                if self.temperature >= TEMP_MIN_FAULT:
                    self._fault = False
                    self._q.put({"type": EVT_RECOVERED, "temp": self.temperature})

            # Post a temperature update regardless of fault state
            self._q.put({
                "type":      EVT_TEMP,
                "temp":      self.temperature,
                "heater":    self.heater_output,
                "fault":     self._fault,
                "manual_on": manual_on,
            })

            # Responsive sleep: exits immediately if stop_event is set
            if self._stop.wait(timeout=dt):
                break


# ---------------------------------------------------------------------------
# HMI window
# ---------------------------------------------------------------------------

class HMI(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title("Chair Production Line — HMI")
        self.configure(bg=BG)

        self._q              : queue.Queue             = queue.Queue()
        self._stop_event                               = threading.Event()
        self._thermal_stop_event                       = threading.Event()
        self._heater_enabled                           = threading.Event()
        self._heater_enabled.set()   # heater on by default
        self._thread         : threading.Thread | None = None
        self._thermal_thread : threading.Thread | None = None
        self._thermal_fault  = False
        self._current_temp   = TEMP_SETPOINT
        self._machine_state  = "Standby"
        self._influx         = InfluxDBWriter()
        self._influx.start()
        self._n_assembled    = 0
        self._n_rejected     = 0
        self._active_stage   : str | None              = None
        self._stage_items    : dict[str, tuple]        = {}

        self._build_ui()
        self._poll()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        width = min(1480, max(1360, screen_width - 48))
        height = min(960, max(760, screen_height - 96))
        self.geometry(f"{width}x{height}")
        self.minsize(1360, 760)
        self.resizable(True, True)

        shell = tk.Frame(self, bg=BG, padx=20, pady=16)
        shell.pack(fill="both", expand=True)
        shell.grid_columnconfigure(0, weight=1)
        shell.grid_rowconfigure(2, weight=3)
        shell.grid_rowconfigure(3, weight=2)

        # Header keeps identity, current run status, and primary controls together.
        header = tk.Frame(shell, bg=BG)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        header.grid_columnconfigure(0, weight=1)

        title_block = tk.Frame(header, bg=BG)
        title_block.grid(row=0, column=0, sticky="w")
        tk.Label(
            title_block, text="CHAIRLINE  /  OPERATIONS",
            bg=BG, fg=ACCENT, font=("Segoe UI", 9, "bold"),
        ).pack(anchor="w")
        tk.Label(
            title_block, text="Production overview",
            bg=BG, fg=FG, font=("Segoe UI", 21, "bold"),
        ).pack(anchor="w", pady=(1, 0))

        self._status_var = tk.StringVar(value="■ Idle")
        self._status_label = tk.Label(
            header, textvariable=self._status_var,
            bg=CARD, fg=AMBER, padx=14, pady=8,
            font=("Segoe UI", 10, "bold"),
        )
        self._status_label.grid(row=0, column=1, padx=(12, 14))

        controls = tk.Frame(header, bg=BG)
        controls.grid(row=0, column=2, sticky="e")
        self._btn_start = tk.Button(
            controls, text="▶  START", command=self._start,
            bg=GREEN, fg="#06251b", activebackground="#6ee7b7",
            font=("Segoe UI", 10, "bold"), width=12,
            relief="flat", cursor="hand2", padx=8, pady=10,
        )
        self._btn_start.pack(side="left", padx=(0, 8))
        self._btn_stop = tk.Button(
            controls, text="■  STOP", command=self._stop_all,
            bg="#44202b", fg="#fecdd3", activebackground="#6b2938",
            font=("Segoe UI", 10, "bold"), width=12,
            relief="flat", cursor="hand2", padx=8, pady=10,
            state="disabled",
        )
        self._btn_stop.pack(side="left")

        # Keep production KPIs on one row for quick scanning.
        metrics = tk.Frame(shell, bg=BG)
        metrics.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        metrics.grid_columnconfigure(0, weight=1)
        metrics.grid_columnconfigure(1, weight=1)
        self._assembled_var = tk.StringVar(value="0")
        self._rejected_var = tk.StringVar(value="0")
        self._counter_tile(
            "ASSEMBLED CHAIRS", self._assembled_var, GREEN, metrics, col=0,
        )
        self._counter_tile(
            "TOTAL REJECTS", self._rejected_var, RED, metrics, col=1,
        )

        # Main work area pairs the flow visualization with rejection details.
        workspace = tk.Frame(shell, bg=BG)
        workspace.grid(row=2, column=0, sticky="nsew", pady=(0, 14))
        workspace.grid_columnconfigure(0, weight=7, minsize=900)
        workspace.grid_columnconfigure(1, weight=4, minsize=360)
        workspace.grid_rowconfigure(0, weight=1)

        pipe_card = tk.Frame(
            workspace, bg=PANEL, padx=16, pady=14,
            highlightthickness=1, highlightbackground=BORDER,
        )
        pipe_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        tk.Label(
            pipe_card, text="Production flow",
            bg=PANEL, fg=FG, font=("Segoe UI", 13, "bold"),
        ).pack(anchor="w")
        tk.Label(
            pipe_card, text="Seven component streams converge through assembly, QC, packaging, and shipping",
            bg=PANEL, fg=FG_DIM, font=("Segoe UI", 9),
        ).pack(anchor="w", pady=(2, 8))
        self._build_pipeline(pipe_card)

        log_card = tk.Frame(
            workspace, bg=PANEL, padx=16, pady=14,
            highlightthickness=1, highlightbackground=BORDER,
        )
        log_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        self._build_rejection_log(log_card)

        # The oven control panel occupies the former full-width rejection-log row.
        oven_card = tk.Frame(
            shell, bg=PANEL, padx=16, pady=14,
            highlightthickness=1, highlightbackground=BORDER,
        )
        oven_card.grid(row=3, column=0, sticky="nsew")
        self._build_thermal_panel(oven_card)

    def _build_rejection_log(self, parent: tk.Frame) -> None:
        tk.Label(
            parent, text="Rejection log",
            bg=PANEL, fg=FG, font=("Segoe UI", 12, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        style = ttk.Style(self)
        style.theme_use("default")
        style.configure(
            "HMI.Treeview", background=CARD, foreground=FG,
            fieldbackground=CARD, rowheight=27, borderwidth=0,
            font=("Segoe UI", 9),
        )
        style.configure(
            "HMI.Treeview.Heading", background=HEADER, foreground=FG_DIM,
            font=("Segoe UI", 9, "bold"), relief="flat", padding=(8, 7),
        )
        style.map(
            "HMI.Treeview",
            background=[("selected", "#164e63")],
            foreground=[("selected", FG)],
        )

        cols = ("Item", "Station", "Reason")
        wrap = tk.Frame(parent, bg=PANEL)
        wrap.pack(fill="both", expand=True)
        wrap.grid_columnconfigure(0, weight=1)
        wrap.grid_rowconfigure(0, weight=1)
        self._tree = ttk.Treeview(
            wrap, columns=cols, show="headings",
            style="HMI.Treeview", height=8,
        )
        for col, width, minimum in zip(cols, (75, 100, 135), (60, 70, 100)):
            self._tree.heading(col, text=col.upper())
            self._tree.column(
                col, width=width, minwidth=minimum,
                anchor="w", stretch=(col == "Reason"),
            )
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=sb.set)
        self._tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

    def _counter_tile(self, label: str, var: tk.StringVar,
                      color: str, parent: tk.Frame, col: int) -> None:
        tile = tk.Frame(
            parent, bg=PANEL, padx=18, pady=10,
            highlightthickness=1, highlightbackground=BORDER,
        )
        tile.grid(
            row=0, column=col, sticky="ew",
            padx=(0, 8) if col == 0 else (8, 0),
        )
        tk.Label(
            tile, text=label, bg=PANEL, fg=FG_DIM,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left")
        tk.Label(
            tile, textvariable=var, bg=PANEL, fg=color,
            font=("Segoe UI", 25, "bold"),
        ).pack(side="right")

    # ------------------------------------------------------------------
    # Thermal panel
    # ------------------------------------------------------------------

    def _build_thermal_panel(self, parent: tk.Frame) -> None:
        heading = tk.Frame(parent, bg=PANEL)
        heading.pack(fill="x")
        tk.Label(
            heading, text="Powder-coat cure oven",
            bg=PANEL, fg=FG, font=("Segoe UI", 13, "bold"),
        ).pack(side="left")
        tk.Label(
            heading, text="PID TEMPERATURE CONTROL",
            bg=PANEL, fg=FG_DIM, font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(12, 0), pady=(3, 0))

        readouts = tk.Frame(parent, bg=PANEL)
        readouts.pack(fill="x", pady=(12, 10))
        for column, weight in enumerate((2, 1, 1, 1)):
            readouts.grid_columnconfigure(column, weight=weight, uniform="oven")

        temperature_card = tk.Frame(readouts, bg=CARD, padx=16, pady=10)
        temperature_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        tk.Label(
            temperature_card, text="OVEN TEMPERATURE",
            bg=CARD, fg=FG_DIM, font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")
        self._temp_var = tk.StringVar(value="—")
        self._temp_label = tk.Label(
            temperature_card, textvariable=self._temp_var,
            bg=CARD, fg=FG, font=("Segoe UI", 28, "bold"),
        )
        self._temp_label.pack(anchor="w")
        tk.Label(
            temperature_card,
            text=f"Target {TEMP_SETPOINT:.0f} °C   ·   Alarm below {TEMP_MIN_FAULT:.0f} °C",
            bg=CARD, fg=FG_DIM, font=("Segoe UI", 9),
        ).pack(anchor="w")

        heater_card = tk.Frame(readouts, bg=CARD, padx=14, pady=12)
        heater_card.grid(row=0, column=1, sticky="nsew", padx=6)
        tk.Label(
            heater_card, text="HEATER OUTPUT",
            bg=CARD, fg=FG_DIM, font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")
        self._heater_var = tk.StringVar(value="—")
        self._heater_label = tk.Label(
            heater_card, textvariable=self._heater_var,
            bg=CARD, fg=FG, font=("Segoe UI", 21, "bold"),
        )
        self._heater_label.pack(anchor="w", pady=(2, 0))
        self._heater_hw_var = tk.StringVar(value="—")
        self._heater_hw_label = tk.Label(
            heater_card, textvariable=self._heater_hw_var,
            bg=CARD, fg=FG_DIM, font=("Segoe UI", 8),
        )
        self._heater_hw_label.pack(anchor="w")

        pid_card = tk.Frame(readouts, bg=CARD, padx=14, pady=12)
        pid_card.grid(row=0, column=2, sticky="nsew", padx=6)
        tk.Label(
            pid_card, text="PID CONTROLLER",
            bg=CARD, fg=FG_DIM, font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")
        self._pid_var = tk.StringVar(value="—")
        self._pid_label = tk.Label(
            pid_card, textvariable=self._pid_var,
            bg=CARD, fg=FG, font=("Segoe UI", 14, "bold"),
        )
        self._pid_label.pack(anchor="w", pady=(10, 0))

        manual_card = tk.Frame(readouts, bg=CARD, padx=14, pady=12)
        manual_card.grid(row=0, column=3, sticky="nsew", padx=(6, 0))
        tk.Label(
            manual_card, text="MANUAL BURNER CONTROL",
            bg=CARD, fg=FG_DIM, font=("Segoe UI", 8, "bold"),
        ).pack(anchor="w")
        self._heater_btn = tk.Button(
            manual_card, text="●  HEATER ON",
            bg=GREEN, fg="#06251b", activebackground="#6ee7b7",
            font=("Segoe UI", 9, "bold"), width=14,
            relief="flat", cursor="hand2", command=self._toggle_heater,
            padx=8, pady=8,
        )
        self._heater_btn.pack(anchor="w", pady=(7, 0))

        self._alarm_var = tk.StringVar(value="●  THERMAL STATUS: IDLE")
        self._alarm_bar = tk.Frame(parent, bg=CARD, padx=12, pady=8)
        self._alarm_bar.pack(fill="x")
        self._alarm_label = tk.Label(
            self._alarm_bar, textvariable=self._alarm_var,
            bg=CARD, fg=FG_DIM, font=("Segoe UI", 9, "bold"),
            justify="left", anchor="w", wraplength=900,
        )
        self._alarm_label.pack(side="left", fill="x", expand=True)
        self._reset_btn = tk.Button(
            self._alarm_bar, text="RESET ALARM",
            bg=AMBER, fg="#302000", activebackground="#fcd34d",
            font=("Segoe UI", 8, "bold"), relief="flat", cursor="hand2",
            state="disabled", command=self._reset_alarm,
            padx=10, pady=7,
        )
        self._reset_btn.pack(side="right", padx=(8, 0))

    # ------------------------------------------------------------------
    # Pipeline canvas
    # ------------------------------------------------------------------

    def _build_pipeline(self, parent: tk.Frame) -> None:
        c = tk.Canvas(
            parent, bg=CARD, width=_CW, height=_CH,
            highlightthickness=0, borderwidth=0,
        )
        c.pack(anchor="center", expand=True, pady=(10, 0))
        self._pipe_canvas = c

        abbr = {"Frame": "FRAME", "Hexagonal_Screw": "HEX", "Washer": "WASH", "Flat_Head_Screw": "FLAT", "Rubber_feet": "RUBBER", "Wooden_Back_Rest": "BACK", "Wooden_Seat": "SEAT"}

        def box(cx: int, cy: int, label: str, key: str) -> None:
            x0, y0 = cx - _BHW, cy - _BHH
            x1, y1 = cx + _BHW, cy + _BHH
            r = c.create_rectangle(x0, y0, x1, y1,
                                   fill=CARD, outline=BORDER, width=1)
            t = c.create_text(cx, cy, text=label, fill=FG_DIM,
                              font=("Segoe UI", 8, "bold"), justify="center")
            self._stage_items[key] = (r, t)

        def arrow(x1: int, y1: int, x2: int, y2: int) -> None:
            c.create_line(x1, y1, x2, y2, fill=BORDER, width=2,
                          arrow=tk.LAST, arrowshape=(5, 7, 3))

        for name, y in _LANE_Y.items():
            s = abbr[name]
            box(_X_MAKE, y, f"MAKE\n{s}",   f"make_{name}")
            box(_X_QC,   y, f"QC\n{s}",     f"qc_{name}")
            box(_X_BIN,  y, f"BIN\n{s}",    f"bin_{name}")
            arrow(_X_MAKE + _BHW, y,          _X_QC  - _BHW, y)
            arrow(_X_QC  + _BHW, y,          _X_BIN - _BHW, y)
            arrow(_X_BIN + _BHW, y,          _X_ASSM - _BHW, _CTR_Y)

        box(_X_ASSM, _CTR_Y, "ASSM",        "assembly")
        box(_X_FQC,  _CTR_Y, "FINAL\nQC",   "final_qc")
        box(_X_PACK, _CTR_Y, "PACK",        "packaging")
        box(_X_SHIP, _CTR_Y, "SHIP",        "shipped")

        arrow(_X_ASSM + _BHW, _CTR_Y,       _X_FQC  - _BHW, _CTR_Y)
        arrow(_X_FQC  + _BHW, _CTR_Y,       _X_PACK - _BHW, _CTR_Y)
        arrow(_X_PACK + _BHW, _CTR_Y,       _X_SHIP - _BHW, _CTR_Y)

    # ------------------------------------------------------------------
    # Stage highlighting
    # ------------------------------------------------------------------

    def _highlight_stage(self, stage: str, component: str) -> None:
        if self._active_stage and self._active_stage in self._stage_items:
            r, t = self._stage_items[self._active_stage]
            self._pipe_canvas.itemconfig(r, fill=CARD, outline=BORDER)
            self._pipe_canvas.itemconfig(t, fill=FG_DIM)

        self._active_stage = stage
        if stage not in self._stage_items:
            return
        color = COMP_COLORS.get(component, ACCENT)
        r, t = self._stage_items[stage]
        self._pipe_canvas.itemconfig(r, fill=color, outline=color)
        self._pipe_canvas.itemconfig(t, fill="#111111")

    def _reset_pipeline(self) -> None:
        for r, t in self._stage_items.values():
            self._pipe_canvas.itemconfig(r, fill=CARD, outline=BORDER)
            self._pipe_canvas.itemconfig(t, fill=FG_DIM)
        self._active_stage = None

    # ------------------------------------------------------------------
    # Controls
    # ------------------------------------------------------------------

    def _start(self) -> None:
        if self._thread and self._thread.is_alive():
            return

        # Reset production counters
        self._n_assembled = 0
        self._n_rejected  = 0
        self._assembled_var.set("0")
        self._rejected_var.set("0")
        self._tree.delete(*self._tree.get_children())
        self._status_var.set("● Running")
        self._status_label.config(fg=GREEN)
        self._reset_pipeline()

        # Reset thermal display
        self._thermal_fault = False
        self._temp_var.set("—")
        self._heater_var.set("—")
        self._heater_hw_var.set("—")
        self._pid_var.set("—")
        self._temp_label.config(fg=FG_DIM)
        self._heater_label.config(fg=FG_DIM)
        self._heater_hw_label.config(fg=FG_DIM)
        self._pid_label.config(fg=FG_DIM)
        self._alarm_var.set("  ●  THERMAL STATUS: OK")
        self._alarm_bar.config(bg=PANEL)
        self._alarm_label.config(bg=PANEL, fg=FG_DIM)
        self._reset_btn.config(state="disabled")

        # Reset heater to ON
        self._heater_enabled.set()
        self._heater_btn.config(
            text="●  HEATER ON", bg=GREEN, fg="#06251b",
            activebackground="#6ee7b7",
        )

        self._machine_state = "Productive"
        self._stop_event.clear()
        random.seed(42)

        line = InstrumentedLine(self._q, self._stop_event)
        self._thread = threading.Thread(target=line.run_until_stopped, daemon=True)
        self._thread.start()

        # Only start a new thermal controller if one is not already running
        # (after a fault, the thermal thread stays alive for temperature recovery)
        if self._thermal_thread is None or not self._thermal_thread.is_alive():
            self._thermal_stop_event.clear()
            thermal = ThermalController(self._q, self._thermal_stop_event, self._heater_enabled)
            self._thermal_thread = thermal
            self._thermal_thread.start()

        self._btn_start.config(state="disabled")
        self._btn_stop.config(state="normal")

    def _stop(self) -> None:
        """Stop the production line only (used by fault handler)."""
        self._stop_event.set()
        self._btn_stop.config(state="disabled")

    def _stop_all(self) -> None:
        """Stop both the production line and the thermal controller (manual stop)."""
        self._machine_state = "Standby"
        self._stop_event.set()
        self._thermal_stop_event.set()
        self._btn_stop.config(state="disabled")

    def _update_start_btn(self) -> None:
        """Enable START only when idle, alarm cleared, and temperature is safe."""
        prod_running = self._thread is not None and self._thread.is_alive()
        if (not prod_running
                and not self._thermal_fault
                and self._current_temp >= TEMP_MIN_FAULT):
            self._btn_start.config(state="normal")
        else:
            self._btn_start.config(state="disabled")

    def _toggle_heater(self) -> None:
        if self._heater_enabled.is_set():
            self._heater_enabled.clear()
            self._heater_btn.config(
                text="■  HEATER OFF", bg=RED, fg="#fff",
                activebackground="#fda4af",
            )
        else:
            self._heater_enabled.set()
            self._heater_btn.config(
                text="●  HEATER ON", bg=GREEN, fg="#06251b",
                activebackground="#6ee7b7",
            )

    # ------------------------------------------------------------------
    # Event pump  (UI thread, every 50 ms)
    # ------------------------------------------------------------------

    def _poll(self) -> None:
        try:
            while True:
                evt = self._q.get_nowait()
                t = evt["type"]

                if t == EVT_ASSEMBLED:
                    self._n_assembled += 1
                    self._assembled_var.set(str(self._n_assembled))

                elif t == EVT_REJECTED:
                    self._n_rejected += 1
                    self._rejected_var.set(str(self._n_rejected))
                    self._tree.insert("", "end", values=(
                        evt["item"], evt["station"], evt["reason"],
                    ))
                    self._tree.yview_moveto(1.0)

                elif t == EVT_STAGE:
                    self._highlight_stage(evt["stage"], evt["component"])

                elif t == EVT_STATUS:
                    self._status_var.set(evt["msg"])
                    self._status_label.config(
                        fg=GREEN if "Running" in evt["msg"] else FG_DIM
                    )

                elif t == EVT_STOPPED:
                    self._machine_state = "Standby"
                    self._reset_pipeline()
                    self._update_start_btn()

                elif t == EVT_TEMP:
                    self._handle_temp_event(evt)

                elif t == EVT_FAULT:
                    self._handle_fault_event(evt)

                elif t == EVT_RECOVERED:
                    self._handle_recovered_event()

                elif t == EVT_HEATER_TRIPPED:
                    self._heater_btn.config(
                        text="■  HEATER OFF", bg=RED, fg="#fff",
                        activebackground="#fda4af",
                    )

        except queue.Empty:
            pass
        self.after(50, self._poll)

    def _handle_temp_event(self, evt: dict) -> None:
        temp      = evt["temp"]
        heater    = evt["heater"]
        fault     = evt["fault"]
        manual_on = evt.get("manual_on", True)
        pid_state = "FAILED" if fault or not manual_on else (
            "ACTIVE" if abs(temp - TEMP_SETPOINT) <= 2.0 else "ADJUSTING"
        )

        self._current_temp = temp
        self._temp_var.set(f"{temp:.1f} °C")
        self._heater_var.set(f"{heater:.1f} %")
        self._update_start_btn()

        self._influx.push({
            "temperature":   temp,
            "heater_output": heater,
            "manual_on":     manual_on,
            "pid_state":     pid_state,
            "fault":         fault,
            "parts_total":   self._n_assembled,
            "rejects":       self._n_rejected,
            "state":         self._machine_state,
        })

        if fault:
            self._temp_label.config(fg=RED)
            self._heater_label.config(fg=RED)
            self._heater_hw_var.set("OFFLINE")
            self._heater_hw_label.config(fg=RED)
            self._pid_var.set("FAULT")
            self._pid_label.config(fg=RED)

        elif not manual_on:
            color = RED if temp < TEMP_SETPOINT - 5 else AMBER
            self._temp_label.config(fg=color)
            self._heater_label.config(fg=FG_DIM)
            self._heater_hw_var.set("HEATER OFF")
            self._heater_hw_label.config(fg=AMBER)
            self._pid_var.set("STANDBY")
            self._pid_label.config(fg=AMBER)

        elif abs(temp - TEMP_SETPOINT) <= 2.0:
            self._temp_label.config(fg=GREEN)
            self._heater_label.config(fg=ACCENT)
            self._heater_hw_var.set("HEATER OK")
            self._heater_hw_label.config(fg=GREEN)
            self._pid_var.set("PID ACTIVE")
            self._pid_label.config(fg=GREEN)

        else:
            self._temp_label.config(fg=AMBER)
            self._heater_label.config(fg=AMBER)
            self._heater_hw_var.set("HEATER OK")
            self._heater_hw_label.config(fg=AMBER)
            self._pid_var.set("ADJUSTING")
            self._pid_label.config(fg=AMBER)

    def _handle_fault_event(self, evt: dict) -> None:
        temp = evt["temp"]
        self._thermal_fault  = True
        self._machine_state  = "Fault"
        msg = (
            f"  ⚠  ALARM — OVEN TEMP TOO LOW: {temp:.1f} °C"
            f"  (min {TEMP_MIN_FAULT:.0f} °C) — Turn heater ON to recover  ⚠"
        )
        self._alarm_var.set(msg)
        self._alarm_bar.config(bg=RED)
        self._alarm_label.config(bg=RED, fg="#ffffff")
        self._status_var.set("⚠ FAULT — Turn heater ON to recover temperature")
        self._status_label.config(fg=RED)
        # Stop only the production line; thermal controller keeps running
        # so the operator can turn the heater on and let temperature recover.
        self._stop()

    def _handle_recovered_event(self) -> None:
        # Temperature is back above minimum — enable RESET so operator can
        # acknowledge and clear the alarm.  Do not auto-clear: the operator
        # must confirm the system is safe before restarting.
        self._alarm_var.set(
            f"  ⚠  ALARM ACTIVE — Temperature recovered above {TEMP_MIN_FAULT:.0f} °C"
            "  — press RESET ALARM to clear"
        )
        self._reset_btn.config(state="normal")
        self._status_var.set("● Temperature recovered — reset alarm then press START")
        self._status_label.config(fg=AMBER)

    def _reset_alarm(self) -> None:
        self._thermal_fault = False
        self._machine_state = "Standby"
        self._alarm_var.set("  ●  THERMAL STATUS: OK")
        self._alarm_bar.config(bg=PANEL)
        self._alarm_label.config(bg=PANEL, fg=FG_DIM)
        self._reset_btn.config(state="disabled")
        self._status_var.set("■ Idle — press START to run")
        self._status_label.config(fg=FG_DIM)
        self._update_start_btn()

    def destroy(self) -> None:
        self._influx.stop()
        super().destroy()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    HMI().mainloop()
