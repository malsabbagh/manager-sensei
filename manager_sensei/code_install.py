"""Check the Code owner selected for a keyed freeze or settlement."""

from .native import read
from .pilot_install import Wheel, qualify


CODE = Wheel(
    "code-sensei", "0.1.0a1", "code_sensei.cli", ("code_sensei",),
    "0cbc668a87cf7369f52bb275bef8a9a28f5ae13b181b96766737863244e94015",
    "25ba48aa756422ead6010b78ebd858d31e055ee5fb5631797cab8b440e3100a5",
    218,
)


def qualify_installation(tool):
    return qualify(CODE, tool, read, "Code")
