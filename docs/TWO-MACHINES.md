# Two machines on different networks (Mac and Windows PC)

Plain-language runbook. Goal: the Mac (coordinator) can reach the Windows PC's HERA worker even when they are on
different networks, with no router change and nothing open to the internet. Sections 1 to 8 get the network ready
and prove it with three checks; section 9 pairs the two machines (`hera worker pair`, then `hera pair`).

**Status:** never run on real hardware. Every step marked **UNCONFIRMED** is something no source we read states;
the smoke test in section 7 is how you find out. If a check fails, stop and send the output.

Where commands run: **PowerShell (admin)** = Windows, Start menu, "Run as administrator". **Ubuntu** = the WSL2 window
(see [SETUP-WINDOWS.md](SETUP-WINDOWS.md)). **Mac Terminal** = Terminal.app on the Mac.

## 1. The rule: never loopback

Always address a worker by its Tailscale name (for example `my-pc.tailnet-name.ts.net`) or its `100.x.y.z` Tailscale address.
Never use `127.0.0.1` or `localhost` for a worker: that always means "this same computer", so the Mac would be talking to itself.

## 2. Install Tailscale (once per computer)

Download only from Tailscale's official pages: https://tailscale.com/download (pick Windows, then macOS).

- **Windows PC:** install it on **Windows itself, never inside Ubuntu/WSL2.** Tailscale's page says: "it is recommended that
  users run Tailscale on the Windows host only, and not inside WSL 2" (https://tailscale.com/kb/1295/install-windows-wsl2).
  Running it in both places breaks traffic.
- **Mac:** install the Tailscale Mac app from the same download page.
- Sign in to **the same Tailscale account** on both. Use a personal email account (see section 8).

## 3. Windows 11 mirrored networking

The PC needs Windows 11 22H2 or newer and WSL2 in **mirrored** mode. The exact steps (`.wslconfig`, then `wsl --shutdown`) are
in [SETUP-WINDOWS.md](SETUP-WINDOWS.md), section 3, Option B. Do those first.

## 4. Allow inbound connections to WSL2 (Hyper-V firewall)

