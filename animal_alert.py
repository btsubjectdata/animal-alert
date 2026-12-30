#!/usr/bin/env python3
"""Animal alert (runs as animal-alert.service on a stand-alone Ubuntu mini PC).

Watches one camera and sends a Pushover notification when the animal named in TARGET shows up: "woodpecker"
(the default, for a bird drilling holes in house siding), "bird", "squirrel", "raccoon" ... Stand-alone:
it reads the camera's RTSP stream directly and needs nothing else on the network.

Two stages, so it is cheap and quiet:
  1. MegaDetector (a wildlife detector) looks at a frame or two a second and answers "is there an animal?".
     Runs on the CPU.
  2. Only when an animal is there, it is cropped out and sent to Claude (vision) to answer "is this a <TARGET>? is it
     on the house?". That is a few API calls per visit.
Two matching verdicts inside a short window = alert. Then a cooldown, so one animal hanging around for ten
minutes is one alert, not thirty. Every classified crop and verdict is kept in hits/ for tuning.

Settings: /opt/animal-alert/animal-alert.env   State: /opt/animal-alert/state.json
Secrets (Pushover, Anthropic key, the camera's RTSP token) are never printed or logged.

CLI:  animal_alert.py                    run the service
      animal_alert.py --test-push [p]    send a test notification (priority p, default 0) and exit
      animal_alert.py --snapshot [push]  save one frame (watch area outlined) to snapshot.jpg; "push" also sends it
      animal_alert.py --image FILE       run both stages on one image (jpg/png) and print the verdict
      animal_alert.py --status           print state.json
"""
import base64, io, json, os, re, subprocess, sys, threading, time, uuid, urllib.request, urllib.error
from collections import deque
from datetime import datetime, timezone

D = os.environ.get("ANIMAL_DIR", "/opt/animal-alert")
ENV_FILE = os.environ.get("ANIMAL_ALERT_ENV", f"{D}/animal-alert.env")
# Extra cameras: each runs as its own service (animal-alert@NAME) with ANIMAL_CAMERA=NAME. It reads the main settings
# file first and then cameras/NAME.env on top, so a camera file only holds what differs (SOURCE_URL, ROI, TARGET ...).
CAM = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("ANIMAL_CAMERA", ""))
CAM_ENV = f"{D}/cameras/{CAM}.env" if CAM else ""
HITS = f"{D}/hits/{CAM}" if CAM else f"{D}/hits"
STATE = f"{D}/state-{CAM}.json" if CAM else f"{D}/state.json"
SNAPSHOT = f"{D}/snapshot-{CAM}.jpg" if CAM else f"{D}/snapshot.jpg"

DEFAULTS = {
    "CAMERA_NAME": "",               # shown in alerts, e.g. "Back wall"; extra cameras default to their short name
    "SOURCE_URL": "",                # camera RTSP URL (UniFi Protect: rtsp://<console-ip>:7447/<token>); any ffmpeg input works
    "FRAME_W": "1920",               # frames are scaled to this size before anything else
    "FRAME_H": "1080",
    "ROI": "0,0,1,1",                # watch area as fractions of the frame: left,top,right,bottom
    "FPS": "1",                      # frames per second to look at
    "ACTIVE_HOURS": "",              # e.g. "06:00-21:00" (local time); empty = around the clock. Woodpeckers are daytime birds.
    "DET_MODEL": "MDV6-yolov10-c",   # MegaDetector v6 compact; "MDV6-yolov9-c" is a touch more accurate, slower
    "DET_IMGSZ": "960",              # inference size; 640 is ~2x faster, 1280 finds smaller birds
    "DET_MIN_CONF": "0.2",           # MegaDetector animal confidence to bother classifying
    "DET_MIN_AREA": "0.0005",        # ignore things smaller than this fraction of the watch area (insects)
    "DET_MAX_AREA": "0.2",           # ... and bigger than this fraction (people, dogs, cars); a bird on a wall is small
    "IGNORE_SAME_SPOT": "600",       # after Claude says "nothing there", skip that same spot for this many seconds (0 = off)
    "CLASSIFY_EVERY": "4",           # seconds between Claude calls while an animal stays in frame
    "CLASSIFY_EVERY_CALM": "30",     # ... after a confident "not what we are looking for" (squirrel on the gutter)
    "ALERT_TZ": "America/Chicago",   # time zone for messages, logs and hit file names
    "CLAUDE_MODEL": "claude-haiku-5-5",
    "CONFIRM_MODEL": "claude-sonnet-5-6",   # second opinion before an alert counts; empty = trust the first answer
    "TARGET": "woodpecker",          # what to alert on, in plain words; several separated by commas: "woodpecker, squirrel"
    "TARGET_HINT": "",               # optional extra description to help tell it apart, e.g. "grey squirrel, bushy tail"
    "SCENE": "the outside wall of a house",   # what the camera is looking at, in plain words
    "REQUIRE_ON_HOUSE": "0",         # 1 = only alert when it is touching the house itself (not flying past or in a tree)
    "MIN_CONF": "0.85",              # Claude's confidence that it is the TARGET
    "CLEAR_BELOW": "0.2",            # a verdict this low resets the confirmation count
    "CONFIRMATIONS": "2",            # matching verdicts needed ...
    "CONFIRM_WINDOW": "60",          # ... inside this many seconds
    "COOLDOWN": "600",               # seconds between alerts (10 min)
    "LOCATION_HINT": "",             # e.g. "central Texas" - helps Claude with the likely species
    "PUSHOVER_PRIORITY": "1",        # 1 = high (bypasses quiet hours); 2 = emergency (repeats until acknowledged); 0 = normal
    "PUSHOVER_RETRY": "60",          # emergency only: re-ring every N seconds ...
    "PUSHOVER_EXPIRE": "600",        # ... for up to this long
    "PUSHOVER_SOUND": "pushover",
    "ALERT_URL": "",                 # optional link in the notification (e.g. the camera in UniFi Protect)
    "FEED_DOWN_MIN": "10",           # tell the admin when the camera feed has been gone this many minutes
    "KEEP_HITS_DAYS": "30",
    "DRY_RUN": "0",                  # 1 = everything except sending the alert
}
SECRETS = ("PUSHOVER_TOKEN", "PUSHOVER_USER", "PUSHOVER_ADMIN_USER", "ANTHROPIC_API_KEY")
CFG = {}

