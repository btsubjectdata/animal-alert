"""Unit tests for the parts that don't need the model or the network.  Run:  python3 -m unittest -v tests/test_animal_alert.py"""
import io, json, os, shutil, sys, tempfile, unittest, unittest.mock as mock
from datetime import datetime

TMP = tempfile.mkdtemp()
os.environ["ANIMAL_DIR"] = TMP
os.environ["ANIMAL_ALERT_ENV"] = f"{TMP}/animal-alert.env"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import animal_alert as b


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def cfg(**over):
    for k in list(os.environ):
        if k in b.DEFAULTS or k in b.SECRETS: del os.environ[k]
    with open(os.environ["ANIMAL_ALERT_ENV"], "w") as fh:
        for k, v in over.items(): fh.write(f'{k}="{v}"\n')
    return b.load_cfg()


class LogicTests(unittest.TestCase):
    def test_two_confirmations_then_cooldown(self):
        clk = Clock(); L = b.AlertLogic(2, 60, 600, 0.7, now=clk)
        self.assertFalse(L.verdict(0.9)); clk.t += 4
        self.assertTrue(L.verdict(0.9), "second verdict inside the window alerts"); clk.t += 4
        self.assertFalse(L.verdict(0.9)); clk.t += 4
        self.assertFalse(L.verdict(0.9), "inside cooldown: no re-alert"); clk.t += 600
        self.assertFalse(L.verdict(0.9)); clk.t += 4
        self.assertTrue(L.verdict(0.9), "after the cooldown, two fresh confirmations alert again")

    def test_window_expires(self):
        clk = Clock(); L = b.AlertLogic(2, 60, 600, 0.7, now=clk)
        L.verdict(0.9); clk.t += 90
        self.assertFalse(L.verdict(0.9), "a hit older than the window doesn't count"); clk.t += 4
        self.assertTrue(L.verdict(0.9))

    def test_low_score_clears_and_middling_or_missing_does_not(self):
        clk = Clock(); L = b.AlertLogic(2, 60, 0, 0.7, now=clk, clear_below=0.2)
        L.verdict(0.9); L.verdict(0.5); L.verdict(None)
        self.assertTrue(L.verdict(0.9), "an unsure verdict or an API failure in between keeps the count")
        L.verdict(0.9); L.verdict(0.1)
        self.assertFalse(L.verdict(0.9), "a confident 'not a woodpecker' in between resets the count")

    def test_single_confirmation(self):
        self.assertTrue(b.AlertLogic(1, 60, 600, 0.7, now=Clock()).verdict(0.7))

    def test_feed_watch_says_down_once_and_back_once(self):
        clk = Clock(); F = b.FeedWatch(600, now=clk)
        self.assertIsNone(F.update(True)); self.assertIsNone(F.update(False)); clk.t += 300
        self.assertIsNone(F.update(False)); clk.t += 301
        self.assertEqual(F.update(False), "down"); clk.t += 500
        self.assertIsNone(F.update(False))
        self.assertEqual(F.update(True), "back"); self.assertIsNone(F.update(True))
        F.update(False); clk.t += 30
        self.assertIsNone(F.update(True), "a short blip is never mentioned")


class SpotTests(unittest.TestCase):
    def test_iou(self):
        self.assertEqual(b.iou((0, 0, 10, 10), (0, 0, 10, 10)), 1.0)
        self.assertEqual(b.iou((0, 0, 10, 10), (20, 20, 30, 30)), 0.0)
        self.assertAlmostEqual(b.iou((0, 0, 10, 10), (5, 0, 15, 10)), 1 / 3)

    def test_rejected_spot_is_skipped_until_it_expires_but_a_new_box_there_is_not(self):
        clk = Clock(); S = b.SpotMemory(600, now=clk)
        table = (1490, 697, 1750, 886, 0.3); same = (1495, 700, 1748, 880, 0.42); bird_on_it = (1600, 700, 1640, 740, 0.5)
        self.assertEqual(S.fresh([table]), [table])
        S.reject(table)
        self.assertEqual(S.fresh([same, bird_on_it]), [bird_on_it], "the table is skipped; a bird landing on it is not")
        clk.t += 601
        self.assertEqual(S.fresh([same]), [same], "after ten minutes the spot gets one fresh look")
        off = b.SpotMemory(0, now=clk); off.reject(table)
        self.assertEqual(off.fresh([same]), [same])