In mirrored mode Windows's Hyper-V firewall can block connections coming **in** to Ubuntu. Microsoft's networking page
(https://learn.microsoft.com/en-us/windows/wsl/networking) gives this command, run in **PowerShell (admin)**:

```powershell
Set-NetFirewallHyperVVMSetting -Name '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -DefaultInboundAction Allow
```

(`{40E0AC32-...}` is WSL's fixed ID in Microsoft's docs; copy it exactly.) This opens WSL2 to inbound traffic from anything
that can reach the PC, including your home network. Microsoft also shows a narrower per-port rule
(`New-NetFirewallHyperVRule ... -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -Protocol TCP -LocalPorts <port>`);
prefer it once you know the worker's port. Confirmed from Microsoft's page: the command text and "Windows 11 22H2 and higher".
**UNCONFIRMED:** that the Windows Defender firewall needs no extra rule for the Tailscale network; that this
command is enough for traffic arriving through Tailscale.

## 5. Find the PC's MagicDNS name

MagicDNS gives each machine a name: machine name plus your tailnet name ending `.ts.net`, such as
`monitoring.yak-bebop.ts.net` (https://tailscale.com/kb/1081/magicdns). Newer tailnets (created on or after 20 October 2022) have it on by default;
older ones turn it on under **DNS** in the Tailscale admin console. To read the full name: admin console, **Machines**,
click the PC. Write it down; the checks below call it `PC_NAME`. `PC_IP` is the PC's `100.x.y.z` address on the same page.

## 6. Reach the PC from the Mac

On the Mac Terminal, `ping -c 2 PC_NAME` should show replies from a `100.x.y.z` address. If ping fails but check 3 below works,
Windows is probably blocking ping (UNCONFIRMED); that is fine.

## 7. Smoke test: three checks

Run all three and send me any output that differs.

**Check 1: the Mac reaches a listener inside WSL2 through Tailscale.** (This is the big unknown: **UNCONFIRMED**. A Microsoft
issue reports mirrored mode may expose only loopback-bound services by default: https://github.com/microsoft/WSL/issues/11034.)

1. In Ubuntu: `mkdir -p /tmp/smoke && cd /tmp/smoke && python3 -m http.server 8765 --bind 0.0.0.0`
   Expected: `Serving HTTP on 0.0.0.0 port 8765 ...`. Leave it running.
2. On the Mac Terminal: `curl -m 10 http://PC_NAME:8765/`
   Expected: a few lines of HTML containing `Directory listing for /`.
3. Press Ctrl-C in Ubuntu to stop it.

- Pass: you see the HTML. Fail: `Connection timed out` or `Connection refused`. Say which. Do not try `localhost`.

**Check 2: the Mac's own `openssl` can make a P-256 certificate.** On the Mac Terminal:

```
cd "$(mktemp -d)"
/usr/bin/openssl version
/usr/bin/openssl ecparam -genkey -name prime256v1 -noout -out smoke.key
/usr/bin/openssl req -x509 -new -sha256 -key smoke.key -subj "/CN=hera-smoke" -days 1 -out smoke.crt
/usr/bin/openssl x509 -in smoke.crt -noout -subject
```

Expected: the first line starts `LibreSSL` (the version number is **UNCONFIRMED**; macOS has shipped 3.3.6 and similar). The last
line shows `hera-smoke` in the subject (LibreSSL prints `subject=/CN=hera-smoke`; OpenSSL prints `subject=CN = hera-smoke`).
No error text before it. Then, in the HERA folder: `hera doctor` should list `openssl ... can make an ECDSA P-256 key` under Good.

**Check 3: the MagicDNS name resolves on the Mac.** On the Mac Terminal: `dscacheutil -q host -a name PC_NAME`
Expected: a line `ip_address: 100.x.y.z` matching `PC_IP`. Nothing printed means the name did not resolve: check MagicDNS
is on (section 5) and the Tailscale app is signed in on the Mac.

## 8. Tailscale terms for personal use, and the fallback

- **Terms, one line:** Tailscale's pricing FAQ says the free plan "is only suitable for non-commercial use of Tailscale"; the Personal plan
  allows up to 6 users and unlimited user devices; a tailnet on a custom company domain "is considered business use"
  (https://tailscale.com/pricing). You told us this is personal use, so sign in with a personal email address, not an agency domain.
- **What Tailscale sees:** machine names and IPs, not HERA data.
- **Fallback: NetBird** (https://netbird.io/pricing). Its free plan lists "up to 5 users" and "100 machines"; the page says nothing
  about personal versus commercial use, so its terms are **UNCONFIRMED**, as is whether it works with WSL2 (use it on the Windows host
  only, same rule as Tailscale). Switch only if Tailscale does not work for you.

## 9. Pair the two machines

Do this after the three checks pass. Pairing makes each machine trust the other. Each machine makes its **own** key, and no
key ever travels: only public certificates and a one-time code move. You copy one line from the PC to the Mac.

**Step 1 (Ubuntu, on the PC): the worker config, once.** Save this as `~/.hera/worker.json` (replace `/home/YOU` with your
home folder; `echo $HOME` shows it). `host` `0.0.0.0` listens on every address; the coordinator always uses the Tailscale name.

```json
{"worker_id": "pc-1", "host": "0.0.0.0", "port": 8443,
 "cert_file": "/home/YOU/.hera/certs/worker.crt", "key_file": "/home/YOU/.hera/certs/worker.key",
 "coordinator_cert": "/home/YOU/.hera/paired-coordinator.crt", "coordinator_pin": "",
 "pairing_file": "/home/YOU/.hera/worker-pairing.json",
 "store_root": "/home/YOU/.hera/worker-store", "workspace_root": "/home/YOU/.hera/worker-work"}
```

`worker_id` must be the name you give the PC on the Mac in step 3. An empty `coordinator_pin` means "paired by
`hera worker pair`"; the Mac's certificate is written to `coordinator_cert` when pairing succeeds.

**Step 2 (Ubuntu, on the PC): turn pairing on.**

```
hera worker pair --address PC_NAME
```

Use the MagicDNS name from section 5 (or `PC_IP`), never `localhost` or `127.0.0.1`: HERA refuses them. The first time, this
makes the PC's key and certificate in `~/.hera/certs` (the key is readable only by you and never leaves the PC). It prints
one line like this (yours differs):

```
hera-pair:1 address=my-pc.tailnet-name.ts.net:8443 fingerprint=3f9a...e21c code=7K4Q-9XM2-PD8F-3WTH
```

Then start the worker program if it is not running, and leave it running:

```
python3 -m hera.worker.server --config ~/.hera/worker.json
```

Expected: `listening 0.0.0.0:8443` and `hera-worker: pairing mode on for ... s`. While pairing mode is on (at most 10
minutes) the worker answers only the pairing message.

**Step 3 (Mac Terminal): pair.** Paste the whole line inside single quotes:

```
hera pair pc-1 'hera-pair:1 address=my-pc.tailnet-name.ts.net:8443 fingerprint=3f9a...e21c code=7K4Q-9XM2-PD8F-3WTH'
```

Expected: `paired with worker pc-1 (certificate 3f9a...)`. The PC prints `hera-worker: paired with a coordinator`.
Then `hera worker probe pc-1` should describe the PC. What happens underneath: the Mac first checks that the PC's certificate
matches the fingerprint in the line, **before sending anything**; then it sends the code and its own public certificate (making
its key in `~/.hera/certs` the first time). The PC checks the code, remembers the Mac's certificate, and the code is used up.
From then on every connection is checked both ways.

**If it fails**

- `does NOT match the fingerprint`: nothing was sent. You pasted a line from another computer, or the address reaches a
  different machine. Run step 2 again and copy the line exactly.
- `the code was wrong`: check the line. After 3 wrong codes pairing locks; run step 2 again for a new code.
- `the code expired` or `the worker was not reached`: the code lasts 10 minutes and works once. Check the worker program is
  running, then run step 2 again.
- `replace REPLACE-WITH-WORKER-ADDRESS`: you ran step 2 without `--address`; put the PC's name in the line, or run step 2 again
  with `--address`.

The code is never stored on the PC (only a scrambled form, deleted when the worker program reads it) and is never written to
any HERA log. Treat the line like a one-time password anyway: do not post it anywhere.

## 10. DACP training status

Pairing proves only that the coordinator can identify a worker; it does not prove training works on these machines.
The current `hera dacp` commands and the fake-backend workflow are described in [DACP.md](DACP.md). No live Mac or
Windows/WSL2 training run has been verified. Real MLX and CUDA/PyTorch trainer backends, worker capability/yield
scheduling, and `hera dacp preflight --emit-layout` remain open. Use the fake backend only to exercise CI plumbing;
it does not measure GPU performance or model quality. Record any future Mac, WSL2, or GPU checks in
`docs/dev-notes/LIVE-DEVICE-LEDGER.md`.

## Unconfirmed list (everything to watch)

1. A WSL2 listener is reachable through the host's Tailscale address (check 1).
2. The Hyper-V command alone is enough; no extra Windows Defender rule is needed.
3. The Mac's LibreSSL version and exact output text (check 2).
4. Ping replies from the PC (Windows may block them).
5. NetBird terms and WSL2 behaviour.
6. Pairing (section 9) end to end on the real Mac and PC: only tested on one machine so far.
