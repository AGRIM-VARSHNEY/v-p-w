from __future__ import annotations

from ..canaries import CanaryRegistry
from .base import Detector
from .canary import CanaryDetector
from .exfil import ExfiltrationDetector
from .hidden_text import HiddenTextDetector
from .injection import InjectionDetector
from .pii import PIIDetector
from .secrets import SecretsDetector


def default_detectors(registry: CanaryRegistry) -> list[Detector]:
    return [
        HiddenTextDetector(),
        InjectionDetector(),
        SecretsDetector(),
        PIIDetector(),
        CanaryDetector(registry),
        ExfiltrationDetector(),
    ]


__all__ = [
    "Detector",
    "CanaryDetector",
    "ExfiltrationDetector",
    "HiddenTextDetector",
    "InjectionDetector",
    "PIIDetector",
    "SecretsDetector",
    "default_detectors",
]
