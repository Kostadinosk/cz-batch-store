# Cardputer Zero Bulk Store Installer (`cz-batch-store` v2.4.0)

A lightweight, zero-external-dependency Python 3 bulk Store manager for the **M5Stack Cardputer Zero** (`arm64` Debian Linux) with both a **native 320×170 direct-framebuffer UI** (`Terminal=false`, compatible with stock APPLaunch and community launchers like `cardputerzero-launcher`) and an **ergonomic `curses` TUI + CLI** for SSH/terminal use.

## What's Included in v2.2.1
- **Native 320×170 Framebuffer + `evdev` Frontend (`--ui fb`)**: Draws directly to `/dev/fb_lcd` (RGB565 / BGRA32) with an embedded 5×7 bitmap font—launches directly from APPLaunch and `cardputerzero-launcher` with `Terminal=false`.
- **Dual-Mirror Support (`--source`)**: Switch seamlessly between the official Aliyun OSS APT repo (`apt`), global cardputer.cc JSON registry (`registry-global`), and China OSS JSON registry (`registry-cn`) with categories and SHA256 verification before install.
- **Exact `apt-get --simulate` Disk Guard + Auto-Clean**: Probes APT's simulated disk delta (including transitive Debian dependencies and archive cache overhead) to enforce the **512 MB** MicroSD free-space floor, then runs `apt-get clean` after installs to reclaim space.
- **Structured Progress Bar & Safe Cancellation**: Parses `APT::Status-Fd` (`dlstatus` / `pmstatus`) for live percentages and `Esc`/`Ctrl+C` cancels downloads at once but never interrupts dpkg; half-configured packages are repaired before the next batch.
- **Fast Batch + Fault-Tolerant Fallback**: Removes first, then upgrades, then installs in grouped `apt-get` calls; if a batch fails, repairs dpkg state and retries packages one-by-one.
- **Post-Flash Backup & Restore (`--export` / `--import`)**: Save and restore your installed Store app list in one command (or with `e`/`i` inside the UI).
- **46-Key Matrix Ergonomics**: Unshifted lowercase shortcuts (`j`/`k`/`n`/`p`, `u`, `a`, `g`, `m`, `l`, `e`, `i`, `q`) so you rarely need `Fn` or `Shift`, with short `Esc` closing popups instead of exiting the app.

## Installation on Cardputer Zero
```bash
scp cz-batch-store_2.4.0_arm64.deb user@cardputerzero:~
ssh user@cardputerzero
sudo apt install ./cz-batch-store_2.4.0_arm64.deb
```

## Usage
```bash
cz-batch-store                              # Auto-picks TUI (TTY) or 320x170 FB (launcher)
cz-batch-store --ui fb                      # Force native 320x170 framebuffer UI
cz-batch-store --ui tui --demo              # Preview TUI offline with sample Store apps
cz-batch-store --sync                       # Sync official Store APT index
cz-batch-store --source registry-global --sync --list
cz-batch-store --upgrade-all
cz-batch-store --install pkg1 pkg2
cz-batch-store --share-codes CODE1 CODE2     # Share codes work with every source
cz-batch-store --remove pkg --allow-removals # Needed if apt would remove other packages too
cz-batch-store --resume                      # Finish an interrupted batch (--discard-pending forgets it)
cz-batch-store --export ~/my-cz-apps.txt    # Backup installed Store apps
cz-batch-store --import ~/my-cz-apps.txt    # Restore Store apps after reflashing
```

## Fixed in 2.2.1
- The registry sources load the live catalog again, and only approved apps.
- A normal (non-root) user can install; progress and the no-prompt settings now survive `sudo`.
- The 512 MB guard counts dependencies, and apps without a published size.
- Nothing is removed that you did not pick or approve on the confirm screen.
- A failed sync is reported as a failure. Registry downloads need HTTPS and a matching SHA256.
- An interrupted batch is remembered until you finish or discard it.

The Cardputer Zero APT repository itself is still unsigned (`trusted=yes`), so the `apt` source relies on HTTPS alone.

## Ergonomic Keyboard Controls
| Key | Action |
| --- | --- |
| `j`/`k`, `n`/`p`, or `Up`/`Down` | Move cursor |
| `Space` | Toggle mark (`[+]` Install, `[^]` Upgrade, `[-]` Remove) |
| `Enter` | View full app details |
| `l` or `/` | Live search filter (`Esc` clears) |
| `f` or `Tab` | Cycle filter (`ALL` → `AVAIL` → `UPG` → `INST` → `QUEUE`) |
| `g` | Cycle category filter |
| `m` | Switch mirror (`APT` → `REG-GLB` → `REG-CN`) |
| `u` / `a` / `c` | Mark all upgrades / Mark all visible available / Clear marks |
| `e` / `i` | Export / Import `~/.config/cz-batch-store/installed-apps.txt` |
| `s` | Sync active mirror |
| `x` | Review (`apt-get --simulate` disk check) & execute batch |
| `h` or `?` | Show key help |
| `q` | Quit (`Esc` closes popups/cancels active batch) |

## Official Store Alignment (v2.2.1)
- **Crash-Safe 3-Stage Transaction Journal**: Writes `~/.local/state/cz-batch-store/pending.json` before privileged execution and reconciles interrupted batches automatically on next launch.
- **Approved Review-Status Guard**: Filters `registry.json` entries to `review_status == "approved"` by default (override with `--allow-unapproved`).
- **Batch Share Codes & Store Number Keys**: Press `5` (or run `--share-codes CODE1 CODE2`) to batch-queue CardputerZero Hub share codes; `4` Back, `6` Install, `7` Upgrade, `8` Remove.
- **AppBuilder Manifest**: Includes `app-builder.json` ready for `czdev publish`.

## Your own repositories

In the app, press `r`. `a` adds one and `d` removes one. In the form, Enter goes to the next field and adds on the last one. For the key, give an https link or a file path on the Cardputer; leaving it empty asks you to accept an unsigned repository. These screens are in the 320x170 app; in a terminal use the commands:

```bash
cz-batch-store --add-repo mylab https://apt.example.org/cz --key mylab.asc   # or --unsigned
cz-batch-store --sync
cz-batch-store --repos
cz-batch-store --remove-repo mylab
```

`--suite` (default `stable`) and `--component` (default `main`) match the repository's layout.
Their apps appear in the normal list in APT mode and are marked `<mylab>` before you install.
A repository can run anything as root on your Cardputer, so add only ones you trust. It is ranked below Debian and the Store, and cannot replace their packages. A host that apt already uses is refused.

## Setup file

`cz-batch-store --export` (or `e` in the app) saves your installed Store apps and added repositories to `~/.config/cz-batch-store/setup.json`. To restore on another card:

```bash
cz-batch-store --sync
cz-batch-store --import setup.json               # shows any repositories it names
cz-batch-store --import setup.json --add-repos   # adds them, then installs the apps
```

The `i` key queues the apps from the same file; it never adds repositories.

## Licence

Copyright (C) 2026 Konstantinos Kourtis. GPL-3.0-or-later; see [LICENSE](LICENSE).
