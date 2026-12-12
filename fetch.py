import json
import math
import os
from datetime import datetime, timezone, timedelta

import requests

TZ = timezone(timedelta(hours=7))  # เวลาไทย
now = datetime.now(TZ)
today = now.strftime("%Y-%m-%d")
hour_key = now.strftime("%Y-%m-%dT%H")
prev_hour_key = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H")
today_key = now.strftime("%Y-%m-%d")


def env(name):
    return os.environ.get(name, "").strip()


def num(x):
    try:
        return float(x)
    except Exception:
        return None


def send_line(text):
    r = requests.post(
        "https://api.line.me/v2/bot/message/push",
        headers={"Authorization": "Bearer " + env("LINE_TOKEN")},
        json={"to": env("LINE_USER_ID"), "messages": [{"type": "text", "text": text}]},
        timeout=30,
    )
    print("LINE:", r.status_code, r.text)
    return r.status_code == 200


with open("config.json", encoding="utf-8") as f:
    cfg = json.load(f)

try:
    with open("data.json", encoding="utf-8") as f:
        old = json.load(f)
except Exception:
    old = {}

try:
    with open("history.json", encoding="utf-8") as f:
        history = json.load(f)
except Exception:
    history = []

SITES = cfg.get("sites") or [
    {
        "id": "main",
        "name": cfg.get("garden_name", "สวน"),
        "latitude": cfg["latitude"],
        "longitude": cfg["longitude"],
        "mac_secret": "ECOWITT_MAC",
    }
]
MODELS = cfg.get("models", ["ecmwf_ifs025", "gfs_seamless", "icon_seamless", "jma_seamless"])
RAIN_MIN = cfg.get("rain_min_mm", 0.2)   # ต่ำกว่านี้ถือว่า "ไม่มีฝน"
LOW_PROB = cfg.get("low_prob", 30)       # โมเดลบอกต่ำกว่านี้ถือว่า "บอกว่าไม่ตก"

old_states = old.get("state") or {}
if "hour" in old_states:  # ข้อมูลรุ่นเก่า (มีที่ตั้งเดียว)
    old_states = {SITES[0]["id"]: old_states}

alerts = []
new_states = {}
debug = {}


# ---------- Ecowitt ----------
def ecowitt_request(mac, call_back):
    r = requests.get(
        "https://api.ecowitt.net/api/v3/device/real_time",
        params={
            "application_key": env("ECOWITT_APP_KEY"),
            "api_key": env("ECOWITT_API_KEY"),
            "mac": mac,
            "call_back": call_back,
            "temp_unitid": 1,       # องศาเซลเซียส
            "rainfall_unitid": 12,  # มิลลิเมตร
        },
        timeout=30,
    )
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(j.get("msg"))
    return j["data"]


def read_ecowitt(site, channels):
    mac = env(site["mac_secret"])
    if not mac:
        raise RuntimeError(f"ไม่พบ Secret {site['mac_secret']}")
    try:
        return ecowitt_request(mac, "all")
    except Exception as e:
        print("Ecowitt call_back=all failed, falling back:", e)
    cats = ["outdoor", "indoor", "rainfall", "rainfall_piezo"] + [f"soil_ch{c}" for c in channels]
    return ecowitt_request(mac, ",".join(cats))


def val(d, *path):
    x = d
    for k in path:
        if not isinstance(x, dict) or k not in x:
            return None
        x = x[k]
    return num(x)


def read_soil(d, ch):
    """อ่านเซ็นเซอร์ดิน 1 ช่อง: ความชื้น และ (ถ้ามี) EC / อุณหภูมิดิน"""
    out = {"channel": ch, "moisture": None, "ec": None, "temp": None}
    node = d.get(f"soil_ch{ch}")
    if not isinstance(node, dict):
        return out

    def pick(pred):
        for k, v in node.items():
            if not pred(k.lower()):
                continue
            x = v.get("value") if isinstance(v, dict) else v
            n = num(x)
            if n is not None:
                return n, (v.get("unit") if isinstance(v, dict) else None)
        return None, None

    out["moisture"], _ = pick(lambda k: k in ("soilmoisture", "moisture") or "moist" in k)
    ec, unit = pick(lambda k: k in ("ec", "soil_ec", "soilec") or "conduct" in k or k.endswith("_ec") or k.startswith("ec"))
    if ec is not None and unit and unit.lower().startswith("ms"):
        ec *= 1000  # mS/cm -> µS/cm
    out["ec"] = ec
    out["temp"], _ = pick(lambda k: "temp" in k)
    return out