def log(*a): print(datetime.now().strftime("%F %T"), *a, flush=True)

def read_env(path, cfg):
    if not path or not os.path.exists(path): return
    with open(path) as fh: lines = fh.readlines()
    for line in lines:
        m = re.match(r'^\s*(?:export\s+)?([A-Z0-9_]+)\s*=\s*(.*?)\s*$', line)
        if m:
            v = m.group(2)
            q = re.match(r'^(["\'])(.*?)\1', v)          # quoted value: take what's inside the quotes
            v = q.group(2) if q else v.split(" #", 1)[0].split("\t#", 1)[0].strip()   # bare value: drop trailing comment
            cfg[m.group(1)] = v

def load_cfg():
    cfg = dict(DEFAULTS)
    read_env(ENV_FILE, cfg)
    if cfg.get("ALERT_ON") and cfg["TARGET"] == DEFAULTS["TARGET"]: cfg["TARGET"] = cfg["ALERT_ON"]   # old name of the setting
    if CAM:
        cfg["SOURCE_URL"] = ""; cfg["ROI"] = DEFAULTS["ROI"]; cfg["CAMERA_NAME"] = CAM   # never inherit another camera's view
        read_env(CAM_ENV, cfg)
    for k in (*DEFAULTS, *SECRETS):  # real environment wins (handy for tests and one-off runs)
        if k in os.environ: cfg[k] = os.environ[k]
    CFG.clear(); CFG.update(cfg)
    os.environ["TZ"] = cfg["ALERT_TZ"]; time.tzset()
    return cfg

def f(k): return float(CFG[k])
def i(k): return int(float(CFG[k]))

def save_json(p, obj, mode=0o644):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as fh: json.dump(obj, fh, indent=1, default=str)
    os.chmod(tmp, mode); os.replace(tmp, p)

def load_json(p, d=None):
    try:
        with open(p) as fh: return json.load(fh)
    except Exception: return d

def safe_url(url):
    """The stream URL with its token/password hidden, for logs."""
    url = re.sub(r"//[^/@]+@", "//[login]@", url)
    return re.sub(r"/[A-Za-z0-9]{12,}", "/[token]", url).split("?")[0]