class ConfigTests(unittest.TestCase):
    def test_env_file_quotes_comments_and_defaults(self):
        with open(os.environ["ANIMAL_ALERT_ENV"], "w") as fh:
            fh.write('PUSHOVER_TOKEN="tok"   # comment\nCOOLDOWN=120 # two minutes\nexport TARGET="bird"\nSOURCE_URL="rtsp://10.0.0.1:7447/abc?x=1#y"\n')
        c = b.load_cfg()
        self.assertEqual((c["PUSHOVER_TOKEN"], c["COOLDOWN"], c["TARGET"]), ("tok", "120", "bird"))
        self.assertEqual(c["SOURCE_URL"], "rtsp://10.0.0.1:7447/abc?x=1#y")
        self.assertEqual(c["CONFIRMATIONS"], b.DEFAULTS["CONFIRMATIONS"])

    def test_example_env_has_no_secrets_and_only_known_keys(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        import re
        for line in open(f"{here}/animal-alert.env.example"):
            m = re.match(r'^([A-Z0-9_]+)="?([^"#]*)"?', line)
            if not m: continue
            self.assertIn(m.group(1), (*b.DEFAULTS, *b.SECRETS), "unknown setting in the example file")
            if m.group(1) in (*b.SECRETS, "SOURCE_URL"): self.assertEqual(m.group(2).strip(), "", f"{m.group(1)} must be empty in the example")

    def test_safe_url_hides_token_and_login(self):
        self.assertEqual(b.safe_url("rtsp://192.168.1.1:7447/AbCdEf123456GhIj?enableSrtp"), "rtsp://192.168.1.1:7447/[token]")
        self.assertNotIn("hunter2", b.safe_url("rtsp://admin:hunter2@192.168.1.20:554/s0"))

    def test_active_hours(self):
        at = lambda h, m=0: datetime(2026, 5, 1, h, m)
        self.assertTrue(b.in_active_hours("", at(3)))
        self.assertTrue(b.in_active_hours("06:00-21:00", at(6))); self.assertTrue(b.in_active_hours("06:00-21:00", at(20, 59)))
        self.assertFalse(b.in_active_hours("06:00-21:00", at(21))); self.assertFalse(b.in_active_hours("06:00-21:00", at(5, 59)))
        self.assertTrue(b.in_active_hours("20:00-05:00", at(23))); self.assertFalse(b.in_active_hours("20:00-05:00", at(12)))
        self.assertTrue(b.in_active_hours("nonsense", at(3)))

    def test_roi(self):
        self.assertEqual(b.roi_pixels("0,0,1,1", 1920, 1080), (0, 0, 1920, 1080))
        self.assertEqual(b.roi_pixels("0.25,0.5,0.75,1", 1920, 1080), (480, 540, 1440, 1080))
        self.assertEqual(b.roi_pixels("garbage", 1920, 1080), (0, 0, 1920, 1080))
        self.assertEqual(b.roi_pixels("0.5,0.5,0.5,0.5", 1920, 1080), (0, 0, 1920, 1080), "an empty area falls back to the whole frame")


class VerdictTests(unittest.TestCase):
    def test_parse(self):
        v = b.parse_verdict('Sure:\n{"match": 0.95, "on_house": true, "what": "downy woodpecker"}')
        self.assertEqual(v, {"match": 0.95, "which": "", "on_house": True, "what": "downy woodpecker"})
        self.assertIsNone(b.parse_verdict("I can't tell.")); self.assertIsNone(b.parse_verdict("{not json}"))
        v = b.parse_verdict('{"match": 7, "what": "squirrel"}')
        self.assertEqual((v["match"], v["on_house"]), (1.0, False), "numbers are clamped; missing on_house = False")
        self.assertEqual(b.parse_verdict('{"match": "yes"}')["match"], 0.0)
        self.assertEqual(b.parse_verdict('{"match": true}')["match"], 0.0)

    def test_score_follows_settings(self):
        on = {"match": 0.9, "on_house": True, "what": "flicker"}; off = {"match": 0.95, "on_house": False, "what": "sparrow"}
        cfg()
        self.assertEqual((b.score(on), b.score(off), b.score(None)), (0.9, 0.95, 0.0))
        cfg(REQUIRE_ON_HOUSE="1")
        self.assertEqual((b.score(on), b.score(off)), (0.9, 0.0))

    def test_target_setting_drives_the_prompt(self):
        cfg()
        p = b.build_prompt()
        self.assertIn("this animal (woodpecker) is in view", p); self.assertIn("chisel-shaped bill", p)
        cfg(TARGET="Bird")
        p = b.build_prompt()
        self.assertIn("this animal (bird) is in view", p); self.assertIn("Any wild or domestic bird", p); self.assertNotIn("chisel", p)
        cfg(TARGET="grey squirrel", TARGET_HINT="bushy tail", SCENE="a bird feeder", LOCATION_HINT="East Texas")
        p = b.build_prompt()
        self.assertIn("watching a bird feeder in East Texas", p); self.assertIn("this animal (grey squirrel) is in view", p)
        self.assertIn("bushy tail", p); self.assertNotIn("chisel", p); self.assertNotIn("Any wild", p)
        self.assertNotIn("{", p.replace('{"match"', ""), "no unfilled placeholders")

    def test_several_targets(self):
        cfg(TARGET="Woodpecker, squirrel ,, raccoon")
        self.assertEqual(b.targets(), ["woodpecker", "squirrel", "raccoon"])
        p = b.build_prompt()
        self.assertIn("any of these animals (woodpecker; squirrel; raccoon)", p); self.assertIn("chisel-shaped bill", p)
        self.assertIn("woodpecker | squirrel | raccoon | none", p)
        v = b.parse_verdict('{"match": 0.9, "which": "Squirrel", "on_house": false, "what": "eastern grey squirrel"}')
        self.assertEqual(v["which"], "squirrel")
        self.assertEqual(b.parse_verdict('{"match": 0.1, "which": "none"}')["which"], "")
        t_, m = b.alert_text(v, datetime(2026, 5, 1, 14, 5))
        self.assertEqual((t_, m), ("Squirrel in view", "Squirrel in view at 2:05 PM (eastern grey squirrel, 90% sure)."))
        v["which"] = ""
        self.assertEqual(b.alert_text(v, datetime(2026, 5, 1, 14, 5))[0], "Animal in view")
        cfg(TARGET=" , ")
        self.assertEqual(b.targets(), ["woodpecker"])

    def test_camera_name_in_alert(self):
        cfg(CAMERA_NAME="Back wall")
        t_, m = b.alert_text({"match": 0.9, "which": "woodpecker", "on_house": True, "what": "flicker"}, datetime(2026, 5, 1, 14, 5))
        self.assertEqual(t_, "Woodpecker on the house (Back wall)"); self.assertIn("(Back wall) at 2:05 PM", m)

    def test_old_alert_on_setting_still_works(self):
        cfg(ALERT_ON="bird"); self.assertEqual(b.target(), "bird")
        cfg(ALERT_ON="bird", TARGET="squirrel"); self.assertEqual(b.target(), "squirrel")

    def test_alert_text(self):
        cfg()
        t, m = b.alert_text({"match": 0.92, "which": "woodpecker", "on_house": True, "what": "downy woodpecker"}, datetime(2026, 5, 1, 14, 5))
        self.assertEqual(t, "Woodpecker on the house")
        self.assertEqual(m, "Woodpecker on the house at 2:05 PM (downy woodpecker, 92% sure).")
        cfg(TARGET="bird")
        t, m = b.alert_text({"match": 0.9, "on_house": False, "what": "bird"}, datetime(2026, 5, 1, 9, 0))
        self.assertEqual((t, m), ("Bird in view", "Bird in view at 9:00 AM (90% sure)."))

    def test_classify_request_and_reply(self):
        cfg(ANTHROPIC_API_KEY="k", LOCATION_HINT="East Texas")
        reply = {"content": [{"type": "text", "text": '{"match": 0.8, "on_house": true, "what": "red-bellied woodpecker"}'}]}
        with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(reply).encode())) as uo:
            v = b.classify(b"crop", frame_jpg=b"frame")
        self.assertEqual(v["match"], 0.8)
        req = uo.call_args[0][0]; body = json.loads(req.data)
        self.assertEqual([p["type"] for p in body["messages"][0]["content"]], ["image", "image", "text"])
        self.assertIn("in East Texas", body["messages"][0]["content"][2]["text"])
        self.assertEqual(req.get_header("X-api-key"), "k")

    def test_second_opinion_only_on_would_be_alerts_and_it_decides(self):
        cfg(ANTHROPIC_API_KEY="k")
        yes = {"match": 0.9, "which": "woodpecker", "on_house": True, "what": "woodpecker"}
        leaf = {"match": 0.05, "which": "", "on_house": False, "what": "dead leaf"}
        with mock.patch.object(b, "classify", side_effect=[dict(leaf)]) as c:
            self.assertEqual(b.judge(b"c"), (leaf, 1)); self.assertEqual(c.call_count, 1)
        with mock.patch.object(b, "classify", side_effect=[dict(yes), dict(leaf)]) as c:
            v, n = b.judge(b"c")
            self.assertEqual((v["match"], v["first_match"], n), (0.05, 0.9, 2))
            self.assertEqual(c.call_args_list[1].kwargs["model"], "claude-sonnet-5-6")
        with mock.patch.object(b, "classify", side_effect=[dict(yes), None]):
            self.assertEqual(b.judge(b"c")[0]["match"], 0.9, "if the second model is unreachable the first answer stands")
        cfg(ANTHROPIC_API_KEY="k", CONFIRM_MODEL="")
        with mock.patch.object(b, "classify", side_effect=[dict(yes)]) as c:
            self.assertEqual(b.judge(b"c"), (yes, 1))

    def test_request_shape_differs_by_model(self):
        cfg(ANTHROPIC_API_KEY="k")
        reply = lambda *a, **k: io.BytesIO(json.dumps({"content": [{"type": "text", "text": '{"match": 0.5}'}]}).encode())
        with mock.patch("urllib.request.urlopen", side_effect=reply) as uo:
            b.classify(b"c"); small = json.loads(uo.call_args[0][0].data)
            b.classify(b"c", model="claude-sonnet-5-6"); big = json.loads(uo.call_args[0][0].data)
        self.assertEqual(small["thinking"], {"type": "disabled"})
        self.assertEqual((big["thinking"], big["output_config"]), ({"type": "adaptive"}, {"effort": "low"}))

    def test_classify_without_key_makes_no_call(self):
        cfg()
        with mock.patch("urllib.request.urlopen") as uo:
            self.assertIsNone(b.classify(b"crop")); uo.assert_not_called()


