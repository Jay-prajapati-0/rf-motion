#!/usr/bin/env python3
"""
RF·SIGHT — Real WiFi RSSI Motion Detector for Linux
Uses signal fluctuations from nearby routers to detect movement.

Requirements:
    sudo apt install python3-tk network-manager
    (run with sudo for best scanning results)

Run:
    source ~/rfvenv/bin/activate
    sudo python rf_motion.py
"""

import tkinter as tk
import threading
import time
import re
import subprocess
import random
from collections import deque
from datetime import datetime

# ── Config ────────────────────────────────────────────────────────────────────
SAMPLE_INTERVAL  = 2.0
HISTORY_LEN      = 50
MOTION_THRESHOLD = 3.5
MOTION_HOLD_SECS = 3.0
CALIBRATION_SECS = 10
MAX_NETWORKS     = 5

BG = "#010a04"; GREEN = "#00ff80"; DIM = "#00994d"
DARK = "#020c05"; BORDER = "#003a1a"; RED = "#ff5040"
YELLOW = "#ffc800"; MONO = "Courier"

# ── WiFi scanning ─────────────────────────────────────────────────────────────

def get_iface():
    try:
        out = subprocess.check_output(["iw", "dev"], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("Interface"):
                return line.split()[-1]
    except Exception:
        pass
    return "wlan0"


def scan_nmcli():
    try:
        out = subprocess.check_output(
            ["nmcli", "-t", "-f", "SSID,BSSID,SIGNAL", "dev", "wifi", "list", "--rescan", "yes"],
            text=True, stderr=subprocess.DEVNULL, timeout=15
        )
        nets = []
        for line in out.strip().splitlines():
            # Format: SSID:AA:BB:CC:DD:EE:FF:SIGNAL
            # BSSID has colons so we split carefully
            parts = line.rsplit(":", 1)          # split off SIGNAL from right
            if len(parts) < 2:
                continue
            try:
                signal = int(parts[1])
                left   = parts[0]                # "SSID:AA:BB:CC:DD:EE:FF"
                bssid  = ":".join(left.split(":")[-6:])
                ssid   = ":".join(left.split(":")[:-6]) or "(Hidden)"
                rssi   = int((signal / 2) - 100)
                nets.append({"ssid": ssid, "bssid": bssid.upper(),
                              "rssi": rssi, "signal": signal})
            except Exception:
                continue
        return sorted(nets, key=lambda x: -x["signal"])
    except Exception as e:
        print(f"[WARN] nmcli: {e}")
        return []


def scan_iwlist(iface):
    try:
        out = subprocess.check_output(
            ["sudo", "iwlist", iface, "scan"],
            text=True, stderr=subprocess.DEVNULL, timeout=15
        )
        nets = []
        for cell in re.split(r"Cell \d+", out)[1:]:
            try:
                ssid   = re.search(r'ESSID:"(.+?)"', cell)
                bssid  = re.search(r"Address: (.+)", cell)
                signal = re.search(r"Signal level=(-?\d+)", cell)
                if signal:
                    rssi = int(signal.group(1))
                    nets.append({
                        "ssid":   ssid.group(1) if ssid else "(Hidden)",
                        "bssid":  bssid.group(1).strip().upper() if bssid else "??",
                        "rssi":   rssi,
                        "signal": max(0, rssi + 100),
                    })
            except Exception:
                continue
        return sorted(nets, key=lambda x: -x["signal"])
    except Exception as e:
        print(f"[WARN] iwlist: {e}")
        return []


class WifiSampler:
    def __init__(self):
        self.iface = get_iface()
        self.locked_networks = []
        self.scanner = self._detect_scanner()

    def _detect_scanner(self):
        print("[INFO] Testing nmcli…")
        if scan_nmcli():
            print("[OK] nmcli works")
            return "nmcli"
        print("[INFO] Trying iwlist…")
        if scan_iwlist(self.iface):
            print("[OK] iwlist works")
            return "iwlist"
        print("[WARN] No scanner worked — try: sudo python rf_motion.py")
        return "none"

    def scan(self):
        if self.scanner == "nmcli":  return scan_nmcli()
        if self.scanner == "iwlist": return scan_iwlist(self.iface)
        return []

    def get_snapshot(self):
        nets = self.scan()
        ssid_map = {n["bssid"]: n["ssid"] for n in nets}
        if not self.locked_networks and nets:
            self.locked_networks = [n["bssid"] for n in nets[:MAX_NETWORKS]]
            print(f"[LOCK] {[n['ssid'] for n in nets[:MAX_NETWORKS]]}")
        net_map = {n["bssid"]: n["rssi"] for n in nets}
        snapshot = {b: round(net_map[b] + random.gauss(0, 0.5), 2)
                    for b in self.locked_networks if b in net_map}
        return snapshot, ssid_map


# ── Motion detector ───────────────────────────────────────────────────────────

class MotionDetector:
    def __init__(self):
        self.histories = {}
        self.baseline_var = {}
        self.calibrated = self.calibrating = False
        self.calib_start = None
        self.calib_buf = {}
        self.motion_score = 0.0
        self.motion_active = False
        self.last_motion_time = 0
        self.threshold = MOTION_THRESHOLD
        self.event_log = deque(maxlen=20)

    def start_calibration(self):
        self.calibrating = True
        self.calibrated = False
        self.calib_start = time.time()
        self.calib_buf = {}
        self.baseline_var = {}
        self._log("CALIBRATION STARTED — keep area clear!")

    def update(self, snapshot):
        now = time.time()
        for bssid, rssi in snapshot.items():
            self.histories.setdefault(bssid, deque(maxlen=HISTORY_LEN)).append(rssi)
            if self.calibrating:
                self.calib_buf.setdefault(bssid, []).append(rssi)

        if self.calibrating and (now - self.calib_start) >= CALIBRATION_SECS:
            self._finish_cal()

        net_scores = {}
        total, count = 0.0, 0
        for bssid, hist in self.histories.items():
            if len(hist) < 4: continue
            recent = list(hist)[-15:]
            mean = sum(recent) / len(recent)
            var  = sum((x-mean)**2 for x in recent) / len(recent)
            base = self.baseline_var.get(bssid, MOTION_THRESHOLD * 0.7)
            sc   = max(0, var - base)
            net_scores[bssid] = {"variance": round(var,2), "baseline": round(base,2),
                                  "score": round(sc,2), "history": list(hist)}
            total += sc; count += 1

        self.motion_score = round(total / max(count,1), 2)
        if self.calibrated and self.motion_score > self.threshold:
            self.motion_active = True
            self.last_motion_time = now
            self._log("⚠ MOTION DETECTED")
        elif now - self.last_motion_time > MOTION_HOLD_SECS:
            self.motion_active = False

        pct = min(100, int((now-(self.calib_start or now))/CALIBRATION_SECS*100)) if self.calibrating else 100
        return {"motion": self.motion_active, "score": self.motion_score,
                "threshold": self.threshold, "calibrated": self.calibrated,
                "calibrating": self.calibrating, "calib_pct": pct,
                "networks": net_scores}

    def _finish_cal(self):
        for b, vals in self.calib_buf.items():
            if len(vals) >= 3:
                m = sum(vals)/len(vals)
                self.baseline_var[b] = sum((x-m)**2 for x in vals)/len(vals) + 0.3
        self.calibrated = True; self.calibrating = False
        self.threshold = max(MOTION_THRESHOLD,
                             max(self.baseline_var.values(), default=MOTION_THRESHOLD)*2.5)
        self._log(f"CALIBRATION COMPLETE — threshold={self.threshold:.2f}")

    def _log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.event_log.appendleft(f"[{ts}] {msg}")
        print(f"[{ts}] {msg}")


# ── GUI ───────────────────────────────────────────────────────────────────────

class App(tk.Tk):
    GH = 100

    def __init__(self):
        super().__init__()
        self.title("RF·SIGHT — Linux WiFi Motion Detector")
        self.configure(bg=BG)
        self.minsize(680, 520)
        self.sampler  = WifiSampler()
        self.detector = MotionDetector()
        self.ssid_map = {}
        self.status   = {}
        self.running  = True
        self.flash    = 0
        self.rows     = {}
        self._build()
        self.detector.start_calibration()
        threading.Thread(target=self._loop, daemon=True).start()
        self._refresh()

    def _build(self):
        h = tk.Frame(self, bg=BG)
        h.pack(fill="x", padx=14, pady=(12,4))
        tk.Label(h, text="RF·SIGHT", font=(MONO,22,"bold"), fg=GREEN, bg=BG).pack(side="left")
        tk.Label(h, text="  Linux WiFi Motion Detector", font=(MONO,9), fg=DIM, bg=BG).pack(side="left", pady=(7,0))
        self.clk = tk.Label(h, text="", font=(MONO,13,"bold"), fg=GREEN, bg=BG)
        self.clk.pack(side="right")
        self._tick()

        mr = tk.Frame(self, bg=BG)
        mr.pack(fill="x", padx=14, pady=4)
        self.dial = tk.Canvas(mr, width=70, height=70, bg=BG, highlightthickness=0)
        self.dial.pack(side="left", padx=(0,12))
        inf = tk.Frame(mr, bg=BG)
        inf.pack(side="left", fill="both", expand=True)
        self.stlbl = tk.Label(inf, text="STARTING…", font=(MONO,18,"bold"), fg=DIM, bg=BG)
        self.stlbl.pack(anchor="w")
        self.sclbl = tk.Label(inf, text="Score: —", font=(MONO,10), fg=DIM, bg=BG)
        self.sclbl.pack(anchor="w")
        self.thlbl = tk.Label(inf, text="Threshold: —", font=(MONO,9), fg=DIM, bg=BG)
        self.thlbl.pack(anchor="w")
        bf = tk.Frame(mr, bg=BG)
        bf.pack(side="right")
        self._btn(bf,"↺ RECALIBRATE", lambda: self.detector.start_calibration()).pack(pady=2,fill="x")
        self._btn(bf,"⊕ RESCAN NETS", self._rescan).pack(pady=2,fill="x")

        cr = tk.Frame(self, bg=BG)
        cr.pack(fill="x", padx=14, pady=(0,4))
        tk.Label(cr, text="CALIBRATION:", font=(MONO,8), fg=DIM, bg=BG).pack(side="left")
        tr = tk.Frame(cr, bg="#001a0a", height=7, highlightthickness=1, highlightbackground=BORDER)
        tr.pack(side="left", fill="x", expand=True, padx=6)
        self.cfill = tk.Frame(tr, bg=GREEN, height=7)
        self.cfill.place(x=0, y=0, relheight=1, relwidth=0)
        self.cpct = tk.Label(cr, text="0%", font=(MONO,8), fg=DIM, bg=BG)
        self.cpct.pack(side="left")

        tk.Frame(self, height=1, bg=BORDER).pack(fill="x", padx=14, pady=4)
        tk.Label(self, text="SIGNAL HISTORY PER NETWORK", font=(MONO,8), fg=DIM, bg=BG).pack(anchor="w", padx=14)
        self.gf = tk.Frame(self, bg=BG)
        self.gf.pack(fill="both", expand=True, padx=14)
        tk.Frame(self, height=1, bg=BORDER).pack(fill="x", padx=14, pady=4)
        tk.Label(self, text="EVENT LOG", font=(MONO,8), fg=DIM, bg=BG).pack(anchor="w", padx=14)
        self.log = tk.Text(self, height=4, font=(MONO,9), fg=DIM, bg=DARK,
                            relief="flat", bd=0, highlightthickness=1,
                            highlightbackground=BORDER, state="disabled")
        self.log.pack(fill="x", padx=14, pady=(0,10))

    def _btn(self, p, t, c):
        return tk.Button(p, text=t, command=c, font=(MONO,8), fg=GREEN,
                         bg="#001a0a", activebackground="#003a1a",
                         activeforeground=GREEN, relief="flat",
                         padx=8, pady=3, cursor="hand2")

    def _loop(self):
        while self.running:
            try:
                snap, sm = self.sampler.get_snapshot()
                self.ssid_map.update(sm)
                if snap:
                    self.status = self.detector.update(snap)
                elif not self.sampler.locked_networks:
                    self.sampler.locked_networks = []
            except Exception as e:
                print(f"[ERR] {e}")
            time.sleep(SAMPLE_INTERVAL)

    def _refresh(self):
        if not self.status:
            self.after(400, self._refresh)
            return
        s = self.status
        motion = s.get("motion", False)
        score  = s.get("score", 0)
        thresh = s.get("threshold", MOTION_THRESHOLD)
        caling = s.get("calibrating", False)
        caled  = s.get("calibrated", False)
        cpct   = s.get("calib_pct", 0)
        nets   = s.get("networks", {})

        # Calibration bar — always snap to 100% when done (fixes stuck-at-97% bug)
        if caling:
            self.cfill.place(relwidth=cpct / 100)
            self.cpct.config(text=f"{cpct}%")
            col, txt = YELLOW, f"CALIBRATING… {cpct}%"
        elif not caled:
            col, txt = DIM, "WAITING FOR DATA…"
        elif motion:
            self.cfill.place(relwidth=1.0)
            self.cpct.config(text="100%")
            self.flash = (self.flash + 1) % 4
            col = RED if self.flash < 2 else "#ff8866"
            txt = "⚠  MOTION DETECTED"
        else:
            self.cfill.place(relwidth=1.0)
            self.cpct.config(text="100%")
            col, txt = GREEN, "● CLEAR"

        self.stlbl.config(text=txt, fg=col)
        pct = min(1.0, score/max(thresh,0.01))
        self.sclbl.config(text=f"Score: {score:.2f}  [{'█'*int(pct*18)}{'░'*(18-int(pct*18))}]",
                           fg=col if motion else DIM)
        self.thlbl.config(text=f"Threshold: {thresh:.2f}  ({'calibrated' if caled else 'default'})", fg=DIM)

        # Dial
        d = self.dial; d.delete("all")
        cx=cy=35; r=30
        d.create_oval(cx-r,cy-r,cx+r,cy+r, outline=BORDER, width=2)
        dc = YELLOW if caling else (RED if motion else GREEN)
        ext = min(1.0, score/max(thresh,0.01))*359
        if ext>0: d.create_arc(cx-r,cy-r,cx+r,cy+r, start=90, extent=-ext, outline=dc, width=3, style="arc")
        d.create_oval(cx-7,cy-7,cx+7,cy+7, fill=dc, outline="")

        # Graphs
        for bssid in list(self.rows):
            if bssid not in nets:
                self.rows[bssid]["frame"].destroy(); del self.rows[bssid]

        for bssid, data in nets.items():
            hist = data["history"]; var = data["variance"]; sc = data["score"]
            ssid = self.ssid_map.get(bssid, bssid[:17])
            mv   = sc > 0.4; lc = RED if mv else GREEN

            if bssid not in self.rows:
                fr = tk.Frame(self.gf, bg=BG); fr.pack(fill="x", pady=2)
                lb = tk.Label(fr, font=(MONO,8), bg=BG, fg=DIM, width=20, anchor="w", justify="left")
                lb.pack(side="left")
                cv = tk.Canvas(fr, height=self.GH, bg=DARK,
                                highlightthickness=1, highlightbackground=BORDER)
                cv.pack(side="left", fill="x", expand=True)
                self.rows[bssid] = {"frame":fr,"canvas":cv,"label":lb}

            row = self.rows[bssid]
            row["label"].config(text=f"{ssid[:16]}\n{bssid[:17]}\nVar:{var:.2f} Sc:{sc:.2f}", fg=lc)
            cv = row["canvas"]; W=cv.winfo_width() or 400; H=self.GH
            cv.delete("all")
            if len(hist)<2:
                cv.create_text(W//2,H//2,text="Collecting…",fill=DIM,font=(MONO,9)); continue
            mn=min(hist)-2; mx=max(hist)+2; rng=max(mx-mn,4)
            ty=lambda v: H-int((v-mn)/rng*(H-10))-5
            tx=lambda i: int(i/(len(hist)-1)*(W-4))+2
            for db in range(int(mn),int(mx)+1,5):
                y=ty(db); cv.create_line(0,y,W,y,fill="#00220d")
                cv.create_text(4,y-1,text=str(db),fill="#003a1a",font=(MONO,7),anchor="w")
            pts=[]
            for i,v in enumerate(hist): pts+=[tx(i),ty(v)]
            if len(pts)>=4: cv.create_line(pts,fill=lc,width=2,smooth=True)
            for i in range(max(0,len(hist)-3),len(hist)):
                x,y=tx(i),ty(hist[i]); cv.create_oval(x-3,y-3,x+3,y+3,fill=lc,outline="")
            vb=int(min(var/15*H,H))
            cv.create_rectangle(W-8,H-vb,W,H,fill=lc,outline="")
            if mv: cv.create_text(W//2,12,text="⚠ DISTURBANCE",fill=RED,font=(MONO,8,"bold"))

        # Log
        self.log.config(state="normal"); self.log.delete("1.0","end")
        for line in self.detector.event_log: self.log.insert("end", line+"\n")
        self.log.config(state="disabled")
        self.after(500, self._refresh)

    def _tick(self):
        self.clk.config(text=datetime.now().strftime("%H:%M:%S"))
        self.after(1000, self._tick)

    def _rescan(self):
        self.sampler.locked_networks = []
        print("[INFO] Rescanning…")

    def destroy(self):
        self.running = False; super().destroy()


if __name__ == "__main__":
    print("="*55)
    print("  RF·SIGHT — WiFi Motion Detector (Linux)")
    print("="*55)
    print()
    print("[TIP] If no networks appear, try: sudo python rf_motion.py")
    print("[TIP] Keep still for 10 seconds during calibration")
    print("[TIP] Walk between your WN722N and the nearest router")
    print()
    App().mainloop()
