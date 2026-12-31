# Animal Alert

Sends a phone notification (Pushover, iPhone or Android) when the animal you name shows up on a camera. It was
built for a **woodpecker** drilling holes in the side of a house, and that is the default, but the animal is one
setting: `sudo animal target bird`, `sudo animal target squirrel`, `sudo animal target raccoon`. It runs on a small
Ubuntu mini PC and watches one camera. Anything that is not the target does not set it off.

The design follows a feral hog detector that has been running on a farm trap camera: a local wildlife detector
finds animals, and Claude looks at the picture only when there is something to look at.

## How it decides

```
camera (RTSP)  ──1 fps──▶  MegaDetector v6  ──animal?──▶  Claude vision  ──woodpecker?──▶  Pushover
                           (on the mini PC)              (crop of the animal)            (picture on the phone)
```

1. **Frames** come straight from the camera's RTSP stream, about one a second. Only the *watch area* you
   choose (the damaged part of the wall) is examined, at full resolution, so a small bird is still enough pixels.
2. **MegaDetector v6** (Microsoft's open wildlife detector) runs on the mini PC's CPU and says whether there is
   something animal-like in the watch area. Its animal/person/vehicle label is ignored, because it often mislabels
   a clinging woodpecker; anything too big to be a bird (`DET_MAX_AREA`) is skipped. Nothing leaves the house at
   this stage.
3. When there is one, it is **cropped out, enlarged** and sent to **Claude** with the camera view, asking: is it
   this the target animal, and is it on the house? At most one round every 4 seconds while something is there
   (every 30 seconds once Claude is sure it is not a woodpecker).
   When the answer is yes, a larger Claude model is asked the same question as a **second opinion**, and its
   answer stands. (The small model sometimes sees a bird in a dead leaf; the larger one does not, and it is only
   asked on would-be alerts.)
   When the answer is "nothing there" (the detector likes picnic tables), that exact spot is skipped for the next
   ten minutes, so a false trigger costs one question, not one every few seconds.
4. **Two matching verdicts** (85% or more) inside **60 seconds** make one **Pushover notification** with a
   picture: yellow box around the bird and an enlarged inset. Then a **10 minute cooldown**, so one bird
   hammering away is one alert, not thirty.
5. Every classified crop and verdict is kept in `/opt/animal-alert/hits/<date>/` for 30 days, so misses and false
   alarms can be reviewed and the settings tuned.
6. If the camera feed disappears for 10 minutes, the **admin** (not the homeowner) gets a note, and another when
   it comes back.

## Choosing the animal

```bash
sudo animal target                # show the current target
sudo animal target woodpecker     # only woodpeckers (the default)
sudo animal target bird           # any bird
sudo animal target grey squirrel  # anything you can name in plain words
sudo animal target woodpecker, squirrel, raccoon   # several at once, separated by commas
```

With several targets, the alert says which one it saw. That changes `TARGET` in `/opt/animal-alert/animal-alert.env` and restarts the service. Two optional settings in the
same file help with accuracy: `TARGET_HINT` (describe the animal, for example "small brown bat") and `SCENE` (what
the camera looks at, for example "a chicken coop door"). Woodpeckers, birds and feral hogs have built-in
identification cues; for anything else Claude goes by the name and your hint.

For animals much bigger than a bird (deer, hogs, dogs), also raise `DET_MAX_AREA`, which skips anything larger
than that fraction of the watch area. `DET_MAX_AREA="1"` switches the size limit off.

## More than one camera

One mini PC can watch several cameras. The first camera is the one in `animal-alert.env`. Each extra camera gets a
short name and its own small settings file, and runs as its own service:

```bash
sudo animal camera add garage          # creates /opt/animal-alert/cameras/garage.env and starts animal-alert@garage
sudo animal -c garage edit             # set SOURCE_URL (and ROI, CAMERA_NAME, TARGET if different); DRY_RUN="0" when happy
sudo animal -c garage snapshot push    # check the view and the watch area
sudo animal camera                     # list cameras
sudo animal camera remove garage
```

An extra camera uses the keys, recipients and timings from the main file and overrides only what its own file
sets, so each camera can have its own watch area and even its own target animal. Alerts name the camera. Put
`-c NAME` in front of any `bird` command (`log`, `hits`, `test`, `target`, `image`) to aim it at that camera.
Each camera costs about half a CPU core for 4K video decoding plus roughly 1 GB of memory. The cameras take turns
using the detector (about a tenth of a second per frame), so a small mini PC handles three or four.

## What you need

| | |
|---|---|
| Mini PC | Any x86 mini PC with **Ubuntu Server** (22.04 LTS or newer; tested on 26.04), 8 GB RAM, 10 GB free disk, wired Ethernet. Mini PCs usually ship with Windows; Ubuntu has to be installed first. |
| Camera | A Ubiquiti UniFi camera (or any camera with an RTSP stream) aimed at the wall |
| Pushover | A Pushover account for each person who gets alerts (one-time app purchase per phone platform after the trial), plus one *application token* |
| Anthropic API key | For the woodpecker check. A few cents on a busy day. |
| Tailscale | Free account, for remote access |

## Secrets never go in this repository

This repository is public. It contains **no** keys, tokens, camera addresses or remote-access credentials, and
none should ever be committed. Everything secret lives in one file on the mini PC,
`/opt/animal-alert/animal-alert.env` (readable only by the service account). `.gitignore` blocks `*.env`, key files
and the runtime folders. Tailscale sign-in happens in a browser, so there is nothing to store for it.

## Install

On the mini PC (keyboard and screen, or SSH from the same network):

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/btsubjectdata/animal-alert.git ~/animal-alert
sudo bash ~/animal-alert/install.sh
sudo bash ~/animal-alert/remote-access.sh        # remote access, see below
```

The installer creates a `animalalert` service account, a Python environment in `/opt/animal-alert/venv` (about
1 GB), downloads the MegaDetector weights, and starts the `animal-alert` service in **dry run** (it detects and
logs, but sends nothing). Then:

1. `sudo animal edit` and fill in:
   - `SOURCE_URL` - the camera stream (next section)
   - `PUSHOVER_TOKEN` - pushover.net → *Create an Application/API Token* (name it "Animal Alert")
   - `PUSHOVER_USER` - the homeowner's User Key. Several keys separated by commas work, so you can get the
     alerts too while testing.
   - `PUSHOVER_ADMIN_USER` - your own User Key, for "camera feed down" notes and snapshots
   - `ANTHROPIC_API_KEY` - console.anthropic.com → API keys
2. `sudo animal snapshot push` - grabs one frame and sends it to your phone, with the watch area outlined.
3. Set `ROI` so the outline covers the wall the bird attacks (see Tuning), and repeat step 2 until it does.
4. `sudo animal test` - test notification to the alert recipients.
5. `sudo animal edit`, set `DRY_RUN="0"`. It is live.

### The camera address (UniFi Protect)

In the Protect app or web page: the camera → **Settings** → **Advanced** (called *Streaming* in some versions)
→ switch on **RTSP** for one quality. *High* is best for small birds if the mini PC keeps up, *Medium* otherwise.
Protect shows an address like

```
rtsps://192.168.1.1:7441/AbCdEf123456?enableSrtp
```

Use the plain form of it: change `rtsps` to `rtsp`, `7441` to `7447`, and drop `?enableSrtp`:

```
SOURCE_URL="rtsp://192.168.1.1:7447/AbCdEf123456"
```

The address is the console's (Cloud Key, Dream Machine, NVR), not the camera's. The token is a password; treat
it like one.

**Moving to the house.** The stand-up camera and the homeowner's camera are different cameras on different
consoles, so the address changes. At the house: plug the mini PC into his network, enable RTSP on *his* camera in
*his* Protect, then from home run `sudo animal edit`, paste the new `SOURCE_URL`, and `sudo animal snapshot push` to
check the view and redo `ROI`. Nothing else changes.

## Remote access

`remote-access.sh` installs **Tailscale** and turns on Tailscale SSH. The mini PC makes an outbound connection
to your private Tailscale network, so it works behind the homeowner's router with **no port forwarding and no
changes to his network**, and nothing is reachable from the open internet.

```bash
sudo bash ~/animal-alert/remote-access.sh birdbox      # prints a sign-in link; open it and sign in to YOUR Tailscale account
```

Then, with Tailscale on your own computer:

```bash
ssh youruser@birdbox
```

Do these once, before the box leaves your house:

1. **Tailscale admin console → Machines → birdbox → Disable key expiry.** Otherwise it drops off after about
   180 days and someone has to visit it.
2. **BIOS: "Restore on AC power loss" → Power On**, so it boots by itself after a power cut.
3. Unplug it, plug it back in, and check that `ssh youruser@birdbox` works again without touching it. Try it from
   a phone hotspot too, which is the same situation as being on someone else's network.

The script also stops the PC from sleeping and turns on automatic security updates.

**Editing code from home.** Either VS Code with the *Remote - SSH* extension pointed at `youruser@birdbox`, or
change the code in GitHub and run `sudo animal update` on the box, which pulls and restarts.

## Day to day

| Command | What |
|---|---|
| `sudo animal` | service state, Tailscale state, counters, last lines of the log |
| `sudo animal log` | follow the log |
| `sudo animal hits` | today's detections (crop + verdict per visit, in `/opt/animal-alert/hits/`) |
| `sudo animal snapshot [push]` | one camera frame with the watch area outlined, saved to `/opt/animal-alert/snapshot.jpg`; `push` sends it to the admin phone |
| `sudo animal image photo.jpg` | run both stages on one picture |
| `sudo animal test [0\|1\|2]` | test notification at that priority |
| `sudo animal target [name]` | show or change the animal to alert on |
| `sudo animal edit` | edit the settings and restart |
| `sudo animal update` | pull the latest code, reinstall, restart |
| `sudo animal camera [add\|remove NAME]` | list, add or remove extra cameras |
| `sudo animal -c NAME <command>` | run any of the above for an extra camera |

Log: `/opt/animal-alert/logs/animal-alert.log` (rotated weekly).

The command used to be called `bird`, and that name still works. An install made under the project's old name
(`/opt/bird-alert`) is moved to the new names, with its settings and pictures, the next time `install.sh` or
`sudo bird update` runs.

## Tuning

All in `/opt/animal-alert/animal-alert.env` (`sudo animal edit`); `animal-alert.env.example` lists every setting.

| Symptom | Change |
|---|---|
| Bird is tiny in the picture, gets missed | Tighten `ROI` around the wall. `ROI="0.3,0.2,0.8,0.9"` means from 30% to 80% across and 20% to 90% down. Or `DET_IMGSZ="1280"`. Best of all, zoom or move the camera. |
| Missed a quick visit | `CONFIRMATIONS="1"` |
| Alerts for birds in a tree, not on the wall | `REQUIRE_ON_HOUSE="1"`, or tighten `ROI` |
| Wants to know about every bird | `sudo animal target bird` |
| False alarms | raise `MIN_CONF` to 0.9 or `DET_MIN_CONF` to 0.35; look in `hits/` to see what Claude said |
| Too many alerts for one visit | raise `COOLDOWN` (seconds) |
| Needs to be impossible to miss | `PUSHOVER_PRIORITY="2"` repeats until acknowledged and overrides Do Not Disturb |
| CPU too busy | `DET_IMGSZ="640"` |
| Night-time insects cause API calls | `ACTIVE_HOURS="06:00-21:00"` (the default in the example file) |

## Tests

```bash
python3 -m unittest -v tests/test_animal_alert.py
```

Covers the confirm/cooldown logic, feed-down notices, settings parsing, the watch area and active hours, Claude
reply parsing, the Pushover payload, pictures and ffmpeg frame reading. They need only `numpy` and `pillow`. The
detector model and the two online services are exercised on the box by `install.sh`, `animal image` and `animal test`.

## Ideas for later

- Listen for drumming on the camera's microphone as a second trigger.
- Train a small local woodpecker classifier on the saved crops, so no picture leaves the house.
- Trigger a deterrent (sound, sprinkler valve) on a smart plug when a woodpecker is confirmed.