class PushTests(unittest.TestCase):
    def test_fields(self):
        cfg()
        fl = b.pushover_fields("t", "m")
        self.assertEqual(fl["priority"], 1); self.assertNotIn("retry", fl); self.assertNotIn("url", fl)
        cfg(PUSHOVER_PRIORITY="2", PUSHOVER_RETRY="5", ALERT_URL="https://example.com/cam")
        fl = b.pushover_fields("t", "m")
        self.assertEqual((fl["retry"], fl["expire"], fl["url"]), (30, 600, "https://example.com/cam"))

    def test_dry_run_sends_nothing(self):
        cfg(DRY_RUN="1", PUSHOVER_TOKEN="tok", PUSHOVER_USER="u")
        with mock.patch("urllib.request.urlopen") as uo:
            self.assertTrue(b.pushover("t", "m", b"jpg")); uo.assert_not_called()

    def test_recipients_and_admin(self):
        cfg(PUSHOVER_TOKEN="tok", PUSHOVER_USER="owner, helper", PUSHOVER_ADMIN_USER="admin")
        ok = lambda: io.BytesIO(b'{"status":1,"request":"r"}')
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: ok()) as uo:
            self.assertTrue(b.pushover("t", "m", b"JPEGDATA")); body = uo.call_args[0][0].data
            self.assertIn(b"owner,helper", body); self.assertIn(b"JPEGDATA", body); self.assertNotIn(b"admin", body)
            self.assertTrue(b.pushover("t", "m", admin=True)); body = uo.call_args[0][0].data
            self.assertIn(b'name="user"\r\n\r\nadmin', body)

    def test_missing_keys(self):
        cfg()
        with mock.patch("urllib.request.urlopen") as uo:
            self.assertFalse(b.pushover("t", "m")); uo.assert_not_called()


