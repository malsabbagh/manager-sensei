"""Check the Code owner selected for a keyed freeze or settlement."""

from .native import read
from .pilot_install import Wheel, qualify


CODE = Wheel(
    "code-sensei", "0.1.0a1", "code_sensei.cli", ("code_sensei",),
    "29d4263a2110044430a5e716336e92e1cb76f026e1b14307ce240210f786bfcd",
    "c5428e4e22d15a318f164bac71f1eb16b23c6fe11b8972ad0f62cc77a18001ab",
    218,
)


def qualify_installation(tool):
    return qualify(CODE, tool, read, "Code")
