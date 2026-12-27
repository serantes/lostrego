"""Constants shared by the interface modules."""

from pathlib import Path

APP_NAME = 'Lostrego'
APP_ID = 'lostrego'  # Name of the icon and the desktop file.
ORGANIZATION = APP_ID
ICON_PATH = Path(__file__).resolve().parent / 'assets' / f'{APP_ID}.svg'
MANUAL_PATH = Path(__file__).resolve().parent / 'docs' / 'manual.md'
MIB = 1024 ** 2
