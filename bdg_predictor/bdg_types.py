"""Shared type aliases (previously imported but missing)."""
from typing import Any, Dict

# Predictor.generate_prediction() returns a plain dict; keep the alias
# permissive rather than pretending every key is statically known.
PredictionDict = Dict[str, Any]
DrawRow = Dict[str, Any]
