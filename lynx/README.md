# Run the command-line cup picker on Lynx

This managed CLI belongs to the enhanced UI/shared-controller workflow. It is
separate from the V4 capture workflow in
`capture_and_detect/capture_and_detect.py`. The combined browser profile uses
`web_app.py` and `picker_workflow.py`; it does not import that terminal workflow.
In the repository, both entry points share the normal smooth dual-arm plan in
`handover_plan.py`. See the
[entry-point guide](../capture_and_detect/README.md).

The `cli` profile uses the **existing C++ gateway on port 8000** and adds a
command-line picker. The gateway remains the sole OAK camera and robot connection
owner. One persistent C++ process runs NCNN segmentation, object-depth geometry
and placement-grid assessment. A small Python process retains the shared
selection, motion sequencing, stop, confirmation, placement records and recovery
logic; its only third-party Python dependency is `requests` and its dependencies.

This profile has no browser UI, Python OpenCV, NumPy, DepthAI, PyTorch,
Ultralytics, FastAPI or Ollama. Native OpenCV **core and imgproc** are still linked
into the C++ worker. The Mac dashboard stays on the Mac; do not operate two live
controllers against the robot concurrently.

**Installed package: 0.2.13.** Native Lynx supports finite camera-refreshed
batches and tertiary queue standby. Its installed files and offline workflow
were verified on Lynx. The dashboard service is online with its controller
inactive; automatic standby has not been armed. The gateway still retains a
failed `left_park` queue requiring inspection before takeover. See the
[2026-11-20 queue update](deploy/QUEUE_FAILOVER_UPDATE_2026-11-20.md) for launch
commands, package identity and validation limits. The
[2026-11-19 rollback report](deploy/CAMERA_ROLLBACK_2026-11-19.md) describes the
previous 0.2.10 installation.

The historical **0.2.10** update installed the complete smooth handover plan. It
buffers all dual-arm movements as paths, uses straight-line motion near the cup,
and overlaps arm movements at the pick, handover approach and separation stages.
The earlier 0.2.9 package blended only some movements; its
`handover_motion=blended_path` status did not identify the complete plan. See the
[2026-11-19 smooth handover update](deploy/SMOOTH_HANDOVER_UPDATE_2026-11-19.md)
for package identity and validation scope. Its installed files passed offline
checks on Lynx. No live capture or robot movement was performed for that update;
that historical report does not establish the current installed runtime.

The [2026-11-17 workflow update](deploy/WORKFLOW_UPDATE_2026-11-17.md) records the
historical 0.2.9 installation and state-preservation checks. The
[2026-11-13 CLI validation report](deploy/CLI_CHECK_2026-11-13.md) records historical
0.2.5 camera and memory checks; it does not validate physical picking or 0.2.10.
The older combined
Python gateway/dashboard profile remains available as `--profile combined`;
its [2026-11-06 measurements](deploy/LIVE_CHECK_2026-11-06.md) concern that older
profile, not this command-line runtime.

## Prepare the model and persistent state

Run preparation from the repository root on the development machine, using its
existing image-processing environment. Those preparation dependencies are not
installed in the command-line runtime. Build and packaging steps are in
[deploy/README.md](deploy/README.md).

Select an actual NCNN export with `model.ncnn.param`, `model.ncnn.bin`,
`metadata.yaml` and classes in their export index order. For a **640 INT8 export**
that does not already have its validated manifest:

```sh
python -m lynx.prepare_model "$MODEL_DIR" \
  --input-size 640 --classes-file "$MODEL_DIR/classes.txt" --precision int8
```

Use the export's real resolution and precision. A manifest flag does not resize
or quantize a model. Existing manifests and parameter/weight hashes are checked
at startup; preparation refuses to overwrite an existing manifest.

The current placement profile contains six 90 mm cells: **P2–P4 and P8–P10**,
outside the tray. Both rows use X=350, 450 and 550 mm, at Y=−260 and
−380 mm, with flange Z=230 mm and a 290 × 210 mm bounding footprint. P1 and
P7 have been removed, with their former records retained in the migration
backup; P5, P6, P11 and P12 also remain absent. Surviving coordinates and
occupancy/reservation records are preserved. Fresh scan evidence is required
before new placement; a layout change never acknowledges interrupted motion.

Keep this layout and `calibration_grid.json` identical across devices. The current
hand-eye profile uses nominal ±30 mm table checks **without a frozen reference
sidecar**. Do not install an earlier reference beside it. If a frozen reference
is explicitly used for another profile, it must match calibration, intrinsics,
layout, cell size and table height; moving a cell invalidates that identity.

