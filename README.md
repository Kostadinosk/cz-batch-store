# Cardputer Zero Bulk Store Installer (`cz-batch-store` v2.2.0)

A lightweight, zero-external-dependency Python 3 bulk Store manager for the **M5Stack Cardputer Zero** (`arm64` Debian Linux) with both a **native 320×170 direct-framebuffer UI** (`Terminal=false`, compatible with stock APPLaunch and community launchers like `cardputerzero-launcher`) and an **ergonomic `curses` TUI + CLI** for SSH/terminal use.

## What's Included in v2.2.0
- **Native 320×170 Framebuffer + `evdev` Frontend (`--ui fb`)**: Draws directly to `/dev/fb_lcd` (RGB565 / BGRA32) with an embedded 5×7 bitmap font—launches directly from APPLaunch and `cardputerzero-launcher` with `Terminal=false`.
- **Dual-Mirror Support (`--source`)**: Switch seamlessly between the official Aliyun OSS APT repo (`apt`), global GitHub Releases JSON registry (`registry-global`), and China OSS JSON registry (`registry-cn`) with categories and MD5 verification before install.
- **Exact `apt-get --simulate` Disk Guard + Auto-Clean**: Probes APT's simulated disk delta (including transitive Debian dependencies and archive cache overhead) to enforce the **512 MB** MicroSD free-space floor, then runs `apt-get clean` after installs to reclaim space.
- **Structured Progress Bar & Safe Cancellation**: Parses `APT::Status-Fd` (`dlstatus` / `pmstatus`) for live percentages and supports clean `Esc`/`Ctrl+C` cancellation with automatic `dpkg --configure -a` recovery.
- **Fast Batch + Fault-Tolerant Fallback**: Removes first, then upgrades, then installs in grouped `apt-get` calls; if a batch fails, repairs dpkg state and retries packages one-by-one.
- **Post-Flash Backup & Restore (`--export` / `--import`)**: Save and restore your installed Store app list in one command (or with `e`/`i` inside the UI).
- **46-Key Matrix Ergonomics**: Unshifted lowercase shortcuts (`j`/`k`/`n`/`p`, `u`, `a`, `g`, `m`, `l`, `e`, `i`, `q`) so you rarely need `Fn` or `Shift`, with short `Esc` closing popups instead of exiting the app.

## Installation on Cardputer Zero
```bash
scp cz-batch-store_2.2.0_arm64.deb user@cardputerzero:~
ssh user@cardputerzero
sudo apt install ./cz-batch-store_2.2.0_arm64.deb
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
cz-batch-store --export ~/my-cz-apps.txt    # Backup installed Store apps
cz-batch-store --import ~/my-cz-apps.txt    # Restore Store apps after reflashing
```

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

## Official Store Alignment (v2.2.0)
- **Crash-Safe 3-Stage Transaction Journal**: Writes `~/.local/state/cz-batch-store/pending.json` before privileged execution and reconciles interrupted batches automatically on next launch.
- **Approved Review-Status Guard**: Filters `registry.json` entries to `review_status == "approved"` by default (override with `--allow-unapproved`).
- **Batch Share Codes & Store Number Keys**: Press `5` (or run `--share-codes CODE1 CODE2`) to batch-queue CardputerZero Hub share codes; `4` Back, `6` Install, `7` Upgrade, `8` Remove.
- **AppBuilder Manifest**: Includes `app-builder.json` ready for `czdev publish`.
