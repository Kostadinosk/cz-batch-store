# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2027 Konstantinos Kourtis
"""Module execution entrypoint for `python3 -m cz_batch_store`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