For hand-eye files with a nonidentity `depth_scale`/`depth_offset`, rebuild the
Linux native worker with depth-calibration capability version 1 (worker 2.1 or
later). The Python adapter rejects an older worker before sending inference or
placement requests with that mapping. Updating Python files alone is insufficient.
Validate the calibration against a clear table before installing it; preserve the
supplied tag offset and raw depth images. Refit a reference only when explicitly
using a frozen-reference profile.

Create a new state directory from the currently inspected deployment state:

```sh
python -m lynx.prepare_state \
  --state-dir "$NEW_STATE_DIR" \
  --calibration calibration/calibration_grid.json \
  --placing-grid capture_and_detect/placing_grid_outside_tray.json \
  --external-gateway-token-file "$PRIVATE_GATEWAY_TOKEN_FILE"
```

The token file must contain the **existing gateway's token**, be a private regular
file (for example mode 0600), and not be a symlink. Do not put the token in a command
line, source file or image. Local preparation creates `gateway-token` with mode
0600 on a POSIX filesystem; it does not create a second gateway registry or
dashboard password. The actual Lynx `/state` SD filesystem is **VFAT**, which
cannot enforce POSIX 0600 permissions. On that target, access follows the WeOS
application/mount access configuration; `chmod` does not isolate the token from
other applications with access to the same storage.

Preparation copies calibration/grid bytes unchanged and preserves occupied/reserved
placement records. A supplied or automatically discovered reference is validated
before writing and copied unchanged; the current nominal profile has none.
A new state directory starts with recovery required. It does not certify that a
previous host's movement finished. Preserve the old state and recovery history;
after inspecting the robot, use the explicit recovery procedure. Reuse the same
state directory for later restarts; preparation refuses an existing directory.
Mount persistent SD storage at `/state`, with this deployment under
`/state/cli-0.2.0`. Package updates reuse this path; a package update must not
reinitialize or discard existing state. Keep captures, grid and recovery journal off the RAM-backed
container filesystem.

## Start and use the picker

The current source supplies the finite, camera-refreshed workflow below. Do not
replace or restart an application while an operator is using its live CLI.

Connect to the configured Lynx application:

```sh
ssh admin@192.168.125.20
```

At the WeOS prompt, enter `app-hosting`, then `show app cuppicker`. If the app
is stopped, run `start cuppicker`; then run `attach cuppicker`. The configured
application stays idle until you start the picker below. Existing credentials
and persistent state are already copied; no new token approval is pending.
The WeOS configuration was saved with `copy run start`. The picker has autostart
disabled and must be started manually; a device reboot has not been tested.

Inside the prepared application container, `/start.sh` supplies the packaged
model and worker. The gateway must already be running and reachable through the
container's configured network; loopback only reaches it when that network
arrangement exposes the gateway there.

Camera/model/grid check, saving one single-observation scan and then exiting:

```sh
/start.sh --gateway http://127.0.0.1:8000 \
  --state-dir /state/cli-0.2.0 --scan-once
```

`--scan-once` sends no motion and **does not reconcile, release or reserve any
placement records**. It saves capture/audit files. It cannot be combined with
`--live` and does not acknowledge recovery.

Interactive dry run:

```sh
/start.sh --gateway http://127.0.0.1:8000 \
  --state-dir /state/cli-0.2.0
```

Explicit live operation, after checking the saved images, coordinates and robot:

```sh
/start.sh --gateway http://127.0.0.1:8000 \
  --state-dir /state/cli-0.2.0 --live
```

Ordinary interactive startup performs no robot movement. A nonblocking process
lock (`picker-native.lock`, using `flock`) allows only one native runtime to load
a worker for a state directory. The lock is released when the process exits;
do not delete the lock file to bypass it. This does not exclude a controller on
another machine or using another state directory. Device handoff and recovery
guards still apply; close an ordinary Mac controller before manual live use.

For automatic takeover after cloud and Pi relinquish control:

```sh
/start.sh --gateway http://127.0.0.1:8000 \
  --state-dir /state/cli-0.2.0 --live --standby
```

This mode reads `/state/cli-0.2.0/tertiary-token`, or the private regular file
selected with `--token-file`. It requires the gateway's existing `tertiary`
identity at priority **100**, behind cloud **300** and Pi **200**. State
preparation does not create that identity or token. Keep credentials out of
commands, source and packages. Standby cannot be combined with `--scan-once`.

Standby waits for its lease and for an already accepted gateway queue to finish.
It does not replay that cup, retry an uncertain queue submission, or clear failed
or cancelled queue history automatically. After confirmed release and clearance,
it completes the existing right-via parking tail if needed, captures a fresh
scene and runs one finite batch. Unknown movement or gripper state requires
inspection. The batch retains its lease during camera work, picks and final
Home; lease loss prevents further submissions without cancelling an accepted
cup. The primary/cloud and Pi runners must also use the updated
`capture_and_detect/capture_and_detect_que.py`, which retains its lease across
the entire batch. Older copies release control between cups and can invite an
unwanted takeover while the primary is still healthy.

