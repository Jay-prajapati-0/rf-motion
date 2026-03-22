#!/usr/bin/env python3
"""
RF·SIGHT — WiFi Human Presence Detector
Shows a top-down room view with person dot, distance ring, and confidence.

Works on Windows and Linux.

Install:
    pip install pywifi comtypes        (Windows)
    sudo apt install python3-tk        (Linux)

Run:
    python rf_sight.py                 (Windows)
    sudo python rf_sight.py            (Linux)
"""

import tkinter as tk
from tkinter import font as tkfont
import threading, time, re, subprocess, random, math, platform
from collections import deque
from datetime import datetime

OS = platform.system()   # 'Windows' | 'Linux' | 'Darwin'

# ── Config ────────────────────────────────────────────────────────────────────
SAMPLE_INTERVAL   = 1.8    # seconds between scans
HISTORY_LEN       = 60
MOTION_THRESHOLD  = 3.5
MOTION_HOLD_SECS  = 4.0
CALIBRATION_SECS  = 10
MAX_NETWORKS      = 6

# Room dimensions (metres) — edit to match your room
ROOM_W_M = 6.0
ROOM_H_M = 5.0

# ── Colors ────────────────────────────────────────────────────────────────────
BG     = "#010a04"
PANEL  = "#020c05"
GREEN  = "#00ff80"
DIM    = "#005c2e"
BRIGHT = "#00ff80"
BORDER = "#003a1a"
RED    = "#ff3030"
YELLOW = "#ffc800"
CYAN   = "#40dcff"
MONO   = "Courier"

# ─────────────────────────────────────────────────────────────────────────────
#  WiFi Scanning (cross-platform)
# ─────────────────────────────────────────────────────────────────────────────

def scan_windows():
    try:
        out = subprocess.check_output(
            ["netsh", "wlan", "show", "networks", "mode=bssid"],
            capture_output=False, text=True, timeout=12,
            stderr=subprocess.DEVNULL
        )
        nets = []
        for block in re.split(r"\n(?=SSID\s+\d+\s*:)", out):
            sm = re.search(r"SSID\s+\d+\s*:\s*(.+)",   block)
            bm = re.search(r"BSSID\s+1\s*:\s*(.+)",    block)
            qm = re.search(r"Signal\s*:\s*(\d+)%",     block)
            cm = re.search(r"Channel\s*:\s*(\d+)",      block)
            if sm and qm:
                pct  = int(qm.group(1).strip())
                rssi = int(pct / 2 - 100)
                nets.append({
                    "ssid":   sm.group(1).strip() or "(Hidden)",
                    "bssid":  bm.group(1).strip().upper() if bm else "??",
                    "rssi":   rssi,
                    "signal": pct,
                    "channel": int(cm.group(1)) if cm else 0,
                })
        return sorted(nets, key=lambda x: -x["signal"])
    except Exception as e:
        print(f"[WARN] netsh: {e}")
        return []

def scan_nmcli():
    try:
        out = subprocess.check_output(
            ["nmcli", "-t", "-f", "SSID,BSSID,SIGNAL,CHAN",
             "dev", "wifi", "list", "--rescan", "yes"],
            text=True, stderr=subprocess.DEVNULL, timeout=15
        )
        nets = []
        for line in out.strip().splitlines():
            parts = line.rsplit(":", 1)
            if len(parts) < 2: continue
            try:
                chan   = int(parts[1])
                left   = parts[0]
                # now split off SIGNAL
                lparts = left.rsplit(":", 1)
                sig    = int(lparts[1])
                bssid  = ":".join(lparts[0].split(":")[-6:])
                ssid   = ":".join(lparts[0].split(":")[:-6]) or "(Hidden)"
                rssi   = int(sig / 2 - 100)
                nets.append({"ssid": ssid, "bssid": bssid.upper(),
                              "rssi": rssi, "signal": sig, "channel": chan})
            except Exception:
                continue
        return sorted(nets, key=lambda x: -x["signal"])
    except Exception as e:
        print(f"[WARN] nmcli: {e}")
        return []

def scan_iwlist():
    iface = _get_iface()
    try:
        out = subprocess.check_output(
            ["sudo", "iwlist", iface, "scan"],
            text=True, stderr=subprocess.DEVNULL, timeout=15
        )
        nets = []
        for cell in re.split(r"Cell \d+", out)[1:]:
            try:
                ssid  = re.search(r'ESSID:"(.+?)"', cell)
                bssid = re.search(r"Address: (.+)",  cell)
                sig   = re.search(r"Signal level=(-?\d+)", cell)
                chan  = re.search(r"Channel:(\d+)", cell)
                if sig:
                    rssi = int(sig.group(1))
                    nets.append({
                        "ssid":   ssid.group(1) if ssid else "(Hidden)",
                        "bssid":  bssid.group(1).strip().upper() if bssid else "??",
                        "rssi":   rssi,
                        "signal": max(0, rssi + 100),
                        "channel": int(chan.group(1)) if chan else 0,
                    })
            except Exception:
                continue
        return sorted(nets, key=lambda x: -x["signal"])
    except Exception as e:
        print(f"[WARN] iwlist: {e}")
        return []

