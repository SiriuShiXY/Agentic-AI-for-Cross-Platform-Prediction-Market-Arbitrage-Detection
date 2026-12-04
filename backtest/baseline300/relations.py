"""Moved: the relations finder is now one copy in the scanner's package,
demo/backend/src/arbscan/agents/rules_seeker/relations.py, which this name still imports."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'demo' / 'backend' / 'src'))
from arbscan.agents.rules_seeker import relations as _relations  # noqa: E402

sys.modules[__name__] = _relations