def in_active_hours(spec, now=None):
    """spec "06:00-21:00" (may wrap past midnight); empty or unreadable = always active."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$", spec or "")
    if not m: return True
    a, b = int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))
    now = now or datetime.now(); t = now.hour * 60 + now.minute
    return a <= t < b if a <= b else (t >= a or t < b)

def roi_pixels(spec, w, h):
    """"left,top,right,bottom" fractions -> pixel box (x1,y1,x2,y2). Anything unusable = the whole frame."""
    try:
        l, t, r, b = [min(1.0, max(0.0, float(v))) for v in spec.split(",")]
        x1, y1, x2, y2 = int(l * w), int(t * h), int(r * w), int(b * h)
        if x2 - x1 >= 32 and y2 - y1 >= 32: return x1, y1, x2, y2
    except Exception: pass
    return 0, 0, w, h

# ---------- frames ----------
class FrameSource:
    """ffmpeg -> raw RGB frames at FPS from any URL (RTSP, HLS, file). A reader thread keeps only the newest
    frame, so a slow detector never backs the camera stream up. Restarts itself if the feed stalls or ends."""
    def __init__(self, url, fps, width=1920, height=1080):
        self.url, self.fps, self.w, self.h = url, fps, width, height
        self.p = None; self.last = 0.0; self.cv = threading.Condition()
        self.latest = None; self.seq = 0; self.seen = 0; self.ended = False

    def start(self):
        self.stop()
        inp = []
        if self.url.startswith("rtsp"): inp = ["-rtsp_transport", "tcp", "-timeout", "10000000"]
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *inp, "-i", self.url,
               "-vf", f"fps={self.fps},scale={self.w}:{self.h}", "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.ended = False
        threading.Thread(target=self._pump, args=(self.p,), daemon=True).start()
        log(f"frame source started: {safe_url(self.url)} at {self.fps} fps")

    def _pump(self, p):
        n = self.w * self.h * 3
        while True:
            buf = b""
            while len(buf) < n:
                try: chunk = p.stdout.read(n - len(buf))
                except Exception: chunk = b""
                if not chunk:
                    with self.cv:
                        if p is self.p: self.ended = True
                        self.cv.notify_all()
                    return
                buf += chunk
            with self.cv:
                if p is not self.p: return
                self.latest = buf; self.seq += 1; self.last = time.time(); self.cv.notify_all()

    def stop(self):
        p, self.p = self.p, None
        if p:
            try: p.kill(); p.wait(timeout=5); p.stdout.close()
            except Exception: pass

    def read(self, timeout=30, retry_wait=5):
        """Newest frame as an HxWx3 array, or None if the feed is down (it has been restarted; call again)."""
        import numpy as np
        if not self.p: self.start()
        with self.cv:
            self.cv.wait_for(lambda: self.seq != self.seen or self.ended, timeout)
            if self.seq != self.seen:
                self.seen = self.seq
                return np.frombuffer(self.latest, dtype=np.uint8).reshape(self.h, self.w, 3)
            why = "ended" if self.ended else f"gave no frame for {timeout} s"
        log(f"frame source {why}; restarting in {retry_wait} s"); self.stop(); time.sleep(retry_wait); self.start()
        return None

# ---------- stage 1: animal detector ----------
MD_WEIGHTS = {  # MegaDetector v6 (Microsoft, MIT licence) - plain Ultralytics YOLO checkpoints
    "MDV6-yolov10-c": "https://zenodo.org/records/15398270/files/MDV6-yolov10-c.pt?download=1",
    "MDV6-yolov9-c": "https://zenodo.org/records/15398270/files/MDV6-yolov9-c.pt?download=1",
    "MDV6-yolov9-e": "https://zenodo.org/records/15398270/files/MDV6-yolov9-e-1280.pt?download=1",
}

def weights_path(version):
    d = os.environ.get("MODELS_DIR", f"{D}/models"); os.makedirs(d, exist_ok=True)
    p = f"{d}/{version}.pt"
    if not os.path.exists(p):
        url = MD_WEIGHTS[version]; log(f"downloading {version} weights")
        tmp = p + ".part"
        with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as fh:
            while True:
                chunk = r.read(1 << 20)
                if not chunk: break
                fh.write(chunk)
        os.replace(tmp, p)
    return p

class Detector:
    """MegaDetector v6 via Ultralytics. Returns [(x1,y1,x2,y2,conf), ...] for every class it finds (animal,
    person, vehicle): on real photos it often labels a clinging woodpecker "person" or "vehicle", so the class
    is ignored and Claude decides what the thing is. DET_MAX_AREA keeps actual people and cars out."""
    def __init__(self, version, imgsz=960):
        self.version, self.imgsz, self.m, self.lock = version, imgsz, None, None

    def load(self):
        import torch
        torch.set_num_threads(max(1, (os.cpu_count() or 4) - 1))
        from ultralytics import YOLO
        self.m = YOLO(weights_path(self.version))
        log(f"MegaDetector loaded ({self.version}, cpu, imgsz {self.imgsz}, {torch.get_num_threads()} threads)")

    def animals(self, frame):
        if self.m is None: self.load()
        # Each camera is its own process with its own copy of the model. Two models computing at the same moment
        # fight over the CPU cores and both crawl (measured: 0.08 s alone, ~1 s each together), so they take turns:
        # a file lock lets one camera at a time use the detector, which takes about a tenth of a second.
        import fcntl
        if self.lock is None:
            try: self.lock = open(f"{D}/detector.lock", "a")
            except Exception: self.lock = False
        if self.lock: fcntl.flock(self.lock, fcntl.LOCK_EX)
        try:
            # Ultralytics treats numpy input as BGR (OpenCV convention); our frames are RGB.
            r = self.m.predict(frame[:, :, ::-1], imgsz=self.imgsz, conf=0.1, device="cpu", verbose=False)[0]
        finally:
            if self.lock: fcntl.flock(self.lock, fcntl.LOCK_UN)
        out = []
        if r.boxes is None or len(r.boxes) == 0: return out
        xyxy, conf = r.boxes.xyxy.tolist(), r.boxes.conf.tolist()
        for k in range(len(xyxy)):
            out.append((*[float(v) for v in xyxy[k]], float(conf[k])))
        return out

def crop_jpeg(frame, box, pad=0.6, min_side=384, max_side=768, quality=88):
    """JPEG bytes of the animal with some wall around it. Small birds are enlarged so Claude has pixels to look at."""
    from PIL import Image
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = box[:4]; bw, bh = x2 - x1, y2 - y1
    x1 = max(0, int(x1 - bw * pad)); y1 = max(0, int(y1 - bh * pad))
    x2 = min(w, int(x2 + bw * pad)); y2 = min(h, int(y2 + bh * pad))
    im = Image.fromarray(frame[y1:y2, x1:x2])
    if max(im.size) < min_side:
        k = min_side / max(im.size); im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    im.thumbnail((max_side, max_side))
    b = io.BytesIO(); im.save(b, "JPEG", quality=quality); return b.getvalue()

def alert_jpeg(frame, box, quality=82):
    """The notification picture: the watch area with a yellow box around the animal and an enlarged inset of it."""
    from PIL import Image, ImageDraw
    im = Image.fromarray(frame).convert("RGB"); d = ImageDraw.Draw(im); w, h = im.size
    x1, y1, x2, y2 = [int(v) for v in box[:4]]
    for k in range(4): d.rectangle([x1 - k, y1 - k, x2 + k, y2 + k], outline=(255, 210, 0))
    bw, bh = x2 - x1, y2 - y1
    if bw > 0 and bh > 0:
        pad = int(max(bw, bh) * 0.4)
        crop = im.crop((max(0, x1 - pad), max(0, y1 - pad), min(w, x2 + pad), min(h, y2 + pad)))
        side = int(min(w, h) * 0.45); k = min(side / crop.width, side / crop.height)
        crop = crop.resize((max(1, int(crop.width * k)), max(1, int(crop.height * k))), Image.LANCZOS)
        # put the inset in whichever top corner is further from the animal
        ix = 12 if (x1 + x2) / 2 > w / 2 else w - crop.width - 12
        d.rectangle([ix - 4, 8, ix + crop.width + 4, 12 + crop.height + 4], fill=(0, 0, 0), outline=(255, 210, 0), width=3)
        im.paste(crop, (ix, 12))
    im.thumbnail((1600, 1600))
    b = io.BytesIO(); im.save(b, "JPEG", quality=quality); return b.getvalue()

def frame_jpeg(frame, max_side=1280, quality=80):
    from PIL import Image
    im = Image.fromarray(frame); im.thumbnail((max_side, max_side))
    b = io.BytesIO(); im.save(b, "JPEG", quality=quality); return b.getvalue()

# ---------- stage 2: is it the target? (Claude vision) ----------
PROMPT = (
    "Two images from a fixed security camera watching {scene}{where}: first the camera's view, then an enlarged "
    "crop of something a wildlife detector flagged. The owner wants to be told when {wanted} is in view. "
    "Decide whether the flagged thing is {that}.\n"
    "{cues}"
    "The detector also flags pets, people, insects close to the lens, leaves, shadows and furniture; those only "
    "count if they are what the owner asked for. The detector is often wrong: many crops show no animal at all, "
    "only a wall, fence, plant or object. First look for an actual animal body in the crop. If you cannot point "
    "to one, match must be 0.1 or lower; never infer an animal from the setting or from the fact that something "
    "was flagged. If there is an animal, it may be small or blurry: judge from shape, posture and where it is, "
    "and when you cannot tell what it is, give a middling number rather than guessing high. Answer with JSON "
    'only, no prose: {{"match": 0.0-1.0, "which": "{which}", "on_house": true|false, "what": "<what it is, as specifically as you can tell>"}} '
    "where match is your probability that it is {that}; and on_house is true only if it is touching the "
    "house or building itself."
)
CUES = {  # extra help for targets that are easy to confuse; matched as a word inside TARGET
    "woodpecker": "Woodpeckers include flickers and sapsuckers. Cues: clings upright to a vertical surface (wall, "
                  "trim, trunk) braced on a stiff tail; straight chisel-shaped bill; often bold black-and-white "
                  "barring or spots and a red patch on the head or nape; flickers are brown with black spots and a "
                  "black bib. Other birds perch across a ledge, gutter or wire rather than clinging upright to a "
                  "flat wall.\n",
    "bird": "Any wild or domestic bird of any species counts.\n",
    "hog": "Feral hog cues: short legs, barrel body, massive head and shoulders with almost no neck, long snout, "
           "straight hanging tail, usually in a group. Deer (long thin legs, long neck, large ears) are not hogs.\n",
}

def targets():
    """The animals to alert on: TARGET split at commas ("woodpecker, squirrel" -> two targets)."""
    return [t for t in (x.strip().lower() for x in (CFG.get("TARGET") or "").split(",")) if t] or ["woodpecker"]

def target():
    return ", ".join(targets())

def build_prompt():
    ts = targets(); hint = CFG.get("LOCATION_HINT", "").strip(); extra = CFG.get("TARGET_HINT", "").strip()
    cues = "".join(v for k, v in CUES.items() if any(re.search(rf"\b{k}s?\b", t) for t in ts))
    if extra: cues += f"The owner describes what to look for like this: {extra}\n"
    one = len(ts) == 1; names = " | ".join(ts)
    return PROMPT.format(scene=CFG.get("SCENE") or "a yard", where=f" in {hint}" if hint else "", cues=cues,
                         wanted=f"this animal ({ts[0]})" if one else f"any of these animals ({'; '.join(ts)})",
                         that=f"a match for: {ts[0]}" if one else "one of those",
                         which=ts[0] if one else f"<the one it matches: {names} | none>")

def parse_verdict(text):
    """Claude's reply text -> dict(match, which, on_house, what), or None if there is no usable JSON."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m: return None
    try: v = json.loads(m.group(0))
    except Exception: return None
    if not isinstance(v, dict): return None
    num = lambda x: min(1.0, max(0.0, float(x))) if isinstance(x, (int, float)) and not isinstance(x, bool) else 0.0
    which = str(v.get("which", "")).strip().lower()
    return {"match": num(v.get("match")), "which": which if which in targets() else "",
            "on_house": bool(v.get("on_house")), "what": str(v.get("what", ""))[:60]}