def _get_iface():
    try:
        out = subprocess.check_output(["iw", "dev"], text=True,
                                       stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            if line.strip().startswith("Interface"):
                return line.strip().split()[-1]
    except Exception:
        pass
    return "wlan0"

def do_scan():
    if OS == "Windows":
        return scan_windows()
    nets = scan_nmcli()
    if nets: return nets
    return scan_iwlist()

# ─────────────────────────────────────────────────────────────────────────────
#  Distance estimator
#  Uses log-distance path loss model:
#    RSSI = TxPower - 10*n*log10(d)
#  Typical WiFi: TxPower ≈ -30 dBm at 1m, n ≈ 2.0–3.5 indoors
# ─────────────────────────────────────────────────────────────────────────────

def rssi_to_distance(rssi, tx_power=-30, n=2.7):
    """Returns distance in metres. Rough but directionally correct."""
    if rssi >= tx_power:
        return 0.5
    d = 10 ** ((tx_power - rssi) / (10 * n))
    return round(min(d, 20.0), 1)   # cap at 20m

# ─────────────────────────────────────────────────────────────────────────────
#  Motion / presence detector
# ─────────────────────────────────────────────────────────────────────────────

class Detector:
    def __init__(self):
        self.histories        = {}   # bssid -> deque of rssi
        self.baseline_var     = {}
        self.calibrated       = False
        self.calibrating      = False
        self.calib_start      = None
        self.calib_buf        = {}
        self.motion_score     = 0.0
        self.motion_active    = False
        self.last_motion_time = 0.0
        self.threshold        = MOTION_THRESHOLD
        self.event_log        = deque(maxlen=30)
        # Presence tracking
        self.presence         = False   # someone in room?
        self.est_distance_m   = None    # estimated distance in metres
        self.confidence       = 0.0     # 0-1

    def start_calibration(self):
        self.calibrating  = True
        self.calibrated   = False
        self.calib_start  = time.time()
        self.calib_buf    = {}
        self.baseline_var = {}
        self._log("CALIBRATION — keep area clear")

    def feed(self, snapshot: dict) -> dict:
        now = time.time()

        for bssid, rssi in snapshot.items():
            self.histories.setdefault(bssid, deque(maxlen=HISTORY_LEN)).append(rssi)
            if self.calibrating:
                self.calib_buf.setdefault(bssid, []).append(rssi)

        if self.calibrating and (now - self.calib_start) >= CALIBRATION_SECS:
            self._finish_cal()

        # Per-network variance scores
        net_data = {}
        total_score = 0.0
        count       = 0
        best_rssi   = -999   # strongest network rssi (for distance)

        for bssid, hist in self.histories.items():
            if len(hist) < 4: continue
            recent   = list(hist)[-20:]
            mean     = sum(recent) / len(recent)
            variance = sum((x - mean) ** 2 for x in recent) / len(recent)
            baseline = self.baseline_var.get(bssid, MOTION_THRESHOLD * 0.7)
            score    = max(0.0, variance - baseline)
            net_data[bssid] = {
                "variance": round(variance, 2),
                "baseline": round(baseline, 2),
                "score":    round(score, 2),
                "history":  list(hist),
                "mean_rssi": round(mean, 1),
            }
            total_score += score
            count       += 1
            if mean > best_rssi:
                best_rssi = mean

        self.motion_score = round(total_score / max(count, 1), 2)

        # Motion decision
        if self.calibrated and self.motion_score > self.threshold:
            self.motion_active    = True
            self.last_motion_time = now
        elif now - self.last_motion_time > MOTION_HOLD_SECS:
            self.motion_active = False

        # Presence + distance + confidence
        if self.motion_active:
            self.presence = True
            # Distance from strongest router's RSSI change
            if best_rssi > -999:
                self.est_distance_m = rssi_to_distance(best_rssi)
            # Confidence: how far above threshold
            ratio = min(1.0, self.motion_score / max(self.threshold * 3, 1))
            self.confidence = round(0.5 + ratio * 0.49, 2)
            if self.confidence > 0.7 and not getattr(self, "_logged_present", False):
                self._log(f"PRESENCE DETECTED  ~{self.est_distance_m}m  {int(self.confidence*100)}%")
                self._logged_present = True
        else:
            if self.presence:
                self._log("AREA CLEAR")
            self.presence       = False
            self.est_distance_m = None
            self.confidence     = 0.0
            self._logged_present = False

        calib_pct = 100
        if self.calibrating:
            calib_pct = min(99, int((now - self.calib_start) / CALIBRATION_SECS * 100))

        return {
            "motion":       self.motion_active,
            "presence":     self.presence,
            "score":        self.motion_score,
            "threshold":    self.threshold,
            "confidence":   self.confidence,
            "distance_m":   self.est_distance_m,
            "calibrated":   self.calibrated,
            "calibrating":  self.calibrating,
            "calib_pct":    calib_pct,
            "networks":     net_data,
        }

    def _finish_cal(self):
        for b, vals in self.calib_buf.items():
            if len(vals) >= 3:
                m = sum(vals) / len(vals)
                v = sum((x - m) ** 2 for x in vals) / len(vals)
                self.baseline_var[b] = v + 0.3
        self.calibrated  = True
        self.calibrating = False
        self.threshold   = max(
            MOTION_THRESHOLD,
            max(self.baseline_var.values(), default=MOTION_THRESHOLD) * 2.8
        )
        self._log(f"READY — threshold {self.threshold:.2f}")

    def _log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.event_log.appendleft(f"[{ts}] {msg}")
        print(f"[{ts}] {msg}")


# ─────────────────────────────────────────────────────────────────────────────
#  Sampler
# ─────────────────────────────────────────────────────────────────────────────

class Sampler:
    def __init__(self):
        self.locked = []

    def get_snapshot(self):
        nets    = do_scan()
        ssid_map = {n["bssid"]: n["ssid"] for n in nets}
        if not self.locked and nets:
            self.locked = [n["bssid"] for n in nets[:MAX_NETWORKS]]
            print(f"[LOCK] {[n['ssid'] for n in nets[:MAX_NETWORKS]]}")
        net_map  = {n["bssid"]: n["rssi"] for n in nets}
        snapshot = {
            b: round(net_map[b] + random.gauss(0, 0.4), 2)
            for b in self.locked if b in net_map
        }
        return snapshot, ssid_map


# ─────────────────────────────────────────────────────────────────────────────
#  GUI
# ─────────────────────────────────────────────────────────────────────────────

class RFSight(tk.Tk):

    ROOM_PAD  = 30     # px padding inside room canvas
    PERSON_R  = 18     # px radius of person dot

    def __init__(self):
        super().__init__()
        self.title("RF·SIGHT — WiFi Presence Detector")
        self.configure(bg=BG)
        self.minsize(980, 640)

        self.sampler  = Sampler()
        self.detector = Detector()
        self.ssid_map = {}
        self.state_   = {}      # latest detector output
        self.running  = True
        self.flash    = 0

        # Person animation state
        self.person_x  = 0.5   # 0-1 relative position in room
        self.person_y  = 0.5
        self.person_tx = 0.5   # target x (wanders when present)
        self.person_ty = 0.5
        self.person_visible = False
        self.person_alpha   = 0.0   # 0=invisible 1=fully shown
        self.anim_tick = 0

        self._build_ui()
        self.detector.start_calibration()
        threading.Thread(target=self._scan_loop, daemon=True).start()
        self._animate()

    # ── Layout ────────────────────────────────────────────────────────────────

    def _build_ui(self):
        # ── Header ──
        hdr = tk.Frame(self, bg=BG)
        hdr.pack(fill="x", padx=16, pady=(12, 4))
        tk.Label(hdr, text="RF·SIGHT", font=(MONO, 22, "bold"),
                 fg=GREEN, bg=BG).pack(side="left")
        tk.Label(hdr, text="  WiFi Human Presence Detector",
                 font=(MONO, 9), fg=DIM, bg=BG).pack(side="left", pady=(7, 0))
        self.clk = tk.Label(hdr, text="", font=(MONO, 13, "bold"), fg=GREEN, bg=BG)
        self.clk.pack(side="right")
        self._tick_clock()

        # ── Main row ──
        main = tk.Frame(self, bg=BG)
        main.pack(fill="both", expand=True, padx=16, pady=4)

        # LEFT — room view
        left = tk.Frame(main, bg=BG)
        left.pack(side="left", fill="both", expand=True)

        tk.Label(left, text="ROOM VIEW  (top-down)",
                 font=(MONO, 8), fg=DIM, bg=BG).pack(anchor="w")

        self.room_canvas = tk.Canvas(left, bg="#000d06",
                                      highlightthickness=1,
                                      highlightbackground=BORDER)
        self.room_canvas.pack(fill="both", expand=True)
        self.room_canvas.bind("<Configure>", self._on_room_resize)

        # RIGHT — status panel
        right = tk.Frame(main, bg=BG, width=280)
        right.pack(side="right", fill="y", padx=(12, 0))
        right.pack_propagate(False)

        self._build_status_panel(right)

        # ── Bottom — signal graphs ──
        tk.Frame(self, height=1, bg=BORDER).pack(fill="x", padx=16, pady=4)
        tk.Label(self, text="SIGNAL VARIANCE  (motion = spike)",
                 font=(MONO, 8), fg=DIM, bg=BG).pack(anchor="w", padx=16)
        self.graph_frame = tk.Frame(self, bg=BG)
        self.graph_frame.pack(fill="x", padx=16, pady=(0, 4))
        self.graph_rows = {}   # bssid -> {frame, canvas, label}

        # ── Event log ──
        tk.Frame(self, height=1, bg=BORDER).pack(fill="x", padx=16)
        self.log_box = tk.Text(self, height=3, font=(MONO, 9),
                                fg=DIM, bg=PANEL, relief="flat", bd=0,
                                highlightthickness=1,
                                highlightbackground=BORDER,
                                state="disabled")
        self.log_box.pack(fill="x", padx=16, pady=(4, 10))

    def _build_status_panel(self, parent):
        # ── Big presence indicator ──
        tk.Label(parent, text="PRESENCE", font=(MONO, 8),
                 fg=DIM, bg=BG).pack(anchor="w", pady=(0, 2))

        self.presence_canvas = tk.Canvas(parent, width=260, height=100,
                                          bg=PANEL, highlightthickness=1,
                                          highlightbackground=BORDER)
        self.presence_canvas.pack(fill="x")

        # ── Distance meter ──
        tk.Label(parent, text="ESTIMATED DISTANCE",
                 font=(MONO, 8), fg=DIM, bg=BG).pack(anchor="w", pady=(10, 2))

        self.dist_canvas = tk.Canvas(parent, width=260, height=70,
                                      bg=PANEL, highlightthickness=1,
                                      highlightbackground=BORDER)
        self.dist_canvas.pack(fill="x")

        # ── Confidence bar ──
        tk.Label(parent, text="CONFIDENCE",
                 font=(MONO, 8), fg=DIM, bg=BG).pack(anchor="w", pady=(10, 2))
        conf_track = tk.Frame(parent, bg="#001a0a", height=14,
                               highlightthickness=1, highlightbackground=BORDER)
        conf_track.pack(fill="x")
        self.conf_fill = tk.Frame(conf_track, bg=GREEN, height=14)
        self.conf_fill.place(x=0, y=0, relheight=1, relwidth=0)
        self.conf_lbl = tk.Label(parent, text="0%", font=(MONO, 9), fg=DIM, bg=BG)
        self.conf_lbl.pack(anchor="e")

        # ── Calibration bar ──
        tk.Label(parent, text="CALIBRATION",
                 font=(MONO, 8), fg=DIM, bg=BG).pack(anchor="w", pady=(6, 2))
        cal_track = tk.Frame(parent, bg="#001a0a", height=8,
                              highlightthickness=1, highlightbackground=BORDER)
        cal_track.pack(fill="x")
        self.cal_fill = tk.Frame(cal_track, bg=YELLOW, height=8)
        self.cal_fill.place(x=0, y=0, relheight=1, relwidth=0)
        self.cal_lbl = tk.Label(parent, text="0%", font=(MONO, 8), fg=DIM, bg=BG)
        self.cal_lbl.pack(anchor="e")

        # ── Motion score ──
        tk.Label(parent, text="MOTION SCORE",
                 font=(MONO, 8), fg=DIM, bg=BG).pack(anchor="w", pady=(10, 2))
        score_track = tk.Frame(parent, bg="#001a0a", height=10,
                                highlightthickness=1, highlightbackground=BORDER)
        score_track.pack(fill="x")
        self.score_fill = tk.Frame(score_track, bg=CYAN, height=10)
        self.score_fill.place(x=0, y=0, relheight=1, relwidth=0)
        self.score_lbl = tk.Label(parent, text="0.00", font=(MONO, 9), fg=DIM, bg=BG)
        self.score_lbl.pack(anchor="e")

        # ── Network count ──
        self.net_count_lbl = tk.Label(parent, text="Networks: —",
                                       font=(MONO, 9), fg=DIM, bg=BG)
        self.net_count_lbl.pack(anchor="w", pady=(8, 0))

        self.thresh_lbl = tk.Label(parent, text="Threshold: —",
                                    font=(MONO, 9), fg=DIM, bg=BG)
        self.thresh_lbl.pack(anchor="w")

        # ── Buttons ──
        tk.Frame(parent, height=1, bg=BORDER).pack(fill="x", pady=8)

        def btn(txt, cmd):
            return tk.Button(parent, text=txt, command=cmd,
                             font=(MONO, 9), fg=GREEN, bg="#001a0a",
                             activebackground="#003a1a", activeforeground=GREEN,
                             relief="flat", padx=10, pady=5, cursor="hand2")

        btn("↺  RECALIBRATE", self._recalibrate).pack(fill="x", pady=2)
        btn("⊕  RESCAN NETS",  self._rescan).pack(fill="x", pady=2)
        btn("✕  CLEAR LOG",    self._clear_log).pack(fill="x", pady=2)

    # ── Scan thread ───────────────────────────────────────────────────────────

    def _scan_loop(self):
        while self.running:
            try:
                snap, sm = self.sampler.get_snapshot()
                self.ssid_map.update(sm)
                if snap:
                    self.state_ = self.detector.feed(snap)
            except Exception as e:
                print(f"[ERR] {e}")
            time.sleep(SAMPLE_INTERVAL)

    # ── Animation loop (30 fps) ───────────────────────────────────────────────

    def _animate(self):
        self.anim_tick += 1
        s = self.state_

        presence   = s.get("presence",    False)
        distance   = s.get("distance_m",  None)
        confidence = s.get("confidence",  0.0)
        score      = s.get("score",       0.0)
        threshold  = s.get("threshold",   MOTION_THRESHOLD)
        calibrated = s.get("calibrated",  False)
        calibrating = s.get("calibrating", False)
        calib_pct  = s.get("calib_pct",   0)
        networks   = s.get("networks",    {})

        # ── Smooth person alpha ──
        target_alpha = 1.0 if presence else 0.0
        self.person_alpha += (target_alpha - self.person_alpha) * 0.08
        self.person_visible = self.person_alpha > 0.02

        # ── Wander person position based on estimated distance ──
        if presence:
            if self.anim_tick % 90 == 0:   # change target every ~3 sec
                angle = random.uniform(0, math.pi * 2)
                d_norm = min(1.0, (distance or 3) / max(ROOM_W_M, ROOM_H_M))
                # keep person inside room with distance as rough radius from center
                self.person_tx = 0.5 + math.cos(angle) * d_norm * 0.38
                self.person_ty = 0.5 + math.sin(angle) * d_norm * 0.35
                self.person_tx = max(0.1, min(0.9, self.person_tx))
                self.person_ty = max(0.1, min(0.9, self.person_ty))

            # Smooth movement
            self.person_x += (self.person_tx - self.person_x) * 0.03
            self.person_y += (self.person_ty - self.person_y) * 0.03

        # ── Draw room ──
        self._draw_room(presence, distance, confidence, calibrating, calib_pct)

        # ── Draw presence indicator ──
        self._draw_presence_indicator(presence, confidence, calibrating)

        # ── Draw distance meter ──
        self._draw_distance_meter(distance, presence)

        # ── Update bars ──
        if calibrating:
            self.cal_fill.config(bg=YELLOW)
            self.cal_fill.place(relwidth=calib_pct / 100)
            self.cal_lbl.config(text=f"{calib_pct}%")
        else:
            self.cal_fill.config(bg=GREEN)
            self.cal_fill.place(relwidth=1.0)
            self.cal_lbl.config(text="100%  ✓" if calibrated else "—")

        conf_pct = confidence
        self.conf_fill.place(relwidth=conf_pct)
        col = RED if conf_pct > 0.7 else (YELLOW if conf_pct > 0.4 else GREEN)
        self.conf_fill.config(bg=col)
        self.conf_lbl.config(
            text=f"{int(conf_pct*100)}%",
            fg=col if presence else DIM
        )

        sc_pct = min(1.0, score / max(threshold * 2, 1))
        self.score_fill.place(relwidth=sc_pct)
        self.score_fill.config(bg=RED if presence else CYAN)
        self.score_lbl.config(
            text=f"{score:.2f} / {threshold:.2f}",
            fg=RED if presence else DIM
        )

        self.net_count_lbl.config(
            text=f"Networks: {len(networks)} monitored",
            fg=GREEN if networks else DIM
        )
        self.thresh_lbl.config(
            text=f"Threshold: {threshold:.2f} ({'auto' if calibrated else 'default'})",
            fg=DIM
        )

        # ── Signal graphs ──
        self._update_graphs(networks)

        # ── Event log ──
        self.log_box.config(state="normal")
        self.log_box.delete("1.0", "end")
        for line in self.detector.event_log:
            tag_col = RED if "PRESENCE" in line else (GREEN if "READY" in line or "CLEAR" in line else DIM)
            self.log_box.insert("end", line + "\n")
        self.log_box.config(state="disabled")

        self.after(33, self._animate)   # ~30 fps

    # ── Room drawing ──────────────────────────────────────────────────────────

    def _on_room_resize(self, event):
        pass   # canvas resizes automatically

    def _room_coords(self):
        """Returns (x0,y0,x1,y1) of the room rectangle in canvas pixels."""
        W = self.room_canvas.winfo_width()  or 500
        H = self.room_canvas.winfo_height() or 400
        p = self.ROOM_PAD
        return p, p, W - p, H - p

    def _to_canvas(self, rx, ry):
        """Convert 0-1 room coords to canvas pixels."""
        x0, y0, x1, y1 = self._room_coords()
        return x0 + rx * (x1 - x0), y0 + ry * (y1 - y0)

    def _draw_room(self, presence, distance, confidence, calibrating, calib_pct):
        c = self.room_canvas
        c.delete("all")
        W = c.winfo_width()  or 500
        H = c.winfo_height() or 400
        x0, y0, x1, y1 = self._room_coords()
        rw = x1 - x0
        rh = y1 - y0

        # ── Background ──
        c.create_rectangle(0, 0, W, H, fill="#000d06", outline="")

        # ── Grid (floor tiles) ──
        grid_cols = 12
        grid_rows = int(grid_cols * rh / max(rw, 1))
        for i in range(grid_cols + 1):
            x = x0 + i / grid_cols * rw
            c.create_line(x, y0, x, y1, fill="#001808", width=1)
        for j in range(grid_rows + 1):
            y = y0 + j / grid_rows * rh
            c.create_line(x0, y, x1, y, fill="#001808", width=1)

        # ── Room walls ──
        c.create_rectangle(x0, y0, x1, y1,
                            outline=BORDER, width=2, fill="")

        # ── Corner brackets ──
        blen = 16
        for (cx_, cy_), dx, dy in [
            ((x0, y0), 1, 1), ((x1, y0), -1, 1),
            ((x0, y1), 1, -1), ((x1, y1), -1, -1)
        ]:
            c.create_line(cx_, cy_, cx_ + dx*blen, cy_, fill=GREEN, width=2)
            c.create_line(cx_, cy_, cx_, cy_ + dy*blen, fill=GREEN, width=2)

        # ── Door hint (bottom center) ──
        door_cx = (x0 + x1) / 2
        door_w  = 40
        c.create_rectangle(door_cx - door_w/2, y1 - 3,
                            door_cx + door_w/2, y1 + 3,
                            fill="#002a10", outline=DIM)
        c.create_text(door_cx, y1 + 12, text="DOOR",
                      fill=DIM, font=(MONO, 7))

        # ── Room label ──
        c.create_text(x0 + 6, y0 + 6,
                      text=f"ROOM  {ROOM_W_M}m × {ROOM_H_M}m",
                      fill=DIM, font=(MONO, 8), anchor="nw")

        # ── Adapter icon (you / TX source) at top-left of room ──
        ax, ay = self._to_canvas(0.08, 0.1)
        c.create_rectangle(ax - 10, ay - 6, ax + 10, ay + 6,
                            fill="#001a0a", outline=GREEN, width=1)
        c.create_text(ax, ay, text="TX", fill=GREEN, font=(MONO, 7, "bold"))
        c.create_text(ax, ay + 16, text="WN722N", fill=DIM, font=(MONO, 6))

        # ── Calibration overlay ──
        if calibrating:
            msg = f"CALIBRATING…  {calib_pct}%  keep area clear"
            c.create_rectangle(x0 + 10, y0 + rh*0.4 - 18,
                                x1 - 10, y0 + rh*0.4 + 18,
                                fill="#020c05", outline=YELLOW, width=1)
            c.create_text((x0+x1)/2, y0 + rh*0.4,
                           text=msg, fill=YELLOW,
                           font=(MONO, 10, "bold"))
            self.after(33, lambda: None)
            return

        # ── Distance rings from adapter ──
        ax, ay = self._to_canvas(0.08, 0.1)
        px_per_m = rw / ROOM_W_M   # pixels per metre

        for ring_m in [1, 2, 3, 5, 8]:
            ring_px = ring_m * px_per_m
            alpha_ring = max(0, 60 - ring_m * 6)
            ring_col = f"#{alpha_ring:02x}{min(255, alpha_ring*2):02x}{alpha_ring//2:02x}"
            c.create_oval(ax - ring_px, ay - ring_px,
                          ax + ring_px, ay + ring_px,
                          outline="#002a14", width=1)
            c.create_text(ax + ring_px + 3, ay,
                           text=f"{ring_m}m", fill="#002a14",
                           font=(MONO, 7), anchor="w")

        # ── Highlight the detected distance ring ──
        if distance and presence:
            ring_px = distance * px_per_m
            ring_col = RED if confidence > 0.7 else YELLOW
            # Animated pulse
            pulse = 0.85 + 0.15 * math.sin(self.anim_tick * 0.15)
            rp = ring_px * pulse
            c.create_oval(ax - rp, ay - rp, ax + rp, ay + rp,
                           outline=ring_col, width=2)
            c.create_text(ax + ring_px + 4, ay - 10,
                           text=f"~{distance}m", fill=ring_col,
                           font=(MONO, 9, "bold"))

        # ── Person dot ──
        if self.person_visible:
            px, py = self._to_canvas(self.person_x, self.person_y)
            alpha  = self.person_alpha
            col    = RED if confidence > 0.7 else YELLOW

            # Glow aura
            aura_r = self.PERSON_R * 2.5 * alpha
            aura = c.create_oval(px - aura_r, py - aura_r,
                                  px + aura_r, py + aura_r,
                                  fill="#1a0000" if col == RED else "#1a1000",
                                  outline="")

            # Body silhouette (simple oval body + circle head)
            body_w = int(self.PERSON_R * 0.7 * alpha)
            body_h = int(self.PERSON_R * 1.1 * alpha)
            head_r = int(self.PERSON_R * 0.45 * alpha)
            if body_w > 2 and body_h > 2:
                c.create_oval(px - body_w, py - body_h//2,
                               px + body_w, py + body_h,
                               fill=col, outline="")
                c.create_oval(px - head_r, py - body_h//2 - head_r*2,
                               px + head_r, py - body_h//2,
                               fill=col, outline="")

            # Crosshair
            cr = int(self.PERSON_R * 1.8 * alpha)
            c.create_oval(px-cr, py-cr, px+cr, py+cr,
                           outline=col, width=1)
            c.create_line(px-cr-6, py, px+cr+6, py, fill=col, width=1)
            c.create_line(px, py-cr-6, px, py+cr+6, fill=col, width=1)

            # Label
            if alpha > 0.5:
                conf_txt = f"{int(confidence*100)}% conf"
                c.create_text(px, py + cr + 14,
                               text=f"HUMAN  {conf_txt}",
                               fill=col, font=(MONO, 9, "bold"))
                if distance:
                    c.create_text(px, py + cr + 28,
                                   text=f"~{distance}m from TX",
                                   fill=col, font=(MONO, 8))

        # ── Clear indicator ──
        if not presence and not calibrating:
            c.create_text((x0+x1)/2, (y0+y1)/2,
                           text="● AREA CLEAR",
                           fill="#003a1a", font=(MONO, 12, "bold"))

    # ── Presence indicator ────────────────────────────────────────────────────

    def _draw_presence_indicator(self, presence, confidence, calibrating):
        c  = self.presence_canvas
        W  = c.winfo_width()  or 260
        H  = c.winfo_height() or 100
        c.delete("all")

        c.create_rectangle(0, 0, W, H, fill=PANEL, outline="")

        if calibrating:
            c.create_text(W//2, H//2, text="CALIBRATING…",
                           fill=YELLOW, font=(MONO, 12, "bold"))
            return

        if presence:
            # Flash background
            self.flash = (self.flash + 1) % 20
            bg = "#1a0000" if self.flash < 10 else "#0d0000"
            c.create_rectangle(0, 0, W, H, fill=bg, outline="")

            # Big status text
            c.create_text(W//2, H//2 - 16,
                           text="⚠  PERSON DETECTED",
                           fill=RED, font=(MONO, 13, "bold"))
            c.create_text(W//2, H//2 + 12,
                           text=f"Confidence: {int(confidence*100)}%",
                           fill=YELLOW, font=(MONO, 10))
        else:
            c.create_text(W//2, H//2 - 8,
                           text="● NO PRESENCE",
                           fill="#003a1a", font=(MONO, 13, "bold"))
            c.create_text(W//2, H//2 + 14,
                           text="area is clear",
                           fill=DIM, font=(MONO, 9))

    # ── Distance meter ────────────────────────────────────────────────────────

    def _draw_distance_meter(self, distance, presence):
        c = self.dist_canvas
        W = c.winfo_width()  or 260
        H = c.winfo_height() or 70
        c.delete("all")
        c.create_rectangle(0, 0, W, H, fill=PANEL, outline="")

        max_m   = 10.0
        bar_x0  = 16
        bar_x1  = W - 16
        bar_y   = H // 2
        bar_w   = bar_x1 - bar_x0

        # Track line
        c.create_line(bar_x0, bar_y, bar_x1, bar_y, fill=BORDER, width=3)

        # Distance ticks
        for m in [0, 1, 2, 3, 5, 8, 10]:
            x = bar_x0 + (m / max_m) * bar_w
            c.create_line(x, bar_y - 5, x, bar_y + 5, fill=DIM, width=1)
            c.create_text(x, bar_y + 16, text=f"{m}m",
                           fill=DIM, font=(MONO, 7))

        if presence and distance is not None:
            d_clamped = min(distance, max_m)
            dot_x = bar_x0 + (d_clamped / max_m) * bar_w

            # Fill line
            col = RED if distance < 2 else (YELLOW if distance < 4 else GREEN)
            c.create_line(bar_x0, bar_y, dot_x, bar_y, fill=col, width=3)

            # Dot
            c.create_oval(dot_x - 8, bar_y - 8,
                           dot_x + 8, bar_y + 8,
                           fill=col, outline="")
            c.create_text(dot_x, bar_y - 18,
                           text=f"~{distance}m",
                           fill=col, font=(MONO, 10, "bold"))
        else:
            c.create_text(W//2, bar_y - 16,
                           text="—  no presence detected  —",
                           fill=DIM, font=(MONO, 8))

    # ── Signal graphs ─────────────────────────────────────────────────────────

    def _update_graphs(self, networks):
        GH = 70
        for bssid in list(self.graph_rows):
            if bssid not in networks:
                self.graph_rows[bssid]["frame"].destroy()
                del self.graph_rows[bssid]

        for bssid, data in networks.items():
            hist = data["history"]
            var  = data["variance"]
            sc   = data["score"]
            ssid = self.ssid_map.get(bssid, bssid[:16])
            mv   = sc > 0.5
            col  = RED if mv else CYAN

            if bssid not in self.graph_rows:
                fr = tk.Frame(self.graph_frame, bg=BG)
                fr.pack(side="left", fill="y", padx=2)
                lbl = tk.Label(fr, font=(MONO, 7), bg=BG, fg=DIM,
                                justify="left", anchor="w")
                lbl.pack(anchor="w")
                cv = tk.Canvas(fr, width=140, height=GH, bg=PANEL,
                                highlightthickness=1, highlightbackground=BORDER)
                cv.pack()
                self.graph_rows[bssid] = {"frame": fr, "canvas": cv, "label": lbl}

            row = self.graph_rows[bssid]
            row["label"].config(
                text=f"{ssid[:14]}\nVar:{var:.1f} Sc:{sc:.1f}",
                fg=col
            )
            cv = row["canvas"]
            cW = 140; cH = GH
            cv.delete("all")

            if len(hist) < 2:
                cv.create_text(cW//2, cH//2, text="…", fill=DIM, font=(MONO, 9))
                continue

            mn = min(hist) - 1; mx = max(hist) + 1; rng = max(mx - mn, 3)
            ty = lambda v: cH - int((v - mn) / rng * (cH - 8)) - 4
            tx = lambda i: int(i / (len(hist) - 1) * (cW - 4)) + 2

            pts = []
            for i, v in enumerate(hist): pts += [tx(i), ty(v)]
            if len(pts) >= 4:
                cv.create_line(pts, fill=col, width=1, smooth=True)

            # Latest dot
            lx, ly = tx(len(hist)-1), ty(hist[-1])
            cv.create_oval(lx-3, ly-3, lx+3, ly+3, fill=col, outline="")

            if mv:
                cv.create_text(cW//2, 8, text="MOTION",
                                fill=RED, font=(MONO, 7, "bold"))

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _tick_clock(self):
        self.clk.config(text=datetime.now().strftime("%H:%M:%S"))
        self.after(1000, self._tick_clock)

    def _recalibrate(self):
        self.detector.start_calibration()

    def _rescan(self):
        self.sampler.locked = []
        print("[INFO] Rescanning…")

    def _clear_log(self):
        self.detector.event_log.clear()

    def destroy(self):
        self.running = False
        super().destroy()


# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 55)
    print("  RF·SIGHT — WiFi Human Presence Detector")
    print(f"  OS: {OS}")
    print("=" * 55)
    print()
    print("  TIPS:")
    print("  • Keep still / leave room during 10s calibration")
    print("  • Walk between your WN722N and the nearest router")
    print("  • Edit ROOM_W_M / ROOM_H_M to match your room size")
    print()
    if OS != "Windows":
        print("  Run with sudo for best scan results:")
        print("  sudo python rf_sight.py")
        print()

    RFSight().mainloop()