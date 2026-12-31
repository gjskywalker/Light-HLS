"""Shared vocabulary. All IDs are local to a design."""

from typing import Annotated, Literal

from pydantic import ConfigDict, Field


class Record:
    __pydantic_config__ = ConfigDict(extra="forbid", allow_inf_nan=False)


BB = Annotated[str, Field(pattern=r"^bb_[0-9]+$")]
Op = Annotated[str, Field(pattern=r"^op_[0-9]+$")]
LoopId = Annotated[str, Field(pattern=r"^loop_[0-9]+$")]
Mem = Annotated[str, Field(pattern=r"^mem_[0-9]+$")]
Pred = Annotated[str, Field(pattern=r"^p_[0-9]+(_[TF])?$")]
HB = Annotated[str, Field(pattern=r"^hb_[0-9]+$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Probability = Annotated[float, Field(ge=0, le=1)]
Token = Annotated[str, Field(pattern=r"^(op_[0-9]+|arg_[0-9]+|const:.+)$")]
Effect = Literal["none", "load", "store", "call", "branch", "ret"]
Version = Literal["1.0"]