def classify(jpeg, model=None, api_key=None, frame_jpg=None):
    """Ask Claude about one crop (plus the camera view for context). Returns the parse_verdict dict or None."""
    model = model or CFG["CLAUDE_MODEL"]; api_key = api_key or CFG.get("ANTHROPIC_API_KEY")
    if not api_key: log("no ANTHROPIC_API_KEY; cannot classify"); return None
    img = lambda b: {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(b).decode()}}
    content = ([img(frame_jpg)] if frame_jpg else []) + [img(jpeg), {"type": "text", "text": build_prompt()}]
    think = ({"thinking": {"type": "disabled"}} if "haiku" in model      # a yes/no needs no deliberation
             else {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}})   # Sonnet/Opus refuse "disabled"
    body = {"model": model, "max_tokens": 400 if "haiku" in model else 2000, **think,
            "messages": [{"role": "user", "content": content}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", json.dumps(body).encode(),
                                 {"content-type": "application/json", "x-api-key": api_key,
                                  "anthropic-version": "2023-06-01"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r: res = json.load(r)
    except urllib.error.HTTPError as e:
        try: err = json.load(e).get("error", {}).get("message", "")[:160]
        except Exception: err = ""
        log(f"claude api error {e.code}: {err}"); return None
    except Exception as e:
        log(f"claude api error: {e}"); return None
    text = "".join(p.get("text", "") for p in res.get("content", []) if p.get("type") == "text")
    v = parse_verdict(text)
    if v is None:
        log(f"claude gave no usable json: {text[:120]!r} stop={res.get('stop_reason')} usage={res.get('usage')}")
    return v

def judge(crop, frame_jpg=None):
    """The full verdict on one crop: the everyday model first, and when it says "yes, that's it", a second opinion
    from CONFIRM_MODEL, whose answer then stands. The small model sometimes sees a bird in a dead leaf; the bigger
    one does not, and it is only asked on would-be alerts. Returns (verdict or None, number of API calls made)."""
    v = classify(crop, frame_jpg=frame_jpg)
    second = (CFG.get("CONFIRM_MODEL") or "").strip()
    if not v or not second or second == CFG["CLAUDE_MODEL"] or score(v) < f("MIN_CONF"): return v, 1
    v2 = classify(crop, model=second, frame_jpg=frame_jpg)
    if v2 is None: log("second opinion unavailable; keeping the first answer"); return v, 2
    if score(v2) < f("MIN_CONF"): log(f"second opinion overruled {v['what']!r} match={v['match']:.2f} -> {v2['what']!r} match={v2['match']:.2f}")
    v2["first_match"] = v["match"]
    return v2, 2

def score(v):
    """How sure we are that this is the thing to alert on (0 when there is no verdict)."""
    if not v: return 0.0
    if CFG.get("REQUIRE_ON_HOUSE") == "1" and not v["on_house"]: return 0.0
    return v["match"]

# ---------- pushover ----------
def _multipart(fields, file_field=None, file_bytes=None, filename="animal.jpg"):
    b = uuid.uuid4().hex; out = b""
    for k, v in fields.items():
        out += f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    if file_bytes:
        out += (f"--{b}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
                f"Content-Type: image/jpeg\r\n\r\n").encode() + file_bytes + b"\r\n"
    out += f"--{b}--\r\n".encode()
    return out, f"multipart/form-data; boundary={b}"

def pushover_fields(title, message, priority=None):
    """Everything Pushover needs except the secrets and the picture (kept separate so tests can check it)."""
    pr = i("PUSHOVER_PRIORITY") if priority is None else priority
    fl = {"title": title, "message": message, "priority": pr, "sound": CFG["PUSHOVER_SOUND"]}
    if CFG.get("ALERT_URL"): fl.update({"url": CFG["ALERT_URL"], "url_title": "Open the camera"})
    if pr == 2: fl.update({"retry": max(30, i("PUSHOVER_RETRY")), "expire": min(10800, i("PUSHOVER_EXPIRE"))})
    return fl

def pushover(title, message, jpeg=None, priority=None, admin=False):
    """Send to PUSHOVER_USER (one key, several separated by commas, or a group key). admin=True sends to
    PUSHOVER_ADMIN_USER instead (falls back to PUSHOVER_USER) - used for 'the camera feed is down' notes."""
    fields = pushover_fields(title, message, priority)
    if CFG.get("DRY_RUN") == "1" and not admin: log(f"DRY RUN push: {fields}"); return True
    tok = CFG.get("PUSHOVER_TOKEN"); usr = (CFG.get("PUSHOVER_ADMIN_USER") if admin else None) or CFG.get("PUSHOVER_USER")
    if not tok or not usr: log("PUSHOVER_TOKEN/PUSHOVER_USER missing; cannot push"); return False
    fields.update({"token": tok, "user": usr.replace(" ", "")})
    body, ctype = _multipart(fields, "attachment", jpeg)
    req = urllib.request.Request("https://api.pushover.net/1/messages.json", body, {"Content-Type": ctype})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                res = json.load(r); log(f"push sent (request {res.get('request', '?')})"); return True
        except urllib.error.HTTPError as e:
            try: msg = json.load(e).get("errors")
            except Exception: msg = e.code
            log(f"pushover refused: {msg}"); return False
        except Exception as e:
            log(f"pushover error (try {attempt + 1}): {e}"); time.sleep(5)
    return False

# ---------- the decision logic (pure, so it is testable) ----------
class AlertLogic:
    """Feed it scores (0..1 that the target is there); it says when to alert.
    Confirmations inside a window, then a cooldown. A score at or below clear_below resets the count."""
    def __init__(self, confirmations, window, cooldown, min_conf, now=time.time, clear_below=0.2):
        self.n, self.window, self.cooldown, self.min_conf, self.now = confirmations, window, cooldown, min_conf, now
        self.clear_below = clear_below; self.hits = deque(); self.last_alert = 0.0

    def verdict(self, s):
        """s = score, or None when the classifier gave nothing. Returns True when an alert should go out now."""
        t = self.now()
        while self.hits and t - self.hits[0] > self.window: self.hits.popleft()
        if s is None: return False
        if s <= self.clear_below: self.hits.clear(); return False
        if s < self.min_conf: return False
        self.hits.append(t)
        if len(self.hits) < self.n or t - self.last_alert < self.cooldown: return False
        self.last_alert = t; self.hits.clear(); return True

def iou(a, b):
    """How much two boxes overlap, 0..1."""
    w = min(a[2], b[2]) - max(a[0], b[0]); h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0: return 0.0
    inter = w * h
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)

class SpotMemory:
    """Remembers places where the classifier just said "nothing there" (a picnic table the detector keeps
    flagging), so the same box is not sent again every few seconds. A real animal arriving at that place makes a
    box of a different size or position, which does not match and is sent as usual."""
    def __init__(self, seconds, now=time.time, overlap=0.6):
        self.seconds, self.now, self.overlap = seconds, now, overlap; self.spots = []

    def reject(self, box):
        if self.seconds > 0: self.spots.append((tuple(box[:4]), self.now() + self.seconds))

    def fresh(self, boxes):
        """The boxes that are not a recently rejected spot."""
        t = self.now(); self.spots = [s for s in self.spots if s[1] > t]
        return [b for b in boxes if all(iou(b, s[0]) < self.overlap for s in self.spots)]

class FeedWatch:
    """Says "down" once when the feed has been gone for `after` seconds, and "back" once when it returns."""
    def __init__(self, after, now=time.time):
        self.after, self.now = after, now; self.since = None; self.told = False

    def update(self, ok):
        t = self.now()
        if ok:
            was = self.told; self.since = None; self.told = False
            return "back" if was else None
        if self.since is None: self.since = t
        if not self.told and t - self.since >= self.after: self.told = True; return "down"
        return None

def alert_text(v, now=None):
    """(title, message) for the notification."""
    when = (now or datetime.now()).strftime("%-I:%M %p")
    ts = targets(); name = v.get("which") or (ts[0] if len(ts) == 1 else "animal")
    what = name.capitalize(); where = "on the house" if v["on_house"] else "in view"
    cam = CFG.get("CAMERA_NAME", "").strip(); at = f" ({cam})" if cam else ""
    seen = v.get("what", "").strip(); pct = int(round(v["match"] * 100))
    detail = f"{seen}, {pct}% sure" if seen and seen.lower() != name else f"{pct}% sure"
    return f"{what} {where}{at}", f"{what} {where}{at} at {when} ({detail})."

# ---------- hits folder ----------
def save_hit(frame_jpg, crop_jpg, box, verdict, alerted, hit):
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    day = HITS + "/" + ts[:8]; os.makedirs(day, exist_ok=True)
    base = f"{day}/{ts}-{'HIT' if hit else 'other'}"
    with open(base + "-crop.jpg", "wb") as fh: fh.write(crop_jpg)
    if frame_jpg:
        with open(base + "-frame.jpg", "wb") as fh: fh.write(frame_jpg)
    save_json(base + ".json", {"time": ts, "box": [round(v, 1) for v in box], "verdict": verdict, "alerted": alerted})
    return base

def prune_hits(days):
    cutoff = time.time() - days * 86400
    if not os.path.isdir(HITS): return
    for d in sorted(os.listdir(HITS)):
        p = f"{HITS}/{d}"
        try:
            if re.fullmatch(r"\d{8}", d) and os.path.isdir(p) and os.path.getmtime(p) < cutoff:
                for fn in os.listdir(p): os.remove(f"{p}/{fn}")
                os.rmdir(p); log(f"pruned hits/{d}")
        except Exception as e: log(f"prune {d}: {e}")

# ---------- main loop ----------
def need_source():
    if not CFG["SOURCE_URL"]:
        log(f"SOURCE_URL is empty: put the camera's RTSP address in {CAM_ENV or ENV_FILE}"); return False
    return True

def run():
    import numpy as np
    load_cfg()
    while not need_source(): time.sleep(60); load_cfg()
    os.makedirs(HITS, exist_ok=True)
    st = load_json(STATE, {}) or {}
    st.pop("birds", None)   # counter name from an earlier version
    st.update({"started": datetime.now(timezone.utc).isoformat(), "frames": 0, "animal_frames": 0,
               "classified": 0, "target": target(), "matches": st.get("matches", 0), "alerts": st.get("alerts", 0),
               "last_alert": st.get("last_alert"), "last_animal": st.get("last_animal"), "last_verdict": None})
    logic = AlertLogic(i("CONFIRMATIONS"), f("CONFIRM_WINDOW"), f("COOLDOWN"), f("MIN_CONF"), clear_below=f("CLEAR_BELOW"))
    if st.get("last_alert_ts"): logic.last_alert = float(st["last_alert_ts"])  # keep cooldown across restarts
    feed = FeedWatch(f("FEED_DOWN_MIN") * 60); spots = SpotMemory(f("IGNORE_SAME_SPOT"))
    det = Detector(CFG["DET_MODEL"], i("DET_IMGSZ")); det.load()
    src = FrameSource(CFG["SOURCE_URL"], f("FPS"), i("FRAME_W"), i("FRAME_H")); src.start()
    rx1, ry1, rx2, ry2 = roi_pixels(CFG["ROI"], src.w, src.h)
    roi_area = (rx2 - rx1) * (ry2 - ry1)
    min_area = f("DET_MIN_AREA") * roi_area; max_area = f("DET_MAX_AREA") * roi_area
    last_classify = 0.0; last_state = 0.0; last_prune = 0.0; api_fail = 0; api_pause_until = 0.0; every = f("CLASSIFY_EVERY")
    if not CFG.get("ANTHROPIC_API_KEY"): log("no ANTHROPIC_API_KEY yet: animals are detected and saved, but not classified")
    log(f"watching for: {target()}; watch area {rx2 - rx1}x{ry2 - ry1} px, confirm {CFG['CONFIRMATIONS']}x in "
        f"{CFG['CONFIRM_WINDOW']}s, cooldown {CFG['COOLDOWN']}s, hours {CFG['ACTIVE_HOURS'] or 'all day'}, dry_run={CFG['DRY_RUN']}")
    while True:
        full = src.read()
        now = time.time()
        change = feed.update(full is not None)
        if change:
            log(f"camera feed {change}")
            pushover(f"Camera feed {change}" + (f" ({CFG['CAMERA_NAME']})" if CFG.get("CAMERA_NAME") else ""),
                     f"No video from the camera for {CFG['FEED_DOWN_MIN']} minutes. Check the camera, its RTSP setting and the network."
                     if change == "down" else "Video from the camera is back.", priority=0, admin=True)
        if now - last_state > 30:
            last_state = now; st["updated"] = datetime.now().isoformat(timespec="seconds")
            st["feed_ok"] = full is not None; st["active"] = in_active_hours(CFG["ACTIVE_HOURS"]); save_json(STATE, st)
        if now - last_prune > 3600: last_prune = now; prune_hits(i("KEEP_HITS_DAYS"))
        if full is None or not in_active_hours(CFG["ACTIVE_HOURS"]): continue
        frame = np.ascontiguousarray(full[ry1:ry2, rx1:rx2])
        st["frames"] += 1
        try: boxes = det.animals(frame)
        except Exception as e:
            log(f"detector error: {e}"); time.sleep(2); continue
        boxes = [b for b in boxes if b[4] >= f("DET_MIN_CONF") and min_area <= (b[2] - b[0]) * (b[3] - b[1]) <= max_area]
        if not boxes: every = f("CLASSIFY_EVERY"); continue   # nothing there: the next visitor gets the fast cadence
        st["animal_frames"] += 1; st["last_animal"] = datetime.now().isoformat(timespec="seconds")
        boxes = spots.fresh(boxes)
        if not boxes: continue   # only places Claude has just called empty
        if now - last_classify < every or now < api_pause_until: continue
        last_classify = now
        have_key = bool(CFG.get("ANTHROPIC_API_KEY"))
        # ask about each thing in view (up to 3, most confident first) and keep the best answer: the target
        # is rarely the biggest thing in the picture
        best = None
        for box in sorted(boxes, key=lambda b: -b[4])[:3]:
            crop = crop_jpeg(frame, box)
            v, calls = judge(crop, frame_jpeg(frame, max_side=1024, quality=70)) if have_key else (None, 0)
            st["classified"] += calls
            if v and score(v) <= f("CLEAR_BELOW"): spots.reject(box)
            if best is None or score(v) > score(best[2]): best = (box, crop, v)
            if not have_key or score(v) >= f("MIN_CONF"): break
        box, crop, v = best
        if not have_key: last_classify = now + 26   # no key: keep one crop every ~30 s for review, nothing else
        elif v is None:
            api_fail += 1
            if api_fail >= 3: api_pause_until = now + 300; api_fail = 0; log("3 API failures; pausing classification for 5 min")
        else: api_fail = 0
        s = score(v) if v else None
        hit = s is not None and s >= f("MIN_CONF")
        alert = logic.verdict(s)
        # a confident "nothing to see" slows the checks while that animal hangs around
        every = f("CLASSIFY_EVERY_CALM") if (s is not None and s <= f("CLEAR_BELOW")) else f("CLASSIFY_EVERY")
        st["last_verdict"] = v
        if v: log(f"animal det={box[4]:.2f} -> {v['what']!r} match={v['match']:.2f} on_house={v['on_house']} score={s:.2f}")
        if hit: st["matches"] += 1
        pic = alert_jpeg(frame, box) if (alert or hit) else b""
        base = save_hit(pic, crop, box, v, alert, hit)
        if alert:
            title, msg = alert_text(v)
            ok = pushover(title, msg, pic)
            st["alerts"] += 1; st["last_alert"] = datetime.now().isoformat(timespec="seconds")
            st["last_alert_ts"] = now; st["last_alert_sent"] = ok
            how = "(dry run, not sent)" if CFG.get("DRY_RUN") == "1" else "sent" if ok else "FAILED"
            log(f"ALERT {how}: {msg}  ({os.path.relpath(base, D)})")

def snapshot(push=False):
    """One frame from the camera with the watch area outlined -> snapshot.jpg (for aiming the camera and setting ROI)."""
    from PIL import Image, ImageDraw
    load_cfg()
    if not need_source(): sys.exit(1)
    src = FrameSource(CFG["SOURCE_URL"], 1, i("FRAME_W"), i("FRAME_H")); src.start()
    frame = src.read(timeout=30, retry_wait=0); src.stop()
    if frame is None: print("No frame from the camera. Check SOURCE_URL and that RTSP is switched on for this camera."); sys.exit(1)
    im = Image.fromarray(frame); d = ImageDraw.Draw(im); box = roi_pixels(CFG["ROI"], src.w, src.h)
    for k in range(4): d.rectangle([box[0] + k, box[1] + k, box[2] - 1 - k, box[3] - 1 - k], outline=(255, 210, 0))
    b = io.BytesIO(); im.save(b, "JPEG", quality=85); out = SNAPSHOT
    with open(out, "wb") as fh: fh.write(b.getvalue())
    print(f"saved {out} ({src.w}x{src.h}, watch area {box})")
    if push:
        im.thumbnail((1600, 1600)); b = io.BytesIO(); im.save(b, "JPEG", quality=80)
        ok = pushover("Camera snapshot" + (f" ({CAM})" if CAM else ""), "The yellow outline is the watch area (ROI).", b.getvalue(), priority=0, admin=True)
        sys.exit(0 if ok else 1)

def test_image(path):
    import numpy as np
    from PIL import Image
    load_cfg()
    frame = np.asarray(Image.open(path).convert("RGB"))
    det = Detector(CFG["DET_MODEL"], i("DET_IMGSZ")); det.load()
    boxes = det.animals(frame)
    print(f"animals found: {len(boxes)}")
    for b in boxes:
        v, _ = judge(crop_jpeg(frame, b), frame_jpeg(frame, max_side=1024, quality=70))
        print(f"  box {[round(x) for x in b[:4]]} det={b[4]:.2f} -> {v}  score={score(v):.2f}")

def main(argv):
    if "--test-push" in argv:
        load_cfg()
        rest = argv[argv.index("--test-push") + 1:]
        pr = int(rest[0]) if rest and rest[0].lstrip("-").isdigit() else 0
        CFG["DRY_RUN"] = "0"
        ok = pushover("Animal alert test", f"If you can read this, {target()} alerts can reach this phone.", priority=pr)
        sys.exit(0 if ok else 1)
    if "--snapshot" in argv: snapshot("push" in argv); return
    if "--image" in argv: test_image(argv[argv.index("--image") + 1]); return
    if "--status" in argv: print(json.dumps(load_json(STATE, {}), indent=1)); return
    run()

if __name__ == "__main__":
    main(sys.argv[1:])