# ---------- พยากรณ์ Open-Meteo (หลายโมเดล เฉลี่ยกัน) ----------
def read_forecast(site):
    res = {"rain": None, "rain_day": None, "rain_models": {}, "hour_prob": None, "hour_probs": {}, "hour_mm_fc": None}
    try:
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": site["latitude"],
                "longitude": site["longitude"],
                "hourly": "precipitation_probability,precipitation",
                "models": ",".join(MODELS),
                "timezone": "Asia/Bangkok",
                "forecast_days": 1,
            },
            timeout=30,
        )
        w = r.json()
        times = w["hourly"]["time"]
        start = now.strftime("%Y-%m-%dT%H:00")
        cur = times.index(start) if start in times else None
        day_vals, mm_vals = {}, []
        for m in MODELS:
            series = w["hourly"].get(f"precipitation_probability_{m}")
            if not series:
                continue
            valid = [(t, p) for t, p in zip(times, series) if p is not None]
            left = [p for t, p in valid if t >= start]
            if valid:
                day_vals[m] = max(p for t, p in valid)
            if left:
                res["rain_models"][m] = max(left)
            if cur is not None and series[cur] is not None:
                res["hour_probs"][m] = series[cur]
            mm_series = w["hourly"].get(f"precipitation_{m}")
            if mm_series and cur is not None and mm_series[cur] is not None:
                mm_vals.append(mm_series[cur])
        if res["rain_models"]:
            res["rain"] = round(sum(res["rain_models"].values()) / len(res["rain_models"]))
        if day_vals:
            res["rain_day"] = round(sum(day_vals.values()) / len(day_vals))
        if res["hour_probs"]:
            res["hour_prob"] = round(sum(res["hour_probs"].values()) / len(res["hour_probs"]))
        if mm_vals:
            res["hour_mm_fc"] = round(sum(mm_vals) / len(mm_vals), 1)
        print(site["id"], "models used:", res["rain_models"])
    except Exception as e:
        print(site["id"], "Open-Meteo error:", e)
    return res


