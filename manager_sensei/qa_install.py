"""Check the QA archive, installed payload and launcher for the keyed pilot."""

from .native import read
from .pilot_install import Wheel, qualify


QA = Wheel(
    "qa-sensei", "0.1.0a2", "qasensei", ("qasensei.py", "qasensei_contracts"),
    "e8d7156748a7abdbc224933de78f3ae9ca98c2551817730ef65f4885f5081976",
    "d3b72f40b752e3449cec1dfeae6f308b5cf4ae71c2a9297785ede6b1f3f1a86d",
    23,
)


def qualify_installation(tool):
    return qualify(QA, tool, read, "QA")


def qualified_build():
    return QA.identity()
