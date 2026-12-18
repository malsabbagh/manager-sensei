"""Check the Code owner selected for a keyed freeze or settlement."""

from .native import read
from .pilot_install import Wheel, qualify


CODE = Wheel(
    "code-sensei", "0.1.0a1", "code_sensei.cli", ("code_sensei",),
    "bcf2cd29d8060b41024bec133a8c98a896c67914c50c7834d1fc197148eb986a",
    "3832dc68a8916129a19c6ea0387f900bdf1a8ddc156bb555da4b7d935c09fb26",
    218,
)


def qualify_installation(tool):
    return qualify(CODE, tool, read, "Code")
