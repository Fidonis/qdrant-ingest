"""How a YAML syntax error of a configuration file is reported."""

import yaml


def syntax_error(exc: yaml.YAMLError) -> str:
    """Where the error is: line and column only."""
    mark = getattr(exc, "problem_mark", None)
    if mark is None:
        return "invalid YAML"
    return f"invalid YAML at line {mark.line + 1}, column {mark.column + 1}"
