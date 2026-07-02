"""Bridge to the `remove-spot-color` skill.

Imports the skill's `remove_spot_color.py` by file path so the app reuses the
exact same PDF logic instead of forking it. The skill remains the single source
of truth; this module just re-exports the functions the web app needs.

The skill location defaults to ~/.claude/skills/remove-spot-color/ and can be
overridden with the SPOT_COLOR_SKILL environment variable (point it at the
remove_spot_color.py file).
"""
import importlib.util
import os
from pathlib import Path

_DEFAULT = Path.home() / ".claude" / "skills" / "remove-spot-color" / "remove_spot_color.py"


def _resolve_path():
    return Path(os.environ.get("SPOT_COLOR_SKILL", _DEFAULT)).expanduser()


def _load():
    path = _resolve_path()
    if not path.is_file():
        raise RuntimeError(
            f"Could not find the remove-spot-color skill at {path}.\n"
            "Install the skill, or set SPOT_COLOR_SKILL to its remove_spot_color.py path."
        )
    spec = importlib.util.spec_from_file_location("remove_spot_color", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Absolute path to the skill file (handy for the dev-server reloader to watch).
SKILL_PATH = _resolve_path()
_skill = _load()

# Re-exported skill API
available_plates = _skill.available_plates
remove_plates = _skill.remove_plates
NoMatchError = _skill.NoMatchError
default_output = _skill._default_output

__all__ = ["available_plates", "remove_plates", "NoMatchError", "default_output", "SKILL_PATH"]
