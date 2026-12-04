"""Game Room: a controller-operated wrapper for the Linux desktop."""
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
ASSETS = PACKAGE / "assets"          # Fonts, covers and the notification theme.
DATA = PACKAGE / "data"              # The bundled game catalogue and RetroArch overrides.
DEPLOYMENT = PACKAGE / "deployment"  # System files the installers copy (playtime, parent PIN).