# ---------- เทียบฝนจริงกับที่โมเดลบอก (ต่อที่ตั้ง) ----------
def compare_rain(site, gauge, fc):
    state = dict(old_states.get(site["id"]) or {})
    hour_mm = None
    if gauge:
        daily = gauge["daily"]

        last_daily = state.get("last_daily")

        def since(start_daily):
            if start_daily is None:
                return None
            if daily >= start_daily:
                return round(daily - start_daily, 1)
            # ตัวนับรายวันรีเซ็ตตอนเที่ยงคืน: รวมฝนก่อนเที่ยงคืน (ค่าล่าสุดที่เห็น) + ฝนหลังเที่ยงคืน
            before = max((last_daily or start_daily) - start_daily, 0)
            return round(before + daily, 1)

        def rain_alert(st, hh_label, mm, p_fc, fc_mm, late=False):
            head = f"🌧 {site['name']}: ฝนตกในแปลง {hh_label} {mm:.1f} มม. (วันนี้ {daily:.1f} มม.)"
            if p_fc is None:
                kind, tag = "info", "ไม่มีพยากรณ์ชั่วโมงนั้นเทียบ"
            elif p_fc < LOW_PROB:
                kind, tag = "miss", f"⚠️ โมเดลพลาด: บอกโอกาสฝนแค่ {p_fc:.0f}%"
            else:
                kind, tag = "match", f"✅ ตรงกับโมเดล: บอกโอกาสฝน {p_fc:.0f}%"
            if fc_mm is not None:
                tag += f" (คาดฝน ~{fc_mm:.1f} มม.)"
            alerts.append(head + "\n" + tag)
            st["last_note"] = {
                "time": now.isoformat(timespec="minutes"),
                "kind": kind,
                "text": site["name"] + ": " + tag.replace("⚠️ ", "").replace("✅ ", ""),
            }

        # ขึ้นวันใหม่: เก็บยอดฝนของเมื่อวานไว้สรุป
        if state.get("last_date") and state["last_date"] != today_key and last_daily is not None:
            state["yesterday"] = {
                "date": state["last_date"],
                "mm": last_daily,
                "model_prob": state.get("last_rain_day"),
            }

        if state.get("hour") != hour_key:  # เริ่มชั่วโมงใหม่: สรุปชั่วโมงที่แล้ว
            if state.get("hour") and state.get("daily_start") is not None:
                actual_any = since(state["daily_start"])
                if actual_any >= RAIN_MIN and not state.get("alerted"):
                    label = f"ระหว่าง {state.get('last_time') or state['hour'][-2:] + ':00'}-{now.strftime('%H:%M')} น."
                    rain_alert(state, label, actual_any, state.get("prob"), state.get("mm_fc"), late=True)
            if state.get("hour") == prev_hour_key and state.get("daily_start") is not None:
                actual = since(state["daily_start"])
                history.append(
                    {
                        "site": site["id"],
                        "hour": state["hour"],
                        "prob": state.get("prob"),
                        "models": state.get("models"),
                        "mm_fc": state.get("mm_fc"),
                        "mm": actual,
                    }
                )
                p0 = state.get("prob")
                if p0 is not None and p0 >= cfg["rain_threshold"] and actual < RAIN_MIN:
                    last = state.get("last_false_alarm")
                    if not last or (now - datetime.fromisoformat(last)).total_seconds() > 3 * 3600:
                        hh = int(state["hour"][-2:])
                        msg = (
                            f"☀️ {site['name']}: โมเดลบอกฝน {p0:.0f}% ช่วง {hh:02d}:00-{(hh + 1) % 24:02d}:00 "
                            f"แต่ในแปลงไม่พบฝน (วัดได้ {actual:.1f} มม.)"
                        )
                        alerts.append(msg)
                        state["last_false_alarm"] = now.isoformat(timespec="minutes")
                        state["last_note"] = {"time": now.isoformat(timespec="minutes"), "kind": "false_alarm", "text": msg}
            state.update(
                {
                    "hour": hour_key,
                    "daily_start": daily,
                    "prob": fc["hour_prob"],
                    "models": fc["hour_probs"],
                    "mm_fc": fc["hour_mm_fc"],
                    "alerted": False,
                }
            )

        hour_mm = since(state.get("daily_start"))
        raining = gauge["rate"] > 0 or (hour_mm is not None and hour_mm >= RAIN_MIN)
        if raining and not state.get("alerted"):
            rain_alert(state, "ชั่วโมงนี้", hour_mm or 0, state.get("prob"), state.get("mm_fc"))
            state["alerted"] = True
        state["last_daily"] = daily
        state["last_time"] = now.strftime("%H:%M")
        state["last_date"] = today_key
        if fc.get("rain_day") is not None:
            state["last_rain_day"] = fc["rain_day"]
    new_states[site["id"]] = state
    return hour_mm


# ---------- เตือนเมื่อ VPD สูงเกินเกณฑ์ ----------
def check_vpd_alert(site, S):
    th = cfg.get("vpd_alert_above")
    st = new_states.setdefault(site["id"], dict(old_states.get(site["id"]) or {}))
    va = dict(st.get("vpd_alert") or {})
    vpd = S["vpd"]
    if th is None or vpd is None:
        return
    S["vpd_alert"] = vpd > th
    repeat = cfg.get("vpd_alert_repeat_hours", 2)
    if vpd > th:
        last = va.get("last")
        due = (not va.get("active")) or (
            last and (now - datetime.fromisoformat(last)).total_seconds() > repeat * 3600
        )
        if due:
            msg = (
                f"🔥 {site['name']}: VPD {vpd:.2f} kPa เกิน {th} "
                f"(อุณหภูมิ {S['temp']:.1f}°C ความชื้นอากาศ {S['humidity']:.0f}%)\n"
                f"ระดับ: {S['vpd_level'] or 'สูง'} {cfg.get('vpd_alert_advice', '')}".rstrip()
            )
            if S["th_source"] == "indoor":
                msg += "\n(ค่าจาก gateway ในอาคาร อาจไม่ตรงกับในสวน)"
            alerts.append(msg)
            va = {"active": True, "last": now.isoformat(timespec="minutes")}
        else:
            va["active"] = True
    elif vpd <= th - 0.2:  # ลงต่ำกว่าเกณฑ์พอสมควรจึงถือว่ากลับปกติ กันเตือนซ้ำรัว
        va = {"active": False, "last": va.get("last")}
    st["vpd_alert"] = va


# ---------- ประมวลผลแต่ละที่ตั้ง ----------
def plot_channels(p):
    return p.get("channels") or [p["channel"]]


def plot_site(p):
    return p.get("site") or SITES[0]["id"]