class ImageTests(unittest.TestCase):
    def setUp(self):
        import numpy as np
        self.frame = np.random.default_rng(0).integers(0, 255, (1080, 1920, 3), dtype=np.uint8)

    def test_small_bird_crop_is_enlarged(self):
        from PIL import Image
        im = Image.open(io.BytesIO(b.crop_jpeg(self.frame, (900, 500, 940, 560, 0.5))))
        self.assertGreaterEqual(max(im.size), 380); self.assertLessEqual(max(im.size), 768)

    def test_alert_picture_and_hits(self):
        from PIL import Image
        cfg()
        pic = b.alert_jpeg(self.frame, (900, 500, 940, 560, 0.5))
        self.assertEqual(Image.open(io.BytesIO(pic)).size, (1600, 900))
        v = {"match": 0.9, "on_house": True, "what": "flicker"}
        base = b.save_hit(pic, b"crop", (900, 500, 940, 560, 0.5), v, True, True)
        self.assertTrue(base.endswith("-HIT")); self.assertTrue(os.path.exists(base + "-frame.jpg"))
        self.assertEqual(json.load(open(base + ".json"))["verdict"]["what"], "flicker")
        base = b.save_hit(b"", b"crop", (1, 2, 3, 4, 0.5), None, False, False)
        self.assertFalse(os.path.exists(base + "-frame.jpg"))


