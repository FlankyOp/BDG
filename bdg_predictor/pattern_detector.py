"""
Pattern Detector Module
Analyzes game patterns for size, color, streaks, and cycles.
"""

import logging
from typing import Any, List, Dict
from collections import Counter
from config import Config
from wingo import (NUMBER_COLOR_MAP, NUMBER_COLORS,
                   color_matches as _wingo_color_matches,
                   get_color as _wingo_color, get_colors as _wingo_colors,
                   get_size as _wingo_size)

logger = logging.getLogger(__name__)


class SizeMapper:
    """Maps numbers to sizes."""
    
    @staticmethod
    def get_size(number: int) -> str:
        """
        Determine size from number.
        0-4: Small, 5-9: Big
        """
        return _wingo_size(number)
    
    @staticmethod
    def numbers_to_sizes(numbers: List[int]) -> List[str]:
        """Convert list of numbers to sizes."""
        return [SizeMapper.get_size(n) for n in numbers]


class ColorMapper:
    """Maps numbers to colors."""
    
    COLOR_MAP = dict(NUMBER_COLOR_MAP)  # single source: wingo.py
    COLORS_MAP = dict(NUMBER_COLORS)

    @staticmethod
    def get_color(number: int) -> str:
        """Primary color for a number (5=Green, 0=Red)."""
        return _wingo_color(number)

    @staticmethod
    def get_colors(number: int):
        """All colors for a number (0=(Red,Violet), 5=(Green,Violet))."""
        return _wingo_colors(number)

    @staticmethod
    def color_matches(predicted: str, actual_number: int) -> bool:
        """True if predicted color hits actual number (Violet hits 0/5)."""
        return _wingo_color_matches(predicted, actual_number)
    
    @staticmethod
    def numbers_to_colors(numbers: List[int]) -> List[str]:
        """Convert list of numbers to colors."""
        return [ColorMapper.get_color(n) for n in numbers]


class LLMSequenceAI:
    """Deterministic token-style sequence learner trained on recent draw history.

    This is not a true large language model. It applies the same next-token idea
    to draw numbers by learning 1-gram to N-gram transitions from the last API
    history window and then blending those sequence signals with a global prior.
    """

    def __init__(self, recent_draws: List[int], max_context: int = Config.SEQUENCE_MAX_CONTEXT):
        self.draws = list(reversed(recent_draws[:Config.SEQUENCE_LOOKBACK_DRAWS]))
        self.max_context = max(1, min(max_context, 5))
        self.transitions: Dict[int, Dict[tuple[int, ...], Counter[int]]] = {
            order: {} for order in range(1, self.max_context + 1)
        }
        self.frequencies: Counter[int] = Counter()
        self._train()

    def _train(self) -> None:
        """Train the sequence model on chronological draws."""
        for index, number in enumerate(self.draws):
            self.frequencies[number] += 1
            for order in range(1, self.max_context + 1):
                if index < order:
                    continue

                context = tuple(self.draws[index - order:index])
                bucket = self.transitions[order].setdefault(context, Counter())
                bucket[number] += 1

    def _base_distribution(self) -> Dict[int, float]:
        total = sum(self.frequencies.values())
        if total <= 0:
            return {number: 0.1 for number in range(10)}

        # Laplace smoothing prevents zero-probability dead ends.
        denominator = total + 10
        return {
            number: (self.frequencies.get(number, 0) + 1) / denominator
            for number in range(10)
        }

    def predict_next(self, recent_context: List[int]) -> Dict[int, float]:
        """Return normalized next-number probabilities for the newest-first context."""
        scores = self._base_distribution()
        if not recent_context:
            return scores

        normalized_context = [int(number) for number in recent_context[:self.max_context]]
        weight_plan = {
            1: 0.20,
            2: 0.30,
            3: 0.50,
            4: 0.60,
            5: 0.70,
        }

        for order in range(1, min(len(normalized_context), self.max_context) + 1):
            context = tuple(reversed(normalized_context[:order]))
            transitions = self.transitions[order].get(context)
            if not transitions:
                continue

            total = sum(transitions.values())
            if total <= 0:
                continue

            blend_weight = weight_plan.get(order, 0.50)
            for number, count in transitions.items():
                scores[number] += (count / total) * blend_weight

        # Penalize immediate repeats unless the last 3 draws form a streak.
        if normalized_context:
            latest = normalized_context[0]
            is_short_streak = len(normalized_context) >= 3 and len(set(normalized_context[:3])) == 1
            if not is_short_streak:
                scores[latest] *= 0.72

        total_score = sum(scores.values()) or 1.0
        return {number: score / total_score for number, score in scores.items()}

    def get_model_summary(self, recent_context: List[int]) -> Dict[str, Any]:
        """Return sequence diagnostics useful for downstream scoring and logging."""
        probabilities = self.predict_next(recent_context)
        ranked = sorted(probabilities.items(), key=lambda item: item[1], reverse=True)

        return {
            "scores": {number: probabilities.get(number, 0.0) for number in range(10)},
            "top_prediction": ranked[0][0] if ranked else None,
            "top_confidence": ranked[0][1] if ranked else 0.0,
            "context": recent_context[:self.max_context],
            "trained_draws": len(self.draws),
            "max_context": self.max_context,
        }


