"""Check the Code owner selected for a keyed freeze or settlement."""

from .native import read
from .pilot_install import Wheel, qualify


CODE = Wheel(
    "code-sensei", "0.1.0a1", "code_sensei.cli", ("code_sensei",),
    "c91ee0ecfab58495bfe66c30d8e48894712d150fcdeffbceb9bb80458ab219b7",
    "0ec2420a08f4b532c9d44b087c0b7655309f35b4bb48fc362a016105cd52f518",
    218,
)


def qualify_installation(tool):
    return qualify(CODE, tool, read, "Code")
