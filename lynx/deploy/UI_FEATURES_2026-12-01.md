# Picker feature integration — 2026-12-01

## Activation status

**Deployed and verified on Mac, Pi and Lynx.** This report describes the follow-up
feature update after the completed [Mac/Pi/Lynx sync](SYNC_2026-12-01.md).
Latest GitHub `main` is `c0b3496`, merged into local `main` as `97b08cd`.
The feature changes below are in the local working tree and installed runtimes.

The operator confirmed the robot was free, and fresh checks established released
control, an idle gateway queue and both arms reporting `DONE`. Activation
preserved that robot state and all protected placement/recovery records. No
deployment step cleared robot status, reset RAPID, homed the robot, or started a
picking batch. Final readiness was verified at 12:29 CET on 2026-12-01.

| Device | Reloaded process | Verification |
| --- | --- | --- |
| Mac | Dashboard PID 21126 | Ready, no error, fresh primary heartbeat, served JavaScript matches source |
| Pi | Worker PID 32300 | 105 source/assets and manifest verified; fresh secondary heartbeat |
| Lynx | Combined service PID 11049 | 43 Python modules and manifest verified; fresh tertiary heartbeat |

All three use the same calibration hash listed below. Pi and Lynx source backups
are `/home/kasun/picker-devices-20261113/ui-features-20261201/backup` and
`/state/cli-0.2.0/ui-features-20261201/backup`, respectively. Mac restart identity,
protected-state hashes and readiness receipts are in the workspace evidence
directory. Refresh the dashboard and take a fresh scan to populate the new cup
details before starting a new batch.

## Resulting picker behavior

- **Fewest neighbours first:** UI batch previews and dynamic replanning use the
  same candidate filter and ordering. Neighbours are source cups whose centres
  are less than 100 mm apart. A blocked source still counts as an obstacle;
  placed cups and cups assigned to the placement grid do not. Ties retain the
  existing confidence, then stable-ID order. Explicitly unsafe grips cannot be
  selected automatically or converted into a manually selected pick plan.
- **Obstacle-aware angle and aperture:** Each fresh observation computes the
  gripper angle and opening from its cup diameter and surrounding sources. The
  preferred opening is the measured diameter plus 40 mm, matching upstream's
  effective `pick_order` behavior; tighter scenes may reduce that margin to
  10 mm. Existing jaw-radius, cup-taper and clearance thresholds are retained.
  A safe handle-preferred orientation is retained when available.
- **Clearance matches the command:** Obstacle checks use the same rounded and
  clamped actuator conversion as the motion plan: a 75 mm closed jaw gap,
  0–25 mm actuator position, and 2 mm additional gap per actuator millimetre.
  Unknown diameter uses the existing full-open 125 mm gap. A measured cup that
  cannot fit with the minimum 10 mm opening margin is rejected. For example,
  a 65.2 mm measured cup requests a 105.2 mm gap and actuator position 15.1 mm.
  The measured opening is commanded before the approach in both the dual-arm
  and left-only plans.
- **Fresh scenes between cups:** The shared Mac/Pi/Lynx batch path waits for the
  complete accepted cup queue, captures again, updates source observations and
  placement evidence, then chooses the next cup. Added or removed cups can
  change the remaining order, angle and opening. A successor takes a fresh
  scan after draining inherited work. An accepted in-flight cup queue is not
  rewritten from a later image.
- **Managed Pi defaults:** The direct Python device-service path now preserves
  the workspace-refresh default rather than overriding it off. Camera-derived
  pick height is the default, with the explicit fixed-height option retained.
- **UI feedback:** Cup records expose neighbour count, diameter, requested
  opening, actual actuator position/jaw gap, angle, clearance and grip safety.
  The dashboard can explain the observed selection and opening. This is a
  preview of the current observation; a dynamic batch replans after each
  completed transfer.

Mac and Pi obtain observations through their Python perception paths. Lynx
uses its native perception worker and the same Python inventory, selection,
motion-plan and failover modules. The existing hardware-specific models remain
in use; this update does not claim identical detections from different models.

## Reset & home remains an administrative control

The upstream **Reset & home** action is available only in a live, standalone
controller with an installed `reset_home` hook. It requires explicit operator
acknowledgement and moves both arms. It remains unavailable through the shared
automatic-failover session: resetting RAPID and clearing the gateway queue is
not treated as an ordinary transferable cup operation. Preview mode sends no
reset or home request. Inspected shared-batch recovery retains its separate
existing route.

No Reset & home action or physical grasp was executed as part of this feature
validation or deployment.

## Preserved device state

The follow-up bundles contain application source/assets and the offline
verifier. They preserve the calibration established by the earlier sync:

`3c863e17876314206b7bd44c8c1a9c595ec1b5d7b1d045e0364ab41a582d4cf2`

Mac `bestExtended.pt`, Pi `best.pt`, and the Lynx INT8 NCNN model remain unchanged.
The already-installed Lynx native worker remains at
`/state/cli-0.2.0/mac-sync-20261201/candidate/lynx-ncnn-worker`, with SHA-256
`2cc6c097c50bc195b5414ad08056157b5df256ba3feca695ca9372408b035269`.
The existing optional-reference configuration is preserved, including the
absence of the previously mismatched fitted reference. No calibration,
reference, model, gateway binary or robot program is replaced by this follow-up.

The update guards hash calibration, reference, placement occupancy and
reservations, pending receipts, recovery records, and coordinator history
apart from heartbeat fields. Source files and their manifest are backed up
before replacement. Rollback is automatic only before requesting restart;
ambiguous readiness after restart requires inspection because a live worker
could already have accepted work.

Pi has 105 application source/assets in its installed manifest; Lynx has 43
shared Python modules. Ten Pi files and seven Lynx files changed. The Lynx installer
exited immediately after launching the updated service to release its own
memory before the unchanged 128 MiB native startup check. A separate verifier
then checked installed hashes, process identity, a fresh armed heartbeat, and
unchanged protected state. All activation checks passed.

## Validation completed

- **Selection and dynamic execution:** 179 tests and 8 subtests passed after the
  final actual-gap correction. This includes the real session, durable
  coordinator store and queue adapter with intercepted gateway requests for
  primary, secondary and tertiary roles. A scripted changing scene verifies
  pick X positions `680 → 500 → 400`, angles `180 → 90 → 180`, and actuator
  openings `7.5 → 7.5 → 22.5`, plus unsafe-grip exclusion and no stale-cup pick.
- **Grip and queue geometry:** The focused geometry/plan/queue checks passed
  282 tests and 272 subtests, including unknown diameter, actuator clamping,
  impossible openings and the normal 65.2 mm cup example.
- **Final Python integration checks:** 98 tests and 28 subtests passed.
- **Dashboard JavaScript:** All 218 tests passed.
- **Bundle review:** Prepared source hashes match the working tree; required
  inventory, `pick_order`, motion-plan, workspace and failover modules are
  included. The source-only updater was reviewed for idle guards, verified
  backups, protected-state checks, restart handling and external readiness
  verification.

These suites overlap and their totals should not be added together. They are
offline software checks; they do not establish physical clearance accuracy or
successful live picking on the updated services.

Plans, bundles, test logs and activation evidence are under the workspace's
`tmp/ui-features-20261201/` directory, outside this repository. `mac-result.json`,
`pi-result.json`, `lynx-result.json`, `final-health.json` and `feature-report.json`
record the successful verification. All three heartbeats advanced during the
final observation, and the dashboard's served `app.js` matched the local source.