class DetectorLockTests(unittest.TestCase):
    def test_detector_runs_under_the_shared_lock_and_releases_it(self):
        import fcntl, numpy as np
        d = b.Detector("x"); seen = {}
        class Boxes:
            xyxy = np.array([[1.0, 2.0, 3.0, 4.0]]); conf = np.array([0.5])
            def __len__(self): return 1
        class R: boxes = Boxes()
        class M:
            def predict(self, *a, **k):
                with open(f"{b.D}/detector.lock", "a") as other:   # a second camera could not take the lock right now
                    try: fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB); seen["held"] = False
                    except OSError: seen["held"] = True
                return [R()]
        d.m = M()
        self.assertEqual(d.animals(np.zeros((8, 8, 3), dtype=np.uint8)), [(1.0, 2.0, 3.0, 4.0, 0.5)])
        self.assertTrue(seen["held"])
        with open(f"{b.D}/detector.lock", "a") as other: fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


class CameraTests(unittest.TestCase):
    """A second camera is the same program started with ANIMAL_CAMERA=NAME."""
    def test_extra_camera_overlays_main_settings_and_keeps_its_own_files(self):
        import subprocess, textwrap
        d = tempfile.mkdtemp(); os.makedirs(f"{d}/cameras")
        with open(f"{d}/animal-alert.env", "w") as fh:
            fh.write('PUSHOVER_TOKEN="tok"\nSOURCE_URL="rtsp://one"\nROI="0.5,0,1,1"\nTARGET="bird"\nCOOLDOWN="99"\n')
        with open(f"{d}/cameras/garage.env", "w") as fh:
            fh.write('SOURCE_URL="rtsp://two"\nTARGET="squirrel"\n')
        code = textwrap.dedent("""
            import json, animal_alert as b
            c = b.load_cfg()
            print(json.dumps([c["SOURCE_URL"], c["ROI"], c["TARGET"], c["COOLDOWN"], c["PUSHOVER_TOKEN"], c["CAMERA_NAME"], b.HITS, b.STATE, b.SNAPSHOT]))
        """)
        env = {k: v for k, v in os.environ.items() if k not in b.DEFAULTS and k not in b.SECRETS}
        env.update(ANIMAL_DIR=d, ANIMAL_ALERT_ENV=f"{d}/animal-alert.env", ANIMAL_CAMERA="garage",
                   PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        out = json.loads(subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out[:6], ["rtsp://two", "0,0,1,1", "squirrel", "99", "tok", "garage"],
                         "own stream and target, shared keys and timings, and never the first camera's watch area")
        self.assertEqual(out[6:], [f"{d}/hits/garage", f"{d}/state-garage.json", f"{d}/snapshot-garage.jpg"])
        env["ANIMAL_CAMERA"] = "new"   # a camera with no file yet must not fall back to the first camera's stream
        out = json.loads(subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out[0], "")

    def test_prune_leaves_camera_folders_alone(self):
        cfg()
        os.makedirs(f"{b.HITS}/garage/20200101", exist_ok=True); os.makedirs(f"{b.HITS}/20200101", exist_ok=True)
        old = 1577836800
        for p in (f"{b.HITS}/garage", f"{b.HITS}/20200101"): os.utime(p, (old, old))
        b.prune_hits(30)
        self.assertFalse(os.path.exists(f"{b.HITS}/20200101")); self.assertTrue(os.path.exists(f"{b.HITS}/garage/20200101"))


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class FrameTests(unittest.TestCase):
    def test_reads_frames_then_reports_end(self):
        src = b.FrameSource("testsrc=duration=2:size=320x240:rate=5", 5, 160, 120)
        real = b.subprocess.Popen
        with mock.patch.object(b.subprocess, "Popen", lambda cmd, **k: real(cmd[:cmd.index("-i")] + ["-f", "lavfi"] + cmd[cmd.index("-i"):], **k)):
            fr = src.read(timeout=20, retry_wait=0)
            self.assertEqual(fr.shape, (120, 160, 3)); self.assertGreater(int(fr.max()), 0)
            got = 1
            for _ in range(40):
                if src.read(timeout=5, retry_wait=0) is None: break
                got += 1
            self.assertLess(got, 40, "the end of the feed is reported as None")
        src.stop()


if __name__ == "__main__":
    unittest.main()