Ctrl+C in standby exits without cancelling the accepted gateway queue; that cup
may finish independently. Ordinary interactive CLI Stop and quit behavior stays
as listed below. Standby is a single takeover batch, not a continuous watcher.

| Command | Result |
| --- | --- |
| `scan` | Capture and assess the scene once; no movement |
| Empty Enter | Ignore; no camera check or movement |
| `list`, `show 2` | Inspect cups in the current capture |
| `goto 2` | Pick only cup 2, hand it over, place it, park clear and refresh the scene |
| `goto all` | Preview the available batch; `confirm <code>` starts the finite camera-refreshed batch |
| `start` | Scan and preview a batch; still requires confirmation |
| `hover 2` | Approach above cup 2 using its saved scan coordinates |
| `status`, `robot status` | Application state, or refreshed gateway/controller state |
| `home right`, `home left`, `home both` | Preview a supported Home action |
| `confirm-home <code>` | Confirm the inspected return path and execute that Home proposal |
| `stop` or `halt` | Latch the stop and request the gateway's software stop |
| `cancel` | Discard a proposal; does not stop dispatched motion |
| `reset` | Acknowledge recovery after inspection; sends no movement |
| `quit` | Exit; active work receives a software-stop request, with no automatic home/resume |

Home, gripper controls, status and software Stop use the original `main` gateway
API and its ordinary control lease. `home both` returns the right arm first,
then the left, with the existing confirmation and completion checks. Home and
gripper commands require RAPID running, motors on and AUTO; no native controller
profile or collision-status endpoint is required. The dashboard does not offer
program reset, initialization or collision acknowledgement. Those remain
separate operator tasks. Software Stop still depends on the gateway/controller;
use the physical stop when immediate stopping is needed. Lease expiry does not
stop an already active RAPID movement.

## Motion and finite camera-refreshed batches

The CLI uses the shared controller and the normal `smooth_dual_arm_v1` plan.
Each native cup uses 19 jobs, including 12 buffered paths. Left approach/grip overlaps
right preparation; left handover approach overlaps right positioning beside it.
After confirmed right grip and left release, the arms separate together before
the right turns the cup over. Each cup finishes placement before the next starts;
the smooth branch's simulation-only inter-cup overlap is not used. Both grippers
start and finish open. Before the next capture, the left uses the existing left
park target and the right retracts 80 mm above placement, then goes to its
existing right-via target. These are the normal plan's parking targets. The
batch does not send the arms Home between cups. Defaults are:

| Setting | Value |
| --- | --- |
| Dual-arm travel TCP height | 250 mm; the 159 mm gripper offset makes the flange target 409 mm |
| Left-only travel TCP height | 250 mm; flange target 409 mm |
| Fixed picking TCP height | 70 mm |
| Opening allowance | Measured base diameter + 70 mm, through the existing gripper conversion/checks |
| Ordinary travel speed | 250 mm/s |
| Path acceleration / ramp | 60% / 40%; turnover acceleration 30% |
| Carrying acceleration limit | 1.5 m/s² |
| Intermediate path blends | 10 mm; receiving corner 3 mm; final targets stop exactly |
| Home speed when requested | 200 mm/s, subject to an explicitly selected lower speed cap |
| Camera-derived picking height | Off; `--camera-z` explicitly selects the existing measured-height policy |
| Manual object-depth samples | Up to five distinct frames; `--depth-frames` accepts 1..9 |
| Between-cup depth samples | Three, extended to five only when source-base depths disagree or are missing |
| Normal scan | One full YOLO/perception pass |
| Placement evidence | Fresh workspace and grid assessment after each completed cup |
| Batch completion | Workspace observed empty: Home once, right then left, and finish |
| Full placement grid | Wait and refresh while stationary; no Home while source cups remain |
| Observation expiry | No age deadline; `--max-result-age` remains an accepted compatibility argument |

`--speed` selects a different travel speed through the existing plan limits. An
explicit setting previously used in the Mac UI is not automatically imported.
With `--camera-z`, the pick TCP uses the measured base Z minus 30 mm with a
40 mm floor. Object depth uses the V4 mask-depth rule and available positive
samples; the removed core/spread rejection does not block cup selection.
Manual scans preserve their configured depth burst and observation count.
Between-cup refresh always takes one RGB observation: two fresh depth-only
frames followed by one matched RGB/depth pair, with exactly one inference.
If any source cup base lacks a positive depth in those three frames or its
depth range exceeds 3 mm, two additional depth-only frames extend the geometry
using the same segmentation. Bases already inside placement cells do not
request this extension. The initial matched pair remains the saved image and
raw grid evidence, even when later depth samples refine object coordinates.
The saved destination evidence must be clear; placement reservations and
recovery remain part of execution. This path requires a matching native worker
advertising `adaptive_depth_version: 1`; a stale binary is rejected before
camera acquisition. The sampling rule applies independently of manual
`--depth-frames` and scan-observation settings.

