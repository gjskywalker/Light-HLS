from dataclasses import dataclass
from typing import Annotated

from pydantic import Field, NonNegativeFloat, NonNegativeInt, PositiveFloat, PositiveInt

from .common import Record, Version


@dataclass
class Cost(Record):
    delay_ns: NonNegativeFloat
    latency_cycles: NonNegativeInt
    lut: NonNegativeInt
    ff: NonNegativeInt
    dsp: NonNegativeInt


@dataclass
class MuxModel(Record):
    per_fanin_ns: NonNegativeFloat


@dataclass
class Ports(Record):
    read_ports: PositiveInt
    write_ports: PositiveInt


OperatorKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*:[0-9]+$")]


@dataclass
class Device(Record):
    schema_version: Version
    board: str
    part: str
    clock_period_ns: PositiveFloat
    target_freq_mhz: PositiveFloat
    operators: dict[OperatorKey, Cost]
    mux_delay_model: MuxModel
    default_ports: Ports
