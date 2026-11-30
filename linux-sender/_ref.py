"""Make the unchanged reference modules (ep_protocol, annexb) importable.

They are used straight from third_party/eyepiece-pc so they cannot drift from
the reference sender; nothing in that directory is copied or edited.
"""
import sys
from pathlib import Path

REF_DIR = Path(__file__).resolve().parent.parent / 'third_party' / 'eyepiece-pc'
if not (REF_DIR / 'ep_protocol.py').is_file():
    raise SystemExit('reference code not found at %s' % REF_DIR)
if str(REF_DIR) not in sys.path:
    sys.path.append(str(REF_DIR))

import ep_protocol  # noqa: E402,F401
import annexb  # noqa: E402,F401
