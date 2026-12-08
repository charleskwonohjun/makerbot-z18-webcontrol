# MakerBot Replicator Z18 — Web Control, Root SSH and Firmware Patches

**English** · [한국어](#한국어)

Complete browser-based control of a **MakerBot Replicator Z18**, plus the
reverse-engineering notes, firmware modifications and slicer tool-chain that keep
this discontinued large-format printer in productive use.

* Every function of the printer from a web page: motion, heating, filament,
  levelling, printing, queue, Wi-Fi, camera, statistics, maintenance.
* A **live mirror of the printer's LCD with a virtual jog dial**, so the physical
  dial is no longer required for anything.
* A documented, reproducible way to obtain **root SSH** on the stock firmware
  (no flash) and, as a fallback, a **custom firmware image builder**.
* Source-level patches and settings overrides for the firmware's Python
  service (`kaiten`) that fix the failure modes a 10-year-old unit develops.
* A modern slicer path: **OrcaSlicer → `.makerbot`**.

Author: **Charles KWON OhJun** <charleskwonohjun@gmail.com>
License: **MIT** for everything written for this project (see [LICENSE](LICENSE)).
Third-party material is listed in [NOTICE](NOTICE) and in § 9 below; in
particular the printer firmware is **Copyright © MakerBot Industries, LLC** and
is not redistributed here.

---

## 1. Background and motivation

The Replicator Z18 (2014) is a 300 × 305 × 457 mm enclosed printer with a solid
frame and a heated chamber. Its software side has not aged as well:

| Component | State today |
|---|---|
| Firmware | Last release **2.6.3.736 (May 2023)**. No further maintenance announced; the product line is discontinued. |
| MakerBot cloud / account services | Shut down. The desktop app reports *unauthenticated* for a local printer. |
| MakerBot Print (slicer) | Frozen; toolpath quality is well behind current slicers. |
| Hardware | On my unit the **jog dial** — the only input device on the machine — physically failed. On this printer every confirmation (authorise a PC, load filament, clear the build plate, allow a firmware update) is a dial press, so a dead dial is a dead printer. |

Replacing the printer was not an attractive option; the mechanics are fine. The
alternative was to treat the firmware as what it is — a Linux box running a
readable Python service — and to move every interaction to a web page. Since the
work had to be done anyway, the goal was widened from "work around the dial" to
"operate the whole printer remotely, with nothing left that needs a hand on the
machine".

## 2. How the printer was opened up — the sequence of steps

Each step below was required for the next one. The details are in `docs/`.

1. **Protocol.** The printer speaks JSON-RPC 2.0 over TLS on port 12309
   (unframed objects on the socket, ~120 methods). It was mapped from the
   firmware's own sources once a shell was available, and from the official
   client's traffic before that. → [docs/05-internals.md](docs/05-internals.md)
2. **Authentication without the cloud.** `authorize(username, local_secret)`
   without a MakerBot token is the account-less flow the LCD setup wizard uses.
   It still works: the LCD asks once, the printer returns a `local_code`, and
   every later connection uses `reauthorize` with no button at all. That single
   press is the only physical interaction this project ever requires.
   → [docs/01-firmware-ssh.md](docs/01-firmware-ssh.md)
3. **Root shell.** The stock firmware already ships `sshd` and exposes a
   `copy_ssh_id` RPC that installs a public key into the persistent `/var`
   volume and starts the daemon. A key installed this way **survives firmware
   updates**. No flash is needed. → docs/01, route A
4. **Firmware image builder (fallback).** For units whose dial is already dead
   before step 2 can be confirmed, the rootfs can be rebuilt with SSH enabled
   unconditionally. The update format was reverse-engineered
   (`sha256(rootfs ‖ uImage)`, optional RSA signature → "unknown firmware"
   prompt). → docs/01, route B, § 3 below
5. **Settings overrides.** Heater time-outs, default load temperature and
   Z-home retries are plain JSON in `/home/settings`; they are pushed with the
   `set_config` RPC and survive updates. → [docs/02-firmware-patches.md](docs/02-firmware-patches.md)
6. **Source patch.** A noisy Hall-effect sensor made the *fine* Z-home abort
   every print start. A 7-line, config-gated patch to `zhomeactivity.py` lets
   the coarse result stand. Applied over SSH with backup and revert. → docs/02
7. **Web panel.** A single-file Python server (standard library only) that
   turns the RPC surface into a responsive page, in eight languages.
   → [docs/03-web-panel.md](docs/03-web-panel.md)
8. **LCD mirror and virtual dial.** `/dev/fb0` is streamed over SSH and input
   events are injected into the rotary-encoder and GPIO-key devices, so the
   firmware's own LCD UI — including every confirmation dialog — is fully
   usable from the browser. → docs/03, docs/05
9. **Slicer chain.** OrcaSlicer profiles and a patched `mbotmake` convert
   Marlin G-code into the `.makerbot` container the printer accepts.
   → [docs/04-slicer.md](docs/04-slicer.md)

## 3. Firmware: what was changed and how to install it

Two independent mechanisms are used. Prefer the first; it changes nothing on
the read-only rootfs.

### 3.1 No-flash changes (recommended)

| Change | Mechanism | Persistence | Undo |
|---|---|---|---|
| Root SSH key | `copy_ssh_id` RPC → `/var/ssh/authorized_keys` | survives updates (`/var` is its own UBIFS volume) | `clear_ssh_id` RPC, or the panel's *Disable SSH* button |
| Heater time-out 5 → 10 min, default load temperature 215 → 200 °C, Z-home retries 5 → 1, LEDs off | `set_config` RPC → `/home/settings/printer_settings.json` | survives updates | push the stock values back with `set_config` |
| Ignore a failing fine Z-home (`zhomeactivity.py`, +7 lines, gated by `home.timeseries_ignore_failure`) | `firmware/patches/apply_patch.sh` over SSH: remount rw, back up, write, `py_compile`, remount ro, restart services | **lost on a firmware update** — re-run the script | `apply_patch.sh --revert …` |

```bash
cd web
Z18_HOST=<printer-ip> python3 z18_enable_ssh.py           # one dial press on the LCD
python3 ../firmware/settings/apply_settings.py            # settings overrides
../firmware/patches/apply_patch.sh \
    ../firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch
```

### 3.2 Custom firmware image (fallback, requires a flash)

Only needed when the one-time prompt of 3.1 cannot be confirmed. The builder
modifies exactly three files in the stock 2.6.3.736 rootfs:

| File | Change |
|---|---|
| `/etc/mb_authorized_keys` | new; your public key |
| `/etc/init.d/S50sshd` | installs that key into `/var/ssh/authorized_keys` on every boot, generates RSA **and ECDSA** host keys, starts `sshd` unconditionally |
| `/etc/sshd_config` | adds `HostKey /var/ssh/ssh_host_ecdsa_key` |

Everything else — kernel, `kaiten`, UI, settings, calibration — is untouched.
The rootfs is rebuilt with the stock UBIFS geometry, `hash` is recomputed and
the `signature` member is dropped; the firmware accepts an unsigned image after
an **"allow unknown firmware?"** confirmation on the LCD.

```bash
# Linux (or a Debian container on macOS), as root
apt-get install -y mtd-utils python3-pip zip && pip3 install ubi_reader
./firmware/ssh/build_ssh_firmware.sh \
    firmware_replicator_z18_release_2_6_3_736_6.zip \   # stock image, see docs/00 for the download
    web/z18_key.pub \
    firmware/ssh/mods/etc/init.d/S50sshd \
    z18_2_6_3_736_SSH.zip
```

The stock image is **not** in this repository. `firmware/fetch_stock_firmware.py`
downloads it from MakerBot's own update server (the endpoint the printer polls)
and verifies the catalogue MD5 and the package hash; [docs/00-stock-firmware.md](docs/00-stock-firmware.md)
also lists the support-site and MakerBot Print routes and shows how to unpack
the UBIFS rootfs or pull single files over SSH.

**Installing:** MakerBot Print → *Printer → Update Firmware → from file*, confirm
the "unknown firmware" prompt, wait for *FINISHING STARTUP* (~60 s).
**Rollback:** flash the stock zip the same way (it is signed; no prompt) and,
if wanted, remove `/var/ssh/authorized_keys`.
Verification steps for the built image (file counts, permissions, hash) are in
[docs/01-firmware-ssh.md](docs/01-firmware-ssh.md).

## 4. Repository layout

| Path | Contents |
|---|---|
| [`web/z18web.py`](web/z18web.py) | The control panel. One file, Python ≥ 3.8, standard library only. HTTP on `:8018`, JSON-RPC/TLS to the printer, SSH for the LCD mirror and power functions. |
| [`web/z18ctl.py`](web/z18ctl.py) | Command-line client and the shared RPC library (`Z18` class). |
| [`web/z18_enable_ssh.py`](web/z18_enable_ssh.py) | One-time setup: local authorisation, key generation, SSH enablement. |
| [`web/lcd_helper.py`](web/lcd_helper.py) | Runs **on the printer** (Python 3.4): frame-buffer streaming and input injection. Uploaded automatically. |
| [`web/i18n/`](web/i18n/) | UI strings: English, 한국어, Français, Español, Italiano, 简体中文, 繁體中文, Русский. |
| [`firmware/fetch_stock_firmware.py`](firmware/fetch_stock_firmware.py) | Downloads and verifies the stock firmware from MakerBot's update server (list, pick version, MD5 + hash check). |
| [`firmware/ssh/`](firmware/ssh/) | Firmware image builder and the modified `S50sshd` / `sshd_config` patch. |
| [`firmware/patches/`](firmware/patches/) | `kaiten` source patch and the apply/revert script. |
| [`firmware/settings/`](firmware/settings/) | Settings overrides and the script that pushes them. |
| [`slicer/`](slicer/) | OrcaSlicer presets, bundle builder, `mbotmake` Z18 patch (GPL-3.0). |
| [`docs/`](docs/) | 00 stock firmware (download, verify, unpack) · 01 SSH · 02 patches & settings · 03 panel/API/LCD · 04 slicer · 05 internals. |

## 5. Quick start

Requirements: Python ≥ 3.8 on a PC on the same LAN as the printer; `ssh` and
`ssh-keygen` on the PATH (used only by the LCD mirror, reboot and power-off).

```bash
git clone https://github.com/charleskwonohjun/makerbot-z18-webcontrol
cd makerbot-z18-webcontrol/web

# 1. One-time: authorise this PC and install an SSH key. Press the dial ONCE
#    when the LCD asks. (Dial already dead? See docs/01, route B.)
Z18_HOST=192.168.2.15 python3 z18_enable_ssh.py

# 2. Recommended: heater time-outs, 200 °C load temperature, fast-fail Z-home.
python3 ../firmware/settings/apply_settings.py

# 3. Run the panel and open http://<this-pc-ip>:8018 on any device.
Z18_HOST=192.168.2.15 python3 z18web.py
```

| Variable | Default | Meaning |
|---|---|---|
| `Z18_HOST` | `192.168.2.15` | printer address |
| `Z18_PORT` | `8018` | panel listen port |
| `Z18_SSH_KEY` | `web/z18_key` | private key for the SSH-backed features |
| `Z18_LANG` | browser language | force a UI language (`en ko fr es it zh-Hans zh-Hant ru`) |

The panel has **no authentication of its own**. Run it on a trusted network or
behind a reverse proxy that provides one.

### What the panel does

* **Dashboard** — nozzle and chamber temperatures with targets, XYZ/A position,
  filament sensor, extruder type, network, and the running process with its
  progress and **the buttons that process is waiting for** (the prompts you
  would normally answer on the dial).
* **LCD · Dial** — the 320 × 240 LCD streamed live. Click = press, wheel or
  arrow keys = rotate, Esc = the physical *Back* button. Actions started from
  the web appear on the LCD as well, because the firmware itself drives it.
* **Motion** — jog pad (0.1 / 1 / 10 / 50 mm), home, park, extruder push/pull,
  go-to.
* **Temperature · Filament** — preheat, cool, load/unload at a chosen temperature.
* **Print** — drag-and-drop `.makerbot` upload and start, print again, queue,
  pause-at-height for colour changes.
* **Calibration** — assisted and manual levelling, Z-offset calibration and
  direct Z-offset entry.
* **Camera** — snapshot and short live view from the built-in chamber camera.
* **Wi-Fi** — scan, connect, saved networks, forget.
* **Device · System** — LEDs, sound, LCD reset, statistics, history, logs,
  diagnostics, rename, reboot, power off, factory reset, enable/disable SSH.
* **RPC console** — every firmware method with parameter templates.

### Command line

```bash
python3 z18ctl.py info | pos | temp 200 | cool | home | jog z +10 | goto --x 0 --y 0 --z 50
python3 z18ctl.py loadfil --temp 200 | unloadfil | level | calibz | print model.makerbot | cancel
python3 z18ctl.py rpc get_system_information '{}'
```

## 6. Design notes

* **Stand-alone by design.** No framework, no package install, no build step;
  the whole PC side is standard-library Python so it keeps running on whatever
  machine sits next to the printer in ten years' time.
* **Nothing flashed unless unavoidable.** Keys live in `/var`, settings in
  `/home`; both persist across updates. The only rootfs edit is reversible and
  config-gated.
* **The firmware stays in charge.** The panel calls the same RPCs the LCD UI
  calls; all safety logic (heater watchdogs, filament checks, process state
  machine) remains in `kaiten`. The LCD mirror drives the real UI rather than
  re-implementing it.
* **Connection discipline.** The firmware's socket manager holds at most 96
  connections and answers each connection's requests in order; the position
  query can block for minutes on a flaky extruder link. The panel therefore
  uses a fresh, short-lived connection per request and a separate fire-and-poll
  connection for position, and never reconnects in a retry loop.

## 7. Safety

This software moves motors and switches heaters. Test every new action standing
next to the printer, keep early prints small, and never leave a modified machine
unattended. Flashing a wrong image can make the printer unbootable; the no-flash
route exists for that reason. Provided as-is, without warranty — see the license.

## 8. Acknowledgements

* [charely6/mbotmake](https://github.com/charely6/mbotmake) — G-code → `.makerbot`
  converter, patched here for the Z18.
* The MakerBot *birdwing* firmware team, whose readable Python service made this
  analysis possible.

## 9. Third-party copyrights and trademarks

* **MakerBot Replicator Z18 firmware** (*birdwing*, `kaiten`, `printerpanel`) is
  **Copyright © MakerBot Industries, LLC**, an UltiMaker company. All rights
  reserved. *MakerBot*, *Replicator* and *Smart Extruder* are trademarks of
  MakerBot Industries, LLC. This project is independent and is not affiliated
  with, endorsed by or supported by MakerBot or UltiMaker.
* **No firmware is redistributed.** The image builder works on the stock update
  file you download from MakerBot/UltiMaker. Three files in this repository are
  derivative works that quote short excerpts of MakerBot files for context —
  [`firmware/ssh/mods/etc/init.d/S50sshd`](firmware/ssh/mods/etc/init.d/S50sshd),
  [`firmware/ssh/mods/etc/sshd_config.patch`](firmware/ssh/mods/etc/sshd_config.patch)
  and [`firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch`](firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch).
  Those excerpts remain MakerBot's; only the modifications are MIT.
* **mbotmake** is GPL-3.0; [`slicer/mbotmake-z18.patch`](slicer/mbotmake-z18.patch)
  modifies it and is distributed under GPL-3.0, not MIT.
* Protocol, settings and file-format details in `docs/` were obtained by
  observing the author's own printer and reading the Python sources installed on
  it, for interoperability with that hardware.

Full list: [NOTICE](NOTICE).

---

# 한국어

**MakerBot Replicator Z18**을 브라우저에서 완전히 제어하기 위한 프로젝트입니다.
단종된 이 대형 프린터를 계속 쓸 수 있게 해 주는 리버스 엔지니어링 노트,
펌웨어 수정, 슬라이서 툴체인을 함께 담았습니다.

* 이동·가열·필라멘트·레벨링·출력·대기열·Wi-Fi·카메라·통계·유지보수까지
  프린터의 모든 기능을 웹 페이지에서 사용
* **LCD 실시간 미러 + 가상 조그 다이얼** — 물리 다이얼이 더 이상 필요 없음
* 순정 펌웨어에서 **root SSH**를 얻는 재현 가능한 방법(플래시 불필요)과,
  예비책으로 **SSH 내장 커스텀 펌웨어 빌더**
* 펌웨어 Python 서비스(`kaiten`)의 소스 패치와 설정 오버라이드
* 현대 슬라이서 경로: **OrcaSlicer → `.makerbot`**

작성자: **Charles KWON OhJun** <charleskwonohjun@gmail.com>
라이선스: 이 프로젝트에서 작성한 모든 것은 **MIT**([LICENSE](LICENSE)).
제3자 자료는 [NOTICE](NOTICE)와 아래 9절에 정리했습니다. 특히 프린터 펌웨어는
**Copyright © MakerBot Industries, LLC**이며 이 저장소에서 재배포하지 않습니다.

## 1. 배경

Replicator Z18(2014)은 300 × 305 × 457 mm 밀폐형, 가열 챔버를 갖춘 튼튼한
기계입니다. 소프트웨어 쪽은 사정이 다릅니다.

| 항목 | 현재 상태 |
|---|---|
| 펌웨어 | 마지막 릴리스 **2.6.3.736 (2023년 5월)**. 이후 유지보수 없음, 제품 단종. |
| MakerBot 클라우드/계정 | 종료. 데스크톱 앱은 로컬 프린터에 대해 *unauthenticated* 표시. |
| MakerBot Print 슬라이서 | 업데이트 중단, 툴패스 품질이 현행 슬라이서에 크게 뒤짐. |
| 하드웨어 | 제 기기에서는 유일한 입력 장치인 **조그 다이얼**이 물리적으로 고장. 이 프린터의 모든 확인(PC 인증, 필라멘트 로드, 플레이트 비움, 펌웨어 업데이트 허용)이 다이얼 누르기이므로, 다이얼이 죽으면 프린터가 죽습니다. |

기계부는 멀쩡하므로 교체는 답이 아니었습니다. 펌웨어를 있는 그대로 — 읽을 수
있는 Python 서비스가 돌아가는 Linux 박스 — 다루고, 모든 조작을 웹으로 옮기는
쪽을 택했습니다. 어차피 손을 대야 했으므로 목표를 "다이얼 우회"에서
"기계에 손댈 일이 전혀 없는 완전 원격 운용"으로 넓혔습니다.

## 2. 진행 과정

각 단계는 다음 단계의 전제가 됩니다. 상세는 `docs/`에 있습니다.

1. **프로토콜 파악.** 12309 포트 TLS 위의 JSON-RPC 2.0(프레이밍 없는 연속
   객체, 약 120개 메서드). → [docs/05-internals.md](docs/05-internals.md)
2. **클라우드 없는 인증.** MakerBot 토큰 없이 `authorize(username, local_secret)`를
   호출하면 LCD 설정 마법사가 쓰는 계정 없는 로컬 인증 흐름이 동작합니다.
   LCD에서 한 번 허용하면 `local_code`가 반환되고, 이후 모든 연결은
   `reauthorize`로 버튼 없이 이뤄집니다. 이 **한 번의 누름**이 이 프로젝트가
   요구하는 유일한 물리 조작입니다. → [docs/01-firmware-ssh.md](docs/01-firmware-ssh.md)
3. **root 셸.** 순정 펌웨어에 `sshd`가 이미 있고, 공개키를 영구 볼륨 `/var`에
   설치하고 데몬을 띄우는 `copy_ssh_id` RPC가 노출되어 있습니다. 이렇게 넣은
   키는 **펌웨어 업데이트 후에도 유지**됩니다. 플래시 불필요. → docs/01, 경로 A
4. **펌웨어 이미지 빌더(예비책).** 2단계의 확인조차 할 수 없는 기기를 위해
   rootfs를 SSH 무조건 활성 상태로 재빌드합니다. 업데이트 포맷을 분석했습니다
   (`sha256(rootfs ‖ uImage)`, RSA 서명은 선택 → "unknown firmware" 확인창).
   → docs/01, 경로 B, 아래 3절
5. **설정 오버라이드.** 히터 타임아웃, 기본 로드 온도, Z 홈 재시도 횟수는
   `/home/settings`의 JSON이며 `set_config` RPC로 넣고 업데이트 후에도 유지됩니다.
   → [docs/02-firmware-patches.md](docs/02-firmware-patches.md)
6. **소스 패치.** 홀 센서 노이즈로 *정밀* Z 홈이 매번 실패해 출력 시작이
   불가능했습니다. `zhomeactivity.py`에 설정 키로 게이트된 7줄 패치를 넣어
   코스 홈 결과를 그대로 쓰게 했습니다. SSH로 백업·적용·복원. → docs/02
7. **웹 패널.** 표준 라이브러리만 쓰는 단일 파일 Python 서버. 8개 언어.
   → [docs/03-web-panel.md](docs/03-web-panel.md)
8. **LCD 미러와 가상 다이얼.** `/dev/fb0`를 SSH로 스트리밍하고 로터리 인코더와
   GPIO 키 디바이스에 입력 이벤트를 주입합니다. 펌웨어 자체의 LCD UI — 모든
   확인창 포함 — 를 브라우저에서 그대로 조작할 수 있습니다. → docs/03, docs/05
9. **슬라이서 체인.** OrcaSlicer 프로필과 패치한 `mbotmake`로 Marlin G-code를
   프린터가 받는 `.makerbot` 컨테이너로 변환합니다. → [docs/04-slicer.md](docs/04-slicer.md)

## 3. 펌웨어: 무엇을 바꿨고 어떻게 설치하는가

서로 독립적인 두 방식입니다. 읽기 전용 rootfs를 건드리지 않는 첫 번째를 권장합니다.

### 3.1 플래시 없는 변경(권장)

| 변경 | 방법 | 유지 | 되돌리기 |
|---|---|---|---|
| root SSH 키 | `copy_ssh_id` RPC → `/var/ssh/authorized_keys` | 업데이트 후 유지(`/var`는 별도 UBIFS 볼륨) | `clear_ssh_id` RPC 또는 패널의 *SSH 비활성화* 버튼 |
| 히터 타임아웃 5→10분, 기본 로드 온도 215→200 °C, Z 홈 재시도 5→1, LED 끄기 | `set_config` RPC → `/home/settings/printer_settings.json` | 업데이트 후 유지 | 순정 값을 `set_config`로 다시 넣기 |
| 정밀 Z 홈 실패 무시(`zhomeactivity.py` +7줄, `home.timeseries_ignore_failure`로 게이트) | `firmware/patches/apply_patch.sh`가 SSH로 rw 리마운트→백업→기록→`py_compile`→ro 리마운트→서비스 재시작 | **펌웨어 업데이트 시 사라짐** — 스크립트 재실행 | `apply_patch.sh --revert …` |

```bash
cd web
Z18_HOST=<프린터-IP> python3 z18_enable_ssh.py           # LCD에서 다이얼 1회
python3 ../firmware/settings/apply_settings.py            # 설정 오버라이드
../firmware/patches/apply_patch.sh \
    ../firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch
```

### 3.2 커스텀 펌웨어 이미지(예비책, 플래시 필요)

3.1의 1회 확인조차 불가능할 때만 필요합니다. 빌더는 순정 2.6.3.736 rootfs에서
정확히 세 파일만 수정합니다.

| 파일 | 변경 |
|---|---|
| `/etc/mb_authorized_keys` | 신규, 사용자의 공개키 |
| `/etc/init.d/S50sshd` | 부팅마다 위 키를 `/var/ssh/authorized_keys`에 설치, RSA **및 ECDSA** 호스트 키 생성, `sshd` 무조건 시작 |
| `/etc/sshd_config` | `HostKey /var/ssh/ssh_host_ecdsa_key` 추가 |

커널, `kaiten`, UI, 설정, 캘리브레이션은 그대로입니다. rootfs는 순정과 동일한
UBIFS 지오메트리로 재빌드하고, `hash`를 다시 계산하고 `signature`는 제거합니다.
펌웨어는 LCD의 **"unknown firmware 허용?"** 확인 후 서명 없는 이미지를 설치합니다.

```bash
# Linux(macOS에서는 Debian 컨테이너), root로
apt-get install -y mtd-utils python3-pip zip && pip3 install ubi_reader
./firmware/ssh/build_ssh_firmware.sh \
    firmware_replicator_z18_release_2_6_3_736_6.zip \   # 순정 이미지, 내려받기는 docs/00 참고
    web/z18_key.pub \
    firmware/ssh/mods/etc/init.d/S50sshd \
    z18_2_6_3_736_SSH.zip
```

순정 이미지는 이 저장소에 **없습니다**. `firmware/fetch_stock_firmware.py`가
프린터 자신이 폴링하는 MakerBot 업데이트 서버에서 내려받아 카탈로그 MD5와
패키지 해시를 검증합니다. [docs/00-stock-firmware.md](docs/00-stock-firmware.md)에
지원 사이트·MakerBot Print 경로, UBIFS rootfs 풀기, SSH로 개별 파일 꺼내기도
정리했습니다.

**설치:** MakerBot Print → *Printer → Update Firmware → from file*, "unknown
firmware" 확인, *FINISHING STARTUP*(약 60초) 대기.
**복원:** 순정 zip을 같은 방법으로 플래시(서명되어 있어 확인창 없음). 원하면
`/var/ssh/authorized_keys`도 삭제.
빌드 결과 검증 절차(파일 수, 권한, 해시)는 [docs/01-firmware-ssh.md](docs/01-firmware-ssh.md)에 있습니다.

## 4. 저장소 구성

| 경로 | 내용 |
|---|---|
| [`web/z18web.py`](web/z18web.py) | 제어 패널. 단일 파일, Python ≥ 3.8, 표준 라이브러리만. `:8018` HTTP, 프린터와는 JSON-RPC/TLS, LCD 미러·전원 기능은 SSH. |
| [`web/z18ctl.py`](web/z18ctl.py) | 명령줄 클라이언트 겸 공용 RPC 라이브러리(`Z18` 클래스). |
| [`web/z18_enable_ssh.py`](web/z18_enable_ssh.py) | 1회 설정: 로컬 인증, 키 생성, SSH 활성화. |
| [`web/lcd_helper.py`](web/lcd_helper.py) | **프린터에서** 실행(Python 3.4): 프레임버퍼 스트리밍과 입력 주입. 자동 업로드. |
| [`web/i18n/`](web/i18n/) | UI 문자열 8개 언어. |
| [`firmware/fetch_stock_firmware.py`](firmware/fetch_stock_firmware.py) | MakerBot 업데이트 서버에서 순정 펌웨어를 내려받고 검증(목록, 버전 선택, MD5·해시 확인). |
| [`firmware/ssh/`](firmware/ssh/) | 펌웨어 이미지 빌더, 수정된 `S50sshd`, `sshd_config` 패치. |
| [`firmware/patches/`](firmware/patches/) | `kaiten` 소스 패치와 적용/복원 스크립트. |
| [`firmware/settings/`](firmware/settings/) | 설정 오버라이드와 전송 스크립트. |
| [`slicer/`](slicer/) | OrcaSlicer 프리셋, 번들 빌더, `mbotmake` Z18 패치(GPL-3.0). |
| [`docs/`](docs/) | 00 순정 펌웨어(내려받기·검증·풀기) · 01 SSH · 02 패치/설정 · 03 패널/API/LCD · 04 슬라이서 · 05 내부 구조. |

## 5. 빠른 시작

요구 사항: 프린터와 같은 LAN의 PC에 Python ≥ 3.8, PATH에 `ssh`/`ssh-keygen`
(LCD 미러·재부팅·전원 끄기에만 사용).

```bash
git clone https://github.com/charleskwonohjun/makerbot-z18-webcontrol
cd makerbot-z18-webcontrol/web

# 1. 1회: 이 PC를 인증하고 SSH 키를 설치. LCD에 뜨면 다이얼을 한 번 누름.
#    (다이얼이 이미 고장이면 docs/01 경로 B)
Z18_HOST=192.168.2.15 python3 z18_enable_ssh.py

# 2. 권장: 히터 타임아웃, 200 °C 로드 온도, 빠른 실패 Z 홈
python3 ../firmware/settings/apply_settings.py

# 3. 패널 실행 후 아무 기기에서 http://<이 PC IP>:8018
Z18_HOST=192.168.2.15 python3 z18web.py
```

| 환경 변수 | 기본값 | 의미 |
|---|---|---|
| `Z18_HOST` | `192.168.2.15` | 프린터 주소 |
| `Z18_PORT` | `8018` | 패널 포트 |
| `Z18_SSH_KEY` | `web/z18_key` | SSH 기능용 개인키 |
| `Z18_LANG` | 브라우저 언어 | UI 언어 고정(`en ko fr es it zh-Hans zh-Hant ru`) |

패널 자체에는 **인증이 없습니다.** 신뢰할 수 있는 네트워크에서만 쓰거나 인증을
제공하는 리버스 프록시 뒤에 두십시오.

### 패널 기능

* **대시보드** — 노즐/챔버 온도와 목표값, XYZ/A 위치, 필라멘트 센서, 익스트루더
  종류, 네트워크, 진행 중 프로세스와 진행률, 그리고 **그 프로세스가 기다리는
  버튼**(원래 다이얼로 답하던 확인창).
* **LCD · 다이얼** — 320 × 240 LCD 실시간 스트림. 클릭 = 누름, 휠/방향키 = 회전,
  Esc = 물리 *Back* 버튼. 웹에서 시작한 작업도 LCD에 그대로 표시됩니다.
* **이동** — 조그 패드(0.1 / 1 / 10 / 50 mm), 홈, 파킹, 익스트루더 밀기/당기기, 좌표 이동.
* **온도 · 필라멘트** — 예열, 냉각, 지정 온도로 로드/언로드.
* **출력** — `.makerbot` 드래그 앤 드롭 업로드 및 시작, 재출력, 대기열, 색 교체용 높이 일시정지.
* **캘리브레이션** — 보조/수동 레벨링, Z 오프셋 캘리브레이션, Z 오프셋 직접 입력.
* **카메라** — 내장 챔버 카메라 스냅샷과 짧은 라이브 뷰.
* **Wi-Fi** — 검색, 연결, 저장된 네트워크, 삭제.
* **장치 · 시스템** — LED, 소리, LCD 리셋, 통계, 이력, 로그, 진단, 이름 변경,
  재부팅, 전원 끄기, 공장 초기화, SSH 활성/비활성.
* **RPC 콘솔** — 모든 펌웨어 메서드를 파라미터 템플릿과 함께 호출.

## 6. 설계 원칙

* **독립 실행.** 프레임워크·패키지 설치·빌드 단계 없음. PC 쪽 전체가 표준
  라이브러리 Python이라 10년 뒤 어떤 PC에서도 그대로 돌아갑니다.
* **불가피할 때만 플래시.** 키는 `/var`, 설정은 `/home`에 두어 업데이트 후에도
  유지. 유일한 rootfs 수정은 되돌릴 수 있고 설정 키로 게이트됩니다.
* **펌웨어가 주도권을 가짐.** 패널은 LCD UI와 같은 RPC를 호출하며 히터 워치독,
  필라멘트 검사, 프로세스 상태 기계 등 안전 로직은 모두 `kaiten`에 남습니다.
  LCD 미러는 UI를 재구현하지 않고 실제 UI를 조작합니다.
* **연결 규율.** 펌웨어의 소켓 매니저는 최대 96개 연결을 유지하고 연결별로
  요청을 순서대로 처리하며, 익스트루더 통신이 불안정하면 위치 조회가 수 분간
  막힙니다. 그래서 요청마다 짧은 새 연결을 쓰고, 위치는 별도의 발사 후 폴링
  연결로 읽고, 재시도 루프에서 재연결하지 않습니다.

## 7. 안전

이 소프트웨어는 모터를 움직이고 히터를 켭니다. 새 동작은 프린터 옆에서
시험하고, 초기 출력은 작게 하며, 개조한 기계를 방치하지 마십시오. 잘못된
이미지를 플래시하면 부팅 불능이 될 수 있습니다. 플래시 없는 경로가 있는 이유가
그것입니다. 무보증 제공 — 라이선스를 참고하십시오.

## 8. 감사

* [charely6/mbotmake](https://github.com/charely6/mbotmake) — G-code → `.makerbot` 변환기.
* 읽을 수 있는 Python 서비스를 남겨 이 분석을 가능하게 한 MakerBot *birdwing* 펌웨어 팀.

## 9. 제3자 저작권 및 상표

* **MakerBot Replicator Z18 펌웨어**(*birdwing*, `kaiten`, `printerpanel`)의
  저작권은 UltiMaker 계열사인 **MakerBot Industries, LLC**에 있습니다(All rights
  reserved). *MakerBot*, *Replicator*, *Smart Extruder*는 MakerBot Industries,
  LLC의 상표입니다. 이 프로젝트는 독립적이며 MakerBot/UltiMaker와 제휴·보증·지원
  관계가 없습니다.
* **펌웨어는 재배포하지 않습니다.** 이미지 빌더는 사용자가 MakerBot/UltiMaker에서
  내려받은 순정 업데이트 파일을 입력으로 사용합니다. 저장소의 세 파일은 MakerBot
  파일의 짧은 발췌를 문맥으로 포함하는 2차 저작물입니다 —
  [`firmware/ssh/mods/etc/init.d/S50sshd`](firmware/ssh/mods/etc/init.d/S50sshd),
  [`firmware/ssh/mods/etc/sshd_config.patch`](firmware/ssh/mods/etc/sshd_config.patch),
  [`firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch`](firmware/patches/kaiten-zhomeactivity-ignore-fine-home-failure.patch).
  발췌 부분의 저작권은 MakerBot에 있으며 수정 부분만 MIT입니다.
* **mbotmake**는 GPL-3.0이며, 이를 수정한
  [`slicer/mbotmake-z18.patch`](slicer/mbotmake-z18.patch)는 MIT가 아닌 GPL-3.0으로
  배포됩니다.
* `docs/`의 프로토콜·설정·파일 포맷 정보는 작성자 소유 프린터를 관찰하고 그 안에
  설치된 Python 소스를 읽어 얻은 것으로, 해당 하드웨어와의 상호운용을 목적으로 합니다.

전체 목록: [NOTICE](NOTICE).