site_data = {}
soil_by_site = {}
for site in SITES:
    channels = sorted({c for p in cfg["plots"] if plot_site(p) == site["id"] for c in plot_channels(p)})
    S = {
        "id": site["id"],
        "name": site["name"],
        "latitude": site["latitude"],
        "longitude": site["longitude"],
        "error": None,
        "temp": None,
        "humidity": None,
        "th_source": None,
        "rain_gauge": None,
        "vpd_alert": False,
    }
    soils = {}
    gauge = None
    try:
        d = read_ecowitt(site, channels)
        for c in channels:
            soils[c] = read_soil(d, c)
        S["temp"] = val(d, "outdoor", "temperature", "value")
        S["humidity"] = val(d, "outdoor", "humidity", "value")
        S["th_source"] = "outdoor"
        if S["temp"] is None or S["humidity"] is None:  # ไม่มีเซ็นเซอร์นอกบ้าน ใช้ในตัว gateway
            S["temp"] = val(d, "indoor", "temperature", "value")
            S["humidity"] = val(d, "indoor", "humidity", "value")
            S["th_source"] = "indoor"
        for key in ("rainfall", "rainfall_piezo"):
            dv = val(d, key, "daily", "value")
            if dv is not None:
                gauge = {"source": key, "daily": dv, "rate": val(d, key, "rain_rate", "value") or 0.0}
                break
        # เก็บข้อมูลดิบฝั่งดินไว้ตรวจสอบชื่อช่อง (ไม่มีรหัสลับ)
        debug[site["id"]] = {
            "keys": sorted(d.keys()),
            "soil": {k: v for k, v in d.items() if "soil" in k.lower()},
        }
    except Exception as e:
        S["error"] = str(e)[:120]
        print(site["id"], "Ecowitt error:", e)

    fc = read_forecast(site)
    S.update({k: fc[k] for k in ("rain", "rain_day", "rain_models", "hour_prob")})

    # VPD
    vpd = None
    if S["temp"] is not None and S["humidity"] is not None:
        svp = 0.6108 * math.exp(17.27 * S["temp"] / (S["temp"] + 237.3))  # kPa
        vpd = round(svp * (1 - S["humidity"] / 100), 2)
    level = None
    if vpd is not None:
        for lv in cfg.get("vpd_levels", []):
            if lv.get("max") is None or vpd <= lv["max"]:
                level = lv
                break
    S.update(
        {
            "vpd": vpd,
            "vpd_level": level["label"] if level else None,
            "vpd_tone": level.get("tone") if level else None,
        }
    )

    hour_mm = compare_rain(site, gauge, fc)
    check_vpd_alert(site, S)
    if gauge:
        S["rain_gauge"] = {**gauge, "hour_mm": hour_mm}
    site_data[site["id"]] = S
    soil_by_site[site["id"]] = soils


# ---------- ตัดสินใจรดน้ำ ----------
def decide(s, p, rain):
    rainy = rain is not None and rain >= cfg["rain_threshold"]
    if s is None:
        return "unknown", "ไม่มีข้อมูลดิน"
    if s >= p["skip_above"]:
        return "skip", "ดินชื้นพอ ไม่ต้องรดน้ำ"
    if s < p["water_below"]:
        if rainy:
            return "wait", "ดินแห้ง แต่ฝนมีโอกาสสูง รอฝนก่อน"
        return "water", "ควรรดน้ำ"
    if rainy:
        return "skip", "ฝนมีโอกาสสูง ไม่ต้องรดน้ำ"
    return "ok", "ยังไม่ต้องรดน้ำ"


plots = []
for p in cfg["plots"]:
    sid = plot_site(p)
    sensors = [soil_by_site[sid].get(c) or {"channel": c, "moisture": None, "ec": None, "temp": None} for c in plot_channels(p)]
    vals = [s["moisture"] for s in sensors if s["moisture"] is not None]
    mode = p.get("moisture_mode", "average")
    if not vals:
        soil = None
    elif mode == "min":  # แห้งตัวไหนก็ถือว่าแห้ง
        soil = min(vals)
    else:
        soil = round(sum(vals) / len(vals), 1)
    ec = next((s["ec"] for s in sensors if s["ec"] is not None), None)
    soil_temp = next((s["temp"] for s in sensors if s["temp"] is not None), None)
    status, text = decide(soil, p, site_data[sid]["rain"])
    plots.append(
        {
            "name": p["name"],
            "site": sid,
            "soil": soil,
            "sensors": [{"channel": s["channel"], "moisture": s["moisture"]} for s in sensors],
            "ec": ec,
            "ec_unit": "µS/cm",
            "soil_temp": soil_temp,
            "water_below": p["water_below"],
            "skip_above": p["skip_above"],
            "status": status,
            "text": text,
        }
    )

