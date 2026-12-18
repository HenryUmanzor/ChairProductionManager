"""
producer.py - Generates fake factory data and writes it to InfluxDB.

Run InfluxDB + Grafana first:
    docker compose up -d

Install the client once:
    pip install -r requirements.txt

Then start the producer:
    python producer.py

It writes a sample every 0.5 seconds to bucket 'factory'. Open Grafana
at http://localhost:3000 (admin/admin) and use Explore or a dashboard
to query the machine measurement.

Powder-coat cure oven — the recirculating air temperature must stay above
185 °C to avoid a cure fault.  A PID controller drives a gas burner.
If the heater trips (simulated randomly) and temperature falls below
the fault threshold, a fault flag is written to InfluxDB.
"""

import random
import time
from datetime import datetime, timezone

from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

# --- Connection settings (match docker-compose.yml) -----------------------

URL    = "http://localhost:8086"
TOKEN  = "my-super-secret-token"
ORG    = "lecture"
BUCKET = "factory"
LINE   = "A"

# --- Machine states -------------------------------------------------------

STATES       = ["Productive", "Standby", "Unscheduled Downtime"]
STATE_WEIGHTS = [0.85, 0.10, 0.05]

# --- Powder-coat oven parameters -------------------------------------------

TEMP_SETPOINT  = 190.0  # °C
TEMP_MIN_FAULT = 185.0  # °C
AMBIENT_TEMP   = 20.0   # °C
PROCESS_GAIN   = 2.5    # °C per % heater output
PROCESS_TAU    = 300.0  # s
DEAD_TIME      = 20.0   # s
SAMPLE_TIME    = 0.5    # s

# PID parameters (SIMC tuning)
PID_KC = 3.0
PID_TI = 160.0
PID_TD = 8.0
PID_TF = 0.8
SETPOINT_WEIGHT = 0.6
ANTI_WINDUP_TIME = 36.0
OUTPUT_MIN, OUTPUT_MAX = 5.0, 100.0

# Heater-trip probability per sample (0.5 s) and recovery window
TRIP_PROB     = 0.003   # ≈ one trip every 2.8 min on average
TRIP_MIN_TICKS = 60
TRIP_MAX_TICKS = 90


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

def next_state(current: str) -> str:
    if random.random() < 0.92:
        return current
    return random.choices(STATES, weights=STATE_WEIGHTS)[0]


def main() -> None:
    print(f"Sending data to {URL} (bucket={BUCKET}, line={LINE}). Ctrl+C to stop.")
    client    = InfluxDBClient(url=URL, token=TOKEN, org=ORG)
    write_api = client.write_api(write_options=SYNCHRONOUS)

    parts_total = 0
    state       = "Productive"
    t           = 0

    # Pre-load integral so the oven starts near its 190 °C steady-state output.
    steady_output = (TEMP_SETPOINT - AMBIENT_TEMP) / PROCESS_GAIN
    proportional_at_setpoint = PID_KC * (
        SETPOINT_WEIGHT * TEMP_SETPOINT - TEMP_SETPOINT
    )
    ss_integral = (steady_output - proportional_at_setpoint) / (PID_KC / PID_TI)
    pid = PIDController(
        PID_KC,
        PID_KC / PID_TI,
        PID_KC * PID_TD,
        TEMP_SETPOINT,
        out_min=OUTPUT_MIN,
        out_max=OUTPUT_MAX,
        initial_integral=ss_integral,
        setpoint_weight=SETPOINT_WEIGHT,
        derivative_filter_time=PID_TF,
        anti_windup_time=ANTI_WINDUP_TIME,
    )
    temperature  = TEMP_SETPOINT
    heater_history = [steady_output] * (int(DEAD_TIME / SAMPLE_TIME) + 1)
    heater_trip_remaining = 0   # ticks left in current heater failure

    try:
        while True:
            dt = SAMPLE_TIME

            # ── Heater trip simulation ────────────────────────────────
            if heater_trip_remaining > 0:
                heater_ok = False
                heater_trip_remaining -= 1
            elif random.random() < TRIP_PROB:
                heater_ok = False
                heater_trip_remaining = random.randint(TRIP_MIN_TICKS, TRIP_MAX_TICKS) - 1
            else:
                heater_ok = True

            # ── PID + temperature model ───────────────────────────────
            heater_output = pid.compute(temperature, dt)
            effective_output = heater_output if heater_ok else 0.0
            heater_history.append(effective_output)
            delayed_output = heater_history.pop(0)

            equilibrium = AMBIENT_TEMP + PROCESS_GAIN * delayed_output
            dT = (equilibrium - temperature) * dt / PROCESS_TAU
            dT += random.uniform(-0.05, 0.05) * dt
            if dT > 0:
                dT = min(dT, 15.0 / 60.0 * dt)
            temperature = max(AMBIENT_TEMP, temperature + dT)

            fault = temperature < TEMP_MIN_FAULT
            pid_state = "FAILED" if fault or not heater_ok else (
                "ACTIVE" if abs(temperature - TEMP_SETPOINT) <= 2.0 else "ADJUSTING"
            )

            # ── Machine state + part counter ──────────────────────────
            state = next_state(state)
            effective_state = "Fault" if fault else state
            if state == "Productive" and not fault and random.random() < 0.6:
                parts_total += 1

            # ── Write to InfluxDB ─────────────────────────────────────
            point = (
                Point("machine")
                .tag("line", LINE)
                .field("temperature",   float(temperature))
                .field("temp_setpoint", float(TEMP_SETPOINT))
                .field("heater_output", float(heater_output))
                .field("heater_ok",     int(heater_ok))
                .field("pid_state",     pid_state)
                .field("fault",         int(fault))
                .field("parts_total",   int(parts_total))
                .field("state",         effective_state)
                .time(datetime.now(timezone.utc))
            )
            write_api.write(bucket=BUCKET, record=point)

            status = "FAULT" if fault else ("TRIP" if not heater_ok else "OK  ")
            print(
                f"t={t:5d}  T={temperature:5.2f}°C  SP={TEMP_SETPOINT:.1f}°C"
                f"  Heater={heater_output:5.1f}%  [{status}]"
                f"  PID={pid_state}"
                f"  parts={parts_total:4d}  state={effective_state}"
            )

            t += 1
            time.sleep(SAMPLE_TIME)

    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        client.close()


if __name__ == "__main__":
    main()