After each completed cup, the native CLI and managed native service capture the
workspace and grid again, update cup selections and reconcile grid occupancy.
A batch uses that observation to choose its next cup and destination. If the
grid is full, it waits and refreshes with the arms parked until a destination
becomes available. It does not go Home merely because the grid is full or a
remaining source cup cannot be picked. An observed empty workspace ends the
batch with Home once, right then left; it does not continue watching for new
cups. A single-cup selection still executes only that cup, then refreshes the
scene and returns control to the operator without automatic Home.

Confirmation expiry, Stop, control-lease checks, placement reservations and the
recovery journal remain. Fresh live scans remove stale grid reservation markers,
including after a failed handover. Unknown visibility keeps a location
unavailable. Scanning does not acknowledge robot recovery, and grid bookkeeping
changes do not interrupt an active handover.

The V4 `capture_and_detect.py` and standalone desktop `picker_workflow.py`
terminal retain their existing capture workflows. The finite native policy is
selected in `lynx/picker.py` and `lynx/runtime.py`. The
[rollback report](deploy/CAMERA_ROLLBACK_2026-11-19.md) records verification of the
restored installed package; the earlier deployment reports remain historical.

Full-scan native grid assessment preserves cup-to-cell ownership, connected depth groups,
cup-edge uncertainty, visibility and other-object checks. Oversized cup masks or
group crops above 262,144 pixels, or aggregate decoded cup masks above 8,388,608
pixels, fail the assessment before unbounded geometry allocation. They never
silently clear a destination.

On Linux, startup requires 128 MiB of additional verified headroom from the host
and visible shared cgroup hierarchy before loading the model. A measured
shortfall is rechecked for **up to five seconds**, at 0.2-second intervals; the
128 MiB requirement is unchanged and no model starts during that wait. Unknown
or unreadable memory accounting fails immediately. A passing snapshot does
not reserve memory or prove that later camera/model peaks fit. Keep capture files
on persistent storage and monitor available disk space; archive them only while
idle, preserving placement and recovery records.

The deployed 0.2.5 camera-only check took **23 s**, including startup and saving.
Sampled shared usage reached **218.07 MiB** against a **242.50 MiB** limit; the
picker application sampled peak was **155.60 MiB**. No memory-event counter
increased. The unchanged 128 MiB startup guard passed at **128.8 MiB** visible
shared headroom. These are one run's samples, not worst-case bounds or physical
picking validation. The report retains the historical 0.2.4 three-observation
43/41-second results separately; its second run restarted only the picker
process inside the same container.

## Model sensitivity and validation

INT8 reduces model size and can reduce inference memory, but it does not shrink
the gateway, raw camera frames or all application memory by the same factor.
In the saved-frame Mac comparison, matched FP32/INT8 observations differed by up
to **8.07 mm in Euclidean robot XYZ**. Small segmentation changes can select
different depth pixels, so mask agreement alone does not prove grasp agreement.
That comparison is not physical picking validation or a general accuracy bound.
Keep the FP32 baseline and check the actual cup-base depths and proposed XYZ
before adopting the INT8 candidate live.

The native placement implementation matched every returned slot/evidence field
on 266 saved full-resolution frames under the seven-cell profile. The final
standalone Mac replay had a 0.164 s median and 47.61 MiB peak RSS. Synthetic
placement tests and helper-level ownership/shared-pixel comparisons also passed.
These measurements exclude the loaded NCNN model, Python controller and gateway;
only combined target measurements can establish deployment headroom.

## Dependencies and attribution

The command-line image keeps the NCNN, OpenCV and nlohmann/json license texts in
`/usr/share/licenses/lynx-picker/`; nlohmann/json 3.12.0 is vendored with its MIT
license and [source/hash record](native/vendor/nlohmann/README.md). The Python
HTTP dependencies retain their wheel metadata/licenses. Build inputs and runtime
wheel hashes are recorded in the staged source manifest and lock file.

The native postprocessing reference is Ultralytics 8.4.166, documented with source
links in [native/README.md](native/README.md). Preserve the selected model's
training/export provenance, license and attribution with the release. Dependency
license files do not establish a license for model weights; the context preparer
copies only the explicit model files listed in its manifest contract.
