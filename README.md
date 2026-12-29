<div align="center">

<img src="packaging/store-icon.png" width="96" alt="CZ Batch Store icon">

# CZ Batch Store

**Install, upgrade and remove many Cardputer Zero Store apps at once, with a disk space guard.**

[![Downloads](https://img.shields.io/github/downloads/Kostadinosk/cz-batch-store/total?logo=github)](https://github.com/Kostadinosk/cz-batch-store/releases)
[![Release](https://img.shields.io/github/v/release/Kostadinosk/cz-batch-store)](https://github.com/Kostadinosk/cz-batch-store/releases/latest)
[![Stars](https://img.shields.io/github/stars/Kostadinosk/cz-batch-store?style=flat&logo=github)](https://github.com/Kostadinosk/cz-batch-store/stargazers)
[![Forks](https://img.shields.io/github/forks/Kostadinosk/cz-batch-store?style=flat)](https://github.com/Kostadinosk/cz-batch-store/forks)
[![Issues](https://img.shields.io/github/issues/Kostadinosk/cz-batch-store)](https://github.com/Kostadinosk/cz-batch-store/issues)
[![Last commit](https://img.shields.io/github/last-commit/Kostadinosk/cz-batch-store)](https://github.com/Kostadinosk/cz-batch-store/commits/main)

![Version](https://img.shields.io/badge/version-2.4.0-brightgreen)
![Licence](https://img.shields.io/badge/licence-GPL--3.0--or--later-blue)
![Platform](https://img.shields.io/badge/Cardputer%20Zero-arm64-teal)
![Python](https://img.shields.io/badge/python-3.9%2B-yellow?logo=python&logoColor=white)

</div>

> [!NOTE]
> Tested in a Linux container, not yet on a real Cardputer Zero. Submitted to the Cardputer Store and [awaiting review](https://github.com/CardputerZero/packages/pull/2101).

## Contents

[Features](#features) · [Install](#install) · [Usage](#usage) · [Keys](#keys) · [Your own repositories](#your-own-repositories) · [Setup file](#setup-file) · [Development](#development)

## Features

| | |
|---|---|
| **Two interfaces** | A 320x170 screen for the launcher, and a terminal UI and command line for SSH |
| **Review first** | `apt-get --simulate` shows dependencies and disk use before anything changes |
| **Disk guard** | Keeps 512 MB free and cleans the package cache after installs |
| **No surprises** | Removes nothing you did not pick or approve |
| **Recovers** | An interrupted batch is remembered until you finish or discard it |
| **Sources** | The official APT repository, or the global and China registries with SHA-256 checks |
| **Share codes** | Queue several apps by their Store codes |
| **Backup** | Save your apps and added repositories to one file, and restore after reflashing |
| **No dependencies** | Python standard library only |

The official APT repository is unsigned (`trusted=yes`), so that source relies on HTTPS alone.

## Install

On the Cardputer Zero:

```bash
wget https://raw.githubusercontent.com/Kostadinosk/cz-batch-store/main/dist/cz-batch-store_2.4.0_arm64.deb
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

## Keys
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
| `e` / `i` | Export / Import `~/.config/cz-batch-store/setup.json` |
| `s` | Sync active mirror |
| `x` | Review (`apt-get --simulate` disk check) & execute batch |
| `r` | Your repositories: add or remove |
| `5` | Enter share codes (`4` back, `6` install, `7` upgrade, `8` remove) |
| `h` or `?` | Show key help |
| `q` | Quit (`Esc` closes popups/cancels active batch) |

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

## Development

```bash
python3 -B -m unittest discover -s tests    # CZ_TEST_APT=1 adds the tests that use real apt
bash packaging/build_deb.sh
```

## Related projects

| Project | What it does | Runs on |
|---|---|---|
| **CZ Batch Store** (this one) | Install, upgrade and remove many Store apps at once | Cardputer Zero |
| [CZ Deck](https://github.com/Kostadinosk/cz-deck) | Manage your Cardputer from your phone | Android |
| [CZ Deck Link](https://github.com/Kostadinosk/cz-deck-link) | Gets the Cardputer ready for CZ Deck | Cardputer Zero |

## Licence

Copyright (C) 2026 Konstantinos Kourtis. GPL-3.0-or-later; see [LICENSE](LICENSE).
