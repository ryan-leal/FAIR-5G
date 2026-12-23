# A2 diagnostic: the ~200 ms waits are stalls of the shared NGAP SCTP association (2026-12-22)

> **Correction (2026-12-22, later the same night, branch `feat/a2-second-gnb`,
> `measurements/2026-12-22_a2_gnb2/`):** the 200 ms delayed SACK is set by
> **Open5GS itself**, per socket (`spp_sackdelay`, SCTP_PEER_ADDR_PARAMS,
> default 200 ms), which overrides `net.sctp.sack_timeout`. Setting the
> sysctl to 10 ms in the AMF at container creation left the stalls at
> 200–209 ms; setting `spp_sackdelay: 10` on the AMF's NGAP server made them
> 11 ms and the victim's t_pdu dropped from ~213 to ~22 ms. Read "kernel
> delayed SACK / sack_timeout" below as "Open5GS's delayed SACK".

Question (review of the preliminary result, finding 1): under the storm the
victim's t_reg rises but t_reg + t_pdu FALLS (235 → 143 ms), and t_reg never
exceeds ~231 ms. Is the "slowdown" a ~200 ms wait that moves?

Method (`scripts/a2/diag_sctp.sh`, passive, nothing changed): fresh env
`--ues-per-slice 1,2`, `tcpdump -i any sctp` inside the gNB's network
namespace (the N2 association gNB 10.33.33.19 ↔ AMF 10.33.33.9:38412), 4
victim cycles without attack, then 200 attackers / 10 s (20 reg/s) and 4
cycles. `net.sctp.sack_timeout` = 200 ms in both the gNB and the AMF netns
(`meta.txt`). Code: 7eddd2c plus the uncommitted review fixes
(`a2_dirty=5`). The attacker container had no default route
(`atk_routes.txt`: on-link only), and the storm still worked.

Analysis: `scripts/a2/sctp_windows.py` (`sctp_windows.txt`). A "stall" is
≥ 50 ms of silence on the association ended by a SACK-only packet that the
other side answers within 1 ms with DATA it was holding.

| block (20 s) | stalls | gap (min/median/max) | time stalled | who |
|---|---|---|---|---|
| i0 | 4 (one per victim cycle) | 200 / 203 / 207 ms | 0.8 s (4 %) | AMF SACKs late, gNB holds DATA |
| storm 20 reg/s | **73** | 200 / 203 / 209 ms | **14.9 s (75 %)** | the same |

Per victim cycle (`sctp_windows.txt`):

- **i0, PDU session window (~200 ms):** silence, then the AMF's SACK, then
  0.0 ms later the gNB sends two DATA chunks bundled. The gNB holds its next
  NGAP message until its previous one is acknowledged, and the AMF delays
  the SACK by `sack_timeout`. This is the Nagle + delayed-ACK interaction,
  on SCTP. It is the t_pdu of ~214 ms without attack.
- **storm, registration window:** e.g. cycle 1: 164 ms of silence, AMF SACK,
  gNB DATA DATA. The victim's Initial UE Message waited in the gNB's send
  queue behind a stall caused by the attackers' traffic on the SAME
  association.

Conclusion:

- The inter-slice effect seen in `2026-12-22_a2_prelim` is real coupling:
  slice-1 signalling delays slice-2 registration. But its mechanism is the
  **transport of the shared gNB's N2 association**: the UERANSIM gNB does not
  send while data is unacknowledged, and the kernel uses a 200 ms delayed
  SACK. It is not AMF processing. The AMF used ~6 % of a CPU.
- The effect is bounded by one stall (~200 ms), hence the t_reg ceiling of
  ~231 ms.
- Under the storm the association is rarely idle long enough for the
  "PDU session" stall, so t_pdu shrinks. Hence the fall of t_reg + t_pdu.
- With the attackers behind a second gNB (own association) this coupling
  should disappear. Then the core (AMF/AUSF/UDM/UDR/MongoDB) can be measured
  on its own.
- The shared-gNB variant is a legitimate finding in itself (cells shared by
  slices share one N2 association), but it is an emulator/transport property
  (UERANSIM's SCTP use, kernel default `sack_timeout`) and must be reported
  as such.

Not done: proving it by removing the cause (SCTP_NODELAY in the gNB, or a
lower `sack_timeout` set when the containers are created). Changing
`sack_timeout` on a running container does not affect the existing
association (the value is copied when the socket is created). That would
change the emulator, so it was left for a decision (`notes/perguntas.md`).

Files: `ngap.pcap.gz` (snaplen 256), `sctp_windows.txt`, `victim_{i0,storm}.csv`
and cycle logs, `run.log`, `meta.txt`, `*_start.t`/`*_end.t` (block windows).