class PatternDetector:
    """Detects patterns in game results."""
    
    def __init__(self, draws: List[int], isolated=None):
        """
        Initialize pattern detector.

        Args:
            draws: List of recent draw numbers (up to 500)
            isolated: True forces the untrained/checkpoint-disabled
                LSTM singleton (see sequence_model.get_global_model)
                without toggling process-global environment state.
        """
        # Draws are expected newest-first from API/main polling.
        self.draws = draws
        self.isolated = isolated
        self.sizes = SizeMapper.numbers_to_sizes(draws)
        self.colors = ColorMapper.numbers_to_colors(draws)
    
    # ==================== SIZE PATTERNS ====================
    
    def detect_size_pattern(self) -> Dict[str, Any]:
        """
        Detect size patterns: alternating, repeating, streaks, mixed.
        
        Returns:
            Dictionary with detected patterns
        """
        patterns: Dict[str, Any] = {
            "alternating": self._detect_alternating_pattern(),
            "repeating": self._detect_repeating_pattern(),
            "current_streak": self._detect_current_streak(),
            "streak_history": self._detect_streak_history(),
            "pattern_type": None,
            "pattern_strength": 0.0
        }
        
        # Determine strongest pattern
        if patterns["alternating"]["found"]:
            patterns["pattern_type"] = "Alternating"
            patterns["pattern_strength"] = patterns["alternating"]["strength"]
        elif patterns["repeating"]["found"]:
            patterns["pattern_type"] = "Repeating"
            patterns["pattern_strength"] = patterns["repeating"]["strength"]
        elif patterns["current_streak"]["length"] >= 3:
            patterns["pattern_type"] = "Streak"
            patterns["pattern_strength"] = min(0.9, patterns["current_streak"]["length"] / 5)
        
        return patterns
    
    def _detect_alternating_pattern(self) -> Dict[str, Any]:
        """
        Detect alternating B/S or S/B pattern - ENHANCED with lower thresholds.
        More sensitive to real data patterns.
        """
        if len(self.sizes) < 4:
            return {"found": False, "strength": 0.0, "details": "Insufficient data"}
        
        # Check both windows: 10 and 15 draws
        recent = list(reversed(self.sizes[:15]))
        alt_count = sum(1 for i in range(1, len(recent)) if recent[i] != recent[i - 1])
        ratio = alt_count / max(len(recent) - 1, 1)

        # ✓ IMPROVED: 90% → 75% threshold for better sensitivity
        if ratio >= 0.75:
            # Better strength calibration
            if ratio >= 0.90:
                calibrated_strength = 0.85
                confidence = "high"
            elif ratio >= 0.80:
                calibrated_strength = 0.75
                confidence = "medium-high"
            else:
                calibrated_strength = 0.65
                confidence = "medium"
            
            logger.info(f"Alternating size pattern detected (ratio={ratio:.2f}, strength={calibrated_strength:.2f})")
            return {
                "found": True,
                "strength": min(0.90, calibrated_strength),
                "confidence": confidence,
                "pattern": recent,
                "ratio": ratio,
                "next_expected": "Small" if recent[-1] == "Big" else "Big"
            }
        
        return {"found": False, "strength": 0.0, "details": "Ratio below threshold"}
    
    def _detect_repeating_pattern(self) -> Dict[str, Any]:
        """
        Detect repeating pair patterns like (Small, Small), (Big, Big), (Small, Small)...
        This looks for a pattern that repeats every 2 pairs.
        """
        if len(self.sizes) < 8:
            return {"found": False, "strength": 0.0}
        
        recent = list(reversed(self.sizes[:16]))
        pairs = [tuple(recent[i:i+2]) for i in range(0, len(recent) - 1, 2)]
        
        if len(pairs) >= 4:
            # Check for 2-pair cycle: pairs[0]==pairs[2], pairs[1]==pairs[3], etc.
            matches = 0
            total_checks = 0
            for i in range(len(pairs) - 2):
                total_checks += 1
                if pairs[i] == pairs[i+2]:
                    matches += 1
            
            match_ratio = matches / max(total_checks, 1)
            
            if match_ratio >= 0.75 and matches >= 2:
                calibrated_strength = 0.60 + (match_ratio * 0.25)
                logger.info(f"Repeating pair pattern detected (ratio={match_ratio:.2f})")
                return {
                    "found": True,
                    "strength": min(0.88, calibrated_strength),
                    "pattern": pairs[0],
                    "next_expected": pairs[len(pairs) % 2]
                }
        
        return {"found": False, "strength": 0.0}
    
    def _detect_current_streak(self) -> Dict[str, Any]:
        """Detect current streak (consecutive same values)."""
        if not self.sizes:
            return {"length": 0, "type": None, "direction": None}
        
        current = self.sizes[0]
        length = 1

        for i in range(1, len(self.sizes)):
            if self.sizes[i] == current:
                length += 1
            else:
                break
        
        return {
            "length": length,
            "type": current,
            "direction": "will_reverse" if length >= 3 else "may_continue"
        }
    
    def _detect_streak_history(self) -> List[Dict[str, Any]]:
        """Analyze historical streaks."""
        streaks: List[Dict[str, Any]] = []
        if not self.sizes:
            return streaks
        
        chrono_sizes = list(reversed(self.sizes))
        current_type = chrono_sizes[0]
        current_length = 1

        for i in range(1, len(chrono_sizes)):
            if chrono_sizes[i] == current_type:
                current_length += 1
            else:
                if current_length >= 2:
                    streaks.append({
                        "type": current_type,
                        "length": current_length
                    })
                current_type = chrono_sizes[i]
                current_length = 1
        
        return streaks
    
    # ==================== COLOR PATTERNS ====================
    
    def detect_color_pattern(self) -> Dict[str, Any]:
        """
        Detect color patterns: 1A1B, 2A2B, 3A3B, etc.
        
        Returns:
            Dictionary with detected color patterns
        """
        patterns: Dict[str, Any] = {
            "nAnB_pattern": self._detect_nAnB_pattern(),
            "color_cycle": self._detect_color_cycle(),
            "dominant_color": self._get_dominant_color(),
            "pattern_type": None,
            "pattern_strength": 0.0
        }
        
        if patterns["nAnB_pattern"]["type"]:
            patterns["pattern_type"] = patterns["nAnB_pattern"]["type"]
            patterns["pattern_strength"] = patterns["nAnB_pattern"]["strength"]
        elif patterns["color_cycle"]["detected"]:
            patterns["pattern_type"] = "Color Cycle"
            patterns["pattern_strength"] = patterns["color_cycle"]["strength"]
        
        return patterns
    
    def _detect_nAnB_pattern(self) -> Dict[str, Any]:
        """Detect nAnB patterns (1A1B..4A4B), including in-progress runs.

        Chronological run-length analysis: completed A^n B^n predicts A
        next; a partial final run (e.g. RR GG RR G, or a lone RR G)
        predicts the final colour continues until its run reaches n.
        Confidence is "high" only with >=2 complete cycles of n>=2; a
        single segment/partial is medium/low and its strength stays
        below the probability engine's 0.65 signal threshold unless
        corroborated by repetition. 1A1B (plain alternation) is
        capped at medium confidence / 0.70 strength however often it
        repeats, and needs >=2 full cycles to count at all.
        """
        if len(self.colors) < 3:
            return {"type": None, "strength": 0.0}
        recent = list(reversed(self.colors[:24]))
        runs = []  # (colour, length) chronological
        for c in recent:
            if runs and runs[-1][0] == c:
                runs[-1] = (c, runs[-1][1] + 1)
            else:
                runs.append((c, 1))
        lone_partial = None
        for n in [2, 3, 4, 1]:
            if len(runs) < 2:
                continue
            last_colour, last_len = runs[-1]
            if last_len > n:
                continue
            # Count consecutive full-length alternating runs ending at
            # (or just before) the final run, two colours only.
            colours = {last_colour}
            full_runs = 0
            idx = len(runs) - 1
            if last_len == n:
                full_runs = 1
            idx -= 1  # full runs are counted before the final run
            while idx >= 0 and runs[idx][1] == n:
                colours.add(runs[idx][0])
                if len(colours) > 2:
                    break
                full_runs += 1
                idx -= 1
            if len(colours) != 2:
                continue
            in_progress = last_len < n
            # A lone complete run plus a partial next run (RR G) is
            # a partial pattern worth reporting at low confidence;
            # anything else needs at least two full runs, and 1A1B
            # needs two full cycles (four alternating runs).
            if in_progress:
                if full_runs < 1:
                    continue
            elif full_runs < (4 if n == 1 else 2):
                continue
            cycles = full_runs // 2
            # Next colour: continue a partial run; after a completed
            # B run the cycle restarts with the other colour.
            if in_progress:
                next_colour = last_colour
            else:
                next_colour = runs[-2][0]
            base = 0.55 + n * 0.04
            strength = base + 0.08 * min(cycles, 3)
            if cycles < 2:
                strength = min(strength, 0.64)
            if in_progress and full_runs < 2:
                # Lone RR G-style partial: weakest signal.
                strength = min(strength, 0.60)
            confidence = "high" if cycles >= 2 else \
                ("medium" if cycles == 1 else "low")
            if n == 1:
                # Repeated alternation alone never earns high
                # confidence, however long it runs.
                strength = min(strength, 0.70)
                if confidence == "high":
                    confidence = "medium"
            result = {
                "type": f"{n}A{n}B",
                "strength": round(min(0.88, strength), 3),
                "confidence": confidence,
                "cycles": cycles,
                "in_progress": in_progress,
                "pattern": recent,
                "next_color": next_colour,
            }
            if in_progress and full_runs < 2:
                # Weakest signal: keep it only as a fallback, so a
                # corroborated pattern (or a completed segment
                # below, e.g. RRR GG reading as RR GG) wins over a
                # lone partial reading of the same tail.
                if lone_partial is None:
                    lone_partial = result
                continue
            return result
        # Fallback: a completed A^n B^n segment at the very end whose
        # A run merges into a longer preceding run (run-length view
        # rejects it). Single segment only: capped strength/confidence.
        for n in [2, 3, 4]:
            if len(recent) >= 2 * n:
                segment = recent[-2 * n:]
                first, second = segment[:n], segment[n:]
                if (len(set(first)) == 1 and len(set(second)) == 1
                        and first[0] != second[0]):
                    return {
                        "type": f"{n}A{n}B",
                        "strength": 0.60,
                        "confidence": "medium",
                        "cycles": 1,
                        "in_progress": False,
                        "pattern": segment,
                        "next_color": first[0],
                    }
        if lone_partial is not None:
            return lone_partial
        return {"type": None, "strength": 0.0}

    def _detect_color_cycle(self) -> Dict[str, Any]:
        """
        Detect repeating color cycles - ENHANCED with better sensitivity.
        """
        if len(self.colors) < 4:
            return {"detected": False, "strength": 0.0}
        
        # Extended from 9 to 12 draws for validation
        recent = list(reversed(self.colors[:12]))

        # Check for 3-color and 2-color cycles
        for cycle_length in [3, 2]:
            if len(recent) >= cycle_length * 2:
                cycle = recent[:cycle_length]
                matches = sum(1 for i in range(cycle_length, len(recent))
                             if recent[i] == cycle[(i - cycle_length) % cycle_length])
                ratio = matches / max(len(recent) - cycle_length, 1)
                
                # ✓ IMPROVED: Lower thresholds for better sensitivity
                # 80% → 65% for 3-color, 72% → 60% for 2-color
                threshold = 0.65 if cycle_length == 3 else 0.60
                
                if ratio >= threshold:
                    # Better strength calibration
                    if ratio >= 0.85:
                        calibrated_strength = 0.85
                        confidence = "high"
                    elif ratio >= 0.75:
                        calibrated_strength = 0.75
                        confidence = "medium-high"
                    else:
                        calibrated_strength = 0.65
                        confidence = "medium"
                    
                    logger.info(f"Color cycle detected (length={cycle_length}, ratio={ratio:.2f}, strength={calibrated_strength:.2f})")
                    return {
                        "detected": True,
                        "cycle_length": cycle_length,
                        "cycle": cycle,
                        "strength": min(0.88, calibrated_strength),
                        "confidence": confidence,
                        "match_ratio": ratio,
                        "next_color": cycle[len(recent) % cycle_length]
                    }
        
        return {"detected": False, "strength": 0.0}
    
    def _get_dominant_color(self) -> Dict[str, Any]:
        """
        Get most frequent color - ENHANCED for better impact on predictions.
        """
        color_count = Counter(self.colors)
        if not color_count:
            return {"color": None, "frequency": 0, "percentage": 0.0, "strength": 0.0}
        
        most_common = color_count.most_common(1)[0]
        percentage = (most_common[1] / len(self.colors)) * 100
        
        # ✓ IMPROVED: Lower thresholds for better color impact
        if percentage >= 55:
            strength = 0.85
            confidence = "high"
        elif percentage >= 50:
            strength = 0.75
            confidence = "medium-high"
        elif percentage >= 45:
            strength = 0.65
            confidence = "medium"
        else:
            strength = 0.50  # Increased from 0.45
            confidence = "medium-low"
        
        return {
            "color": most_common[0],
            "frequency": most_common[1],
            "percentage": percentage,
            "strength": strength,
            "confidence": confidence,
            "color_distribution": dict(color_count)
        }
    
    # ==================== CYCLE DETECTION ====================
    
    def detect_cycles(self) -> List[Dict[str, Any]]:
        """
        Detect repeating cycles (2-round, 3-round, 4-round, 6-round).
        
        Returns:
            List of detected cycles with strength
        """
        cycles: List[Dict[str, Any]] = []
        
        for cycle_length in [2, 3, 4, 6]:
            cycle_data = self._check_cycle(cycle_length)
            if cycle_data["strength"] > 0:
                cycles.append(cycle_data)
        
        return sorted(cycles, key=lambda x: x["strength"], reverse=True)
    
    def _check_cycle(self, cycle_length: int) -> Dict[str, Any]:
        """Check if pattern repeats in given cycle length."""
        if len(self.draws) < cycle_length * 2:
            return {"cycle_length": cycle_length, "strength": 0.0, "pattern": None}

        # Use 4x window for better cycle confirmation on long histories.
        recent = list(reversed(self.draws[:cycle_length * 4]))
        
        # Check if pattern repeats
        pattern = recent[:cycle_length]
        matches = 0
        
        for i in range(cycle_length, len(recent)):
            if recent[i] == pattern[i % cycle_length]:
                matches += 1
    
    # ==================== CYCLE DETECTION ====================
    
    def detect_cycles(self) -> List[Dict[str, Any]]:
        """
        Detect repeating cycles (2-round, 3-round, 4-round, 6-round).
        
        Returns:
            List of detected cycles with strength
        """
        cycles: List[Dict[str, Any]] = []
        
        for cycle_length in [2, 3, 4, 6]:
            cycle_data = self._check_cycle(cycle_length)
            if cycle_data["strength"] > 0:
                cycles.append(cycle_data)
        
        return sorted(cycles, key=lambda x: x["strength"], reverse=True)
    
    def _check_cycle(self, cycle_length: int) -> Dict[str, Any]:
        """Check if pattern repeats in given cycle length."""
        if len(self.draws) < cycle_length * 2:
            return {"cycle_length": cycle_length, "strength": 0.0, "pattern": None}

        # Use 4x window for better cycle confirmation on long histories.
        recent = list(reversed(self.draws[:cycle_length * 4]))
        
        # Check if pattern repeats
        pattern = recent[:cycle_length]
        matches = 0
        
        for i in range(cycle_length, len(recent)):
            if recent[i] == pattern[i % cycle_length]:
                matches += 1
        
        strength = matches / (len(recent) - cycle_length)
        
        if strength > 0.6:  # More than 60% match
            logger.info(f"{cycle_length}-round cycle detected with strength {strength:.2f}")
            return {
                "cycle_length": cycle_length,
                "pattern": pattern,
                "strength": strength,
                "next_number": pattern[len(recent) % cycle_length]
            }
        
        return {"cycle_length": cycle_length, "strength": 0.0, "pattern": None}

    # ==================== SPECTRAL ANALYSIS (FFT) ====================

    def detect_seasonality(self) -> Dict[str, Any]:
        """
        Perform Fast Fourier Transform (FFT) to find hidden periodic 'heartbeats'.
        Detects if numbers repeat with a set frequency (e.g. every 7 rounds).
        """
        if len(self.draws) < 64:
            return {"detected": False, "period": 0, "strength": 0.0}

        try:
            import numpy as np
            # Treat draws as a discrete signal
            signal = np.array(list(reversed(self.draws)))
            signal = signal - np.mean(signal) # Remove DC offset
            
            n = len(signal)
            fhat = np.fft.fft(signal, n)
            psd = fhat * np.conj(fhat) / n
            freq = (1/(1*n)) * np.arange(n)
            L = np.arange(1, np.floor(n/2), dtype='int')
            
            # Find dominant frequency (excluding noise and near-zero)
            max_idx = L[np.argmax(psd[L])]
            dom_freq = freq[max_idx]
            period = 1 / dom_freq if dom_freq > 0 else 0
            strength = float(np.abs(psd[max_idx]) / np.sum(np.abs(psd[L])))

            if strength >= Config.FFT_MIN_STRENGTH and 2 < period < 20:
                logger.info(f"[FFT] Detected seasonality heartbeat: every {period:.1f} rounds (strength={strength:.2f})")
                return {
                    "detected": True,
                    "period": float(period),
                    "strength": strength,
                    "next_peak_offset": int((n % period))
                }
        except ImportError:
            logger.warning("[FFT] numpy not installed, spectral analysis disabled.")
        except Exception as e:
            logger.error(f"[FFT] Error in spectral analysis: {e}")

        return {"detected": False, "period": 0, "strength": 0.0}

    # ==================== UTILITY METHODS ====================
    
    def get_size_distribution(self) -> Dict[str, int]:
        """Get Big/Small distribution."""
        size_count = Counter(self.sizes)
        return dict(size_count)
    
    def get_number_frequency(self) -> Dict[int, int]:
        """Get frequency of each number 0-9."""
        freq = Counter(self.draws)
        return {i: freq.get(i, 0) for i in range(10)}
    
    def analyze_all_patterns(self) -> Dict[str, Any]:
        """Run all pattern detections and return summary."""
        # Try to use the trained LSTM model first; fall back to Markov chain.
        try:
            from sequence_model import get_global_model  # lazy — avoids import cycle
            deep_model = get_global_model(isolated=self.isolated)
            if deep_model.is_ready:
                seq_summary = deep_model.get_summary(self.draws[:20])
                seq_summary["source"] = "lstm"
            else:
                raise RuntimeError("LSTM not ready")
        except Exception:
            markov = LLMSequenceAI(self.draws)
            seq_summary = markov.get_model_summary(self.draws[:Config.SEQUENCE_MAX_CONTEXT])
            seq_summary["source"] = "markov"

        return {
            "size_patterns": self.detect_size_pattern(),
            "color_patterns": self.detect_color_pattern(),
            "cycles": self.detect_cycles(),
            "seasonality": self.detect_seasonality(),
            "sequence_patterns": seq_summary,
            "number_frequency": self.get_number_frequency(),
            "size_distribution": self.get_size_distribution(),
            "recent_draws": self.draws,
            "recent_sizes": self.sizes,
            "recent_colors": self.colors
        }


__all__ = ["PatternDetector", "SizeMapper", "ColorMapper", "LLMSequenceAI"]
