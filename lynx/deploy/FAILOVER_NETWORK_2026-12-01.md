# Pi network and failover heartbeat repair — 2026-12-01

## Outcome

The Pi and Lynx services are running with fresh `armed` heartbeats after the
network and status-reporting repairs. This follows the
[feature deployment](UI_FEATURES_2026-12-01.md). Priority remains
Mac/primary **300**, Pi/secondary **200**, Lynx/tertiary **100**.

All three devices had fresh `armed` heartbeats at **12:20:57 UTC**. The Pi's
no-motion priority-200 acquire/release check passed. The shared run remains
blocked: an operator must inspect and resolve it through the existing recovery
flow before confirming another batch. This work does not establish an
end-to-end physical unplug test or a successful robot pick.

## Confirmed causes

1. **Unreachable configured endpoints.** The Pi had Ethernet address
   `169.254.125.202/16` and only a link-local route, while its worker launcher
   used `192.168.125.20` for both gateway and coordinator. Those endpoints were
   unreachable. The Pi process remained alive, waiting for its old accepted
   queue receipt, while Lynx could reach the gateway and take control.
2. **Repeated DHCP failure.** NetworkManager's `netplan-eth0` profile used
   automatic DHCP. Its journal showed repeated `ip-config-unavailable`
   failures after about 45 seconds, followed by roughly five-minute retries
   that disabled the interface. During diagnosis, only the Pi's Lynx switch
   port `eth10` (Pi MAC `2c:cf:67:32:b1:c7`) was cycled; it was re-enabled and
   verified forwarding. The operator rebooted the Pi once.
3. **Stale active status.** Served standby workers sent a heartbeat before
   entering synchronous execution but did not refresh it throughout a long
   run or receipt wait. This made a live, disconnected Pi appear stuck on its
   old `active` heartbeat. Gateway lease priority itself was correct.

## Installed changes

- Pi `/etc/netplan/99-picker-ethernet.yaml` now disables DHCPv4, retains
  `169.254.125.202/16`, and marks the interface optional. Netplan generation,
  NetworkManager reload and reapply completed. The profile reported manual
  addressing and connected state `100`, stable for more than five minutes.
  The system configuration backup is
  `/root/picker-network-backup-20261201`.
- Pi `start-armed-worker.sh` now uses gateway
  `http://169.254.219.127:8000` and coordinator
  `http://169.254.219.127:8092`, both verified reachable from the Pi.
- Shared `failover_workflow.py` now refreshes active served-worker heartbeats
  on an independent status thread. It preserves waiting/configuration-mismatch
  reports, serializes heartbeat writes, and stops the thread during shutdown.
  It does not schedule work, acquire control, or change accepted-queue handling.
  The Mac primary monitor's behavior remains unchanged; local shared source
  also contains the fix.

The installed workflow SHA-256 on Pi and Lynx, including their manifest entries,
is `dc5bf38d79e88dcd4c0ab18c9e8b69d5a47d1a89ff5e8d1a1df2bb6eef546fdb`.
Verified process IDs were Pi **5402** and Lynx **19910**.

## Validation and preserved state

The new heartbeat tests and existing failover workflow suite passed:
**104 tests**. Coverage includes both served roles, blocked active work,
heartbeat transport failure/recovery, shutdown, return to armed status, and
preservation of waiting/configuration-mismatch status.

On the Pi, the actual `QueueRobotClient.try_begin_standby()` acquired control
as `secondary` with priority **200**, and `end_standby()` released it. The check
sent **zero robot commands** and preserved the gateway queue and shared history.

Activation required free gateway control, both arms reporting `DONE`, a
terminal shared run/head, and an unchanged accepted/completed gateway queue.
Final verification preserved the blocked shared run, its `not_submitted` head,
and the previous completed tertiary queue. No motion, robot reset, queue
cancellation, or recovery acknowledgement was issued by the deployment.

After reconnecting, the Pi runtime legitimately reconciled its old pending
receipt and robot recovery journal. Its local receipt remained `done` and
`recovery_required` became `false`; this did not clear the shared blocked run.
Placement-grid and calibration contents remained unchanged. Pi and Lynx
retained the shared calibration SHA-256:

`3c863e17876314206b7bd44c8c1a9c595ec1b5d7b1d045e0364ab41a582d4cf2`

Models were excluded from this repair. The Lynx native worker remained unchanged
with SHA-256
`2cc6c097c50bc195b5414ad08056157b5df256ba3feca695ca9372408b035269`.
The Lynx installer exited immediately after restarting its service so native
startup readiness could be checked without retaining the installer's memory.

Source/launcher backups are:

- Pi: `/home/kasun/picker-devices-20261113/failover-network-20261201/backup`
- Lynx: `/state/cli-0.2.0/failover-network-20261201/backup`

Diagnosis, installation, network checks and final health evidence are in the
workspace's `tmp/failover-pi-20261201/` directory, outside this repository.