history = history[-4000:]  # เก็บย้อนหลังประมาณ 3 เดือน

data = {
    "garden_name": cfg["garden_name"],
    "updated_at": now.isoformat(timespec="minutes"),
    "rain_threshold": cfg["rain_threshold"],
    "sites": list(site_data.values()),
    "plots": plots,
    "state": new_states,
    "debug": debug,
}

# ---------- ส่ง LINE ----------
ICON = {"skip": "✅", "ok": "✅", "wait": "⏳", "water": "💧", "unknown": "❓"}


def build_message():
    lines = [f"{cfg['garden_name']} {now.strftime('%H:%M')}"]
    for S in site_data.values():
        lines.append("")
        lines.append(f"📍 {S['name']}")
        if S["error"]:
            lines.append(f"⚠️ อ่านข้อมูลจาก Ecowitt ไม่ได้ ({S['error']})")
        if S["rain"] is not None:
            lines.append(f"ฝนวันนี้มีโอกาส {S['rain']:.0f}% (เฉลี่ย {len(S['rain_models'])} โมเดล)")
        else:
            lines.append("ดึงพยากรณ์ฝนไม่ได้")
        if S["rain_gauge"]:
            lines.append(f"ฝนที่วัดได้วันนี้ {S['rain_gauge']['daily']:.1f} มม.")
            y = (new_states.get(S["id"], {}).get("yesterday") or {})
            if y.get("date") == (now - timedelta(days=1)).strftime("%Y-%m-%d"):
                mp = y.get("model_prob")
                lines.append(f"เมื่อวานวัดฝนได้ {y['mm']:.1f} มม." + (f" (โมเดลบอกโอกาสฝนสูงสุด {mp:.0f}%)" if mp is not None else ""))
        if S["temp"] is not None:
            lines.append(f"อุณหภูมิ {S['temp']:.1f}°C")
        if S["vpd"] is not None:
            lines.append(f"VPD {S['vpd']:.2f} kPa" + (f" · {S['vpd_level']}" if S["vpd_level"] else ""))
            if S["th_source"] == "indoor":
                lines.append("(อุณหภูมิ/ความชื้นจากตัว gateway ในอาคาร)")
        for pl in [x for x in plots if x["site"] == S["id"]]:
            s = "-" if pl["soil"] is None else f"{pl['soil']:.0f}%"
            extra = ""
            if len(pl["sensors"]) > 1:
                extra = " (" + " / ".join(
                    f"CH{x['channel']} " + ("-" if x["moisture"] is None else f"{x['moisture']:.0f}%") for x in pl["sensors"]
                ) + ")"
            lines.append(f"{ICON[pl['status']]} {pl['name']}: ดิน {s}{extra} → {pl['text']}")
            bits = []
            if pl["ec"] is not None:
                bits.append(f"EC {pl['ec']:.0f} µS/cm")
            if pl["soil_temp"] is not None:
                bits.append(f"อุณหภูมิดิน {pl['soil_temp']:.1f}°C")
            if bits:
                lines.append("   " + " · ".join(bits))
    return "\n".join(lines)


manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
# GitHub สั่งรันตามเวลาไม่ตรงเป๊ะ (ช้าได้เป็นสิบนาทีถึงชั่วโมง) จึงให้ส่งได้ภายใน 90 นาทีหลังเวลาที่ตั้ง
sent = [x for x in (old.get("sent_slots") or []) if x.startswith(today)]
due_slot = None
for h in cfg["alert_hours"]:
    mins = (now.hour - h) * 60 + now.minute
    key = f"{today}-{h}"
    if 0 <= mins <= 90 and key not in sent:
        due_slot = key
data["sent_slots"] = sent

if manual:
    send_line("ทดสอบระบบ\n" + build_message())
elif due_slot:
    if send_line(build_message()):
        data["sent_slots"].append(due_slot)

if alerts:
    send_line("\n\n".join(alerts))

with open("data.json", "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=1)
with open("history.json", "w", encoding="utf-8") as f:
    json.dump(history, f, ensure_ascii=False, separators=(",", ":"))
print("done", data["updated_at"])
