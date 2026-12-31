"""Project board tables to portable cost records."""

import json
import math

from ir.device import Cost, Device, MuxModel, Ports

from .light_hls_bridge import LIB


def load_device(board: str, mhz: float) -> Device:
    boards = json.loads((LIB / "boards.json").read_text())["boards"]
    if board not in boards or not math.isfinite(mhz) or mhz <= 0:
        raise ValueError("unknown board or invalid frequency")
    period = 1000 / mhz
    root = LIB / boards[board]["path"]
    best: dict[str, tuple[float, Cost]] = {}
    for path in sorted(root.glob("*/*")):
        if not path.is_file() or path.name != path.parent.name:
            continue
        for row in path.read_text().splitlines():
            cols = row.split()
            if len(cols) != 11 or cols[0].startswith("#"):
                continue
            a, b, _, clock, dsp, ff, lut, cycles, delay, _, _ = cols
            width = max(0, int(a), int(b))
            key = f"{path.name}:{width}"
            diff = abs(float(clock) - period)
            if key not in best or diff < best[key][0]:
                latency = 1 if int(cycles) == -2 else max(0, int(cycles))
                best[key] = diff, Cost(float(delay), latency, int(lut), int(ff), int(dsp))
    if not best:
        raise ValueError(f"no operator tables for {board}")
    # The tables do not characterize muxes. Use an explicit linear estimate.
    return Device(
        "1.0",
        board,
        boards[board]["part"],
        period,
        mhz,
        {k: v for k, (_, v) in best.items()},
        MuxModel(0.1),
        Ports(1, 1),
    )
