"""
Deep Sequence Model (LSTM)
===========================
A persistent PyTorch LSTM network that learns draw-number transitions
from the live API history and improves on every polling cycle.

Architecture
------------
Embedding(10 → 32) → LSTM(2 layers, 256 hidden) → Dropout → Linear(256 → 10)
Input : sequence of the last SEQ_LEN draw numbers  (0-9 each)
Output: logits for the next draw number            (0-9)

How it learns
-------------
1. First run  → cold-start training on all available API draws (EPOCHS_INIT epochs)
2. Each poll  → incremental update with the latest window  (EPOCHS_UPDATE epochs)
3. Weights saved to disk after every training pass
   → model keeps accumulating knowledge across process restarts

Fallback
--------
If PyTorch is not installed the module silently disables itself.
Install once with:  pip install torch  (~2 GB on Windows)
"""

# pyright: reportPossiblyUnboundVariable=false, reportOptionalCall=false
import os
import logging
import random
import tempfile
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def checkpoint_disabled() -> bool:
    """True when BDG_DISABLE_CHECKPOINT opts out of checkpoint I/O.

    The backtest sets this so a checkpoint trained on later (future,
    relative to the walk-forward window) draws can never leak into
    evaluation, and so backtest runs never overwrite the live
    checkpoint either.
    """
    return os.getenv("BDG_DISABLE_CHECKPOINT", "").strip().lower() in {
        "1", "true", "yes", "on"}

# ---------------------------------------------------------------------------
# Optional torch import – module works without it (Markov fallback takes over)
# ---------------------------------------------------------------------------
try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    TORCH_AVAILABLE = True
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    optim = None  # type: ignore[assignment]
    TORCH_AVAILABLE = False
    logger.warning(
        "PyTorch not installed – DeepSequenceModel disabled.\n"
        "  Install with: pip install torch\n"
        "  Falling back to Markov-chain LLMSequenceAI."
    )


# ---------------------------------------------------------------------------
# Neural network definition
# ---------------------------------------------------------------------------
if TORCH_AVAILABLE:
    class _LSTMNet(nn.Module):
        """
        2-layer LSTM that embeds draw numbers and predicts the next one.

        Parameters
        ----------
        vocab_size  : number of distinct tokens (10 for digits 0-9)
        embed_dim   : embedding dimension per token
        hidden_size : LSTM hidden state width
        num_layers  : stacked LSTM depth
        dropout     : dropout probability (applied between LSTM layers and
                      before the final linear projection)
        """

        def __init__(
            self,
            vocab_size: int = 10,
            embed_dim: int = 32,
            hidden_size: int = 256,
            num_layers: int = 2,
            dropout: float = 0.25,
        ) -> None:
            super().__init__()
            self.embedding = nn.Embedding(vocab_size, embed_dim)
            self.lstm = nn.LSTM(
                embed_dim,
                hidden_size,
                num_layers=num_layers,
                batch_first=True,
                dropout=dropout if num_layers > 1 else 0.0,
            )
            self.dropout = nn.Dropout(dropout)
            self.fc = nn.Linear(hidden_size, vocab_size)

        def forward(self, x: "torch.Tensor") -> "torch.Tensor":
            # x: (batch, seq_len)  int64
            emb = self.embedding(x)            # (batch, seq_len, embed_dim)
            out, _ = self.lstm(emb)            # (batch, seq_len, hidden)
            out = self.dropout(out[:, -1, :])  # last timestep  (batch, hidden)
            return self.fc(out)                # (batch, vocab_size) logits


# ---------------------------------------------------------------------------
# High-level model manager  (training / inference / persistence)
# ---------------------------------------------------------------------------
class DeepSequenceModel:
    """
    Manages an _LSTMNet: training, incremental updates, persistence,
    and probability inference.

    Usage (inside pattern_detector / main)
    ----------------------------------------
    model = get_global_model()          # singleton

    # Full training (first run or explicit refresh)
    model.train_full(draws)             # draws: list[int], newest-first

    # Incremental update after each poll
    model.update(draws)

    # Inference
    probs = model.predict(recent_context)   # -> {0:0.12, 1:0.08, ...}
    summary = model.get_summary(recent_context)
    """

    # Hyper-parameters
    SEQ_LEN: int = 20        # how many previous draws feed each prediction
    BATCH_SIZE: int = 32
    EPOCHS_INIT: int = 30    # cold-start training epochs
    EPOCHS_UPDATE: int = 5   # epochs per incremental update
    LR: float = 1e-3

    def __init__(self, model_path: str,
                 disable_checkpoint: Optional[bool] = None) -> None:
        self.model_path = model_path
        self._device = torch.device("cpu") if TORCH_AVAILABLE else None
        self._net: Optional[Any] = None
        self._optimizer: Optional[Any] = None
        self.trained_draws: int = 0
        self.loss_history: List[float] = []
        self.checkpoint_loaded: bool = False
        # The environment opt-out always wins; an explicit True lets
        # get_global_model(isolated=True) isolate without mutating
        # process-global environment state (unsafe in a threaded
        # server). The flag is per-instance so an isolated model can
        # never save over the live checkpoint after the env flag is
        # cleared, either.
        self.checkpoint_disabled: bool = (
            checkpoint_disabled() or bool(disable_checkpoint))
        # Serialises training vs inference on this instance: the API
        # server is threaded and train()/eval() mutate shared net
        # state. RLock because get_summary() calls predict().
        self._lock = threading.RLock()

        if TORCH_AVAILABLE:
            self._build()
            if self.checkpoint_disabled:
                logger.info(
                    "[LSTM] Checkpoint loading disabled "
                    "(BDG_DISABLE_CHECKPOINT); starting untrained.")
            elif os.path.isfile(model_path):
                try:
                    self._load()
                except Exception:
                    # A corrupt/incompatible checkpoint must not brick
                    # the singleton: fall back to a fresh untrained net.
                    logger.exception(
                        "[LSTM] Could not load checkpoint %s; "
                        "starting untrained.", model_path)
                    self.trained_draws = 0
                    self.loss_history = []
                    self.checkpoint_loaded = False
                    self._build()
                else:
                    self.checkpoint_loaded = True
                    logger.info(
                        f"[LSTM] Loaded weights from {model_path}  "
                        f"(trained on {self.trained_draws} draws, "
                        f"last loss={self._last_loss():.4f})"
                    )
            else:
                logger.info("[LSTM] No saved weights found – model will train from scratch.")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _build(self) -> None:
        self._net = _LSTMNet().to(self._device)
        self._optimizer = optim.Adam(self._net.parameters(), lr=self.LR)

    def _last_loss(self) -> float:
        return self.loss_history[-1] if self.loss_history else float("nan")

    def _save(self) -> None:
        """Atomically persist the checkpoint (temp file + os.replace).

        A crash or serialisation failure mid-write must never leave a
        truncated checkpoint at ``model_path``: the payload is written
        to a temp file in the same directory, fsynced, then renamed
        over the target. On failure the previous checkpoint (if any)
        is left untouched and the temp file is removed. Save errors
        are logged, not raised, so training callers keep running.
        """
        if not TORCH_AVAILABLE or self._net is None:
            return
        if getattr(self, "checkpoint_disabled", False) or checkpoint_disabled():
            logger.debug("[LSTM] Checkpoint saving disabled "
                         "(isolated model or BDG_DISABLE_CHECKPOINT).")
            return
        dir_ = os.path.dirname(os.path.abspath(self.model_path))
        os.makedirs(dir_, exist_ok=True)
        payload = {
            "model_state": self._net.state_dict(),
            "optimizer_state": self._optimizer.state_dict(),  # type: ignore[union-attr]
            "trained_draws": self.trained_draws,
            "loss_history": self.loss_history[-500:],
        }
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=dir_,
                prefix=os.path.basename(self.model_path) + ".",
                suffix=".tmp")
            with os.fdopen(fd, "wb") as fh:
                torch.save(payload, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.model_path)
            tmp_path = None
        except Exception:
            logger.exception("[LSTM] Could not save checkpoint %s",
                             self.model_path)
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _load(self) -> None:
        ckpt = torch.load(self.model_path, map_location=self._device, weights_only=True)
        if not isinstance(ckpt, dict) or "model_state" not in ckpt \
                or "optimizer_state" not in ckpt:
            raise ValueError("checkpoint is missing model/optimizer state")
        self._net.load_state_dict(ckpt["model_state"])  # type: ignore[union-attr]
        self._optimizer.load_state_dict(ckpt["optimizer_state"])  # type: ignore[union-attr]
        self.trained_draws = int(ckpt.get("trained_draws", 0))
        self.loss_history = list(ckpt.get("loss_history", []))

    def _make_samples(self, draws: List[int]):
        """
        Convert a newest-first draw list into supervised (input_seq, label) pairs.

        Input  : the SEQ_LEN draws before position i  (chronological order)
        Label  : the draw at position i
        """
        chron = list(reversed(draws))   # oldest-first
        samples = []
        for i in range(self.SEQ_LEN, len(chron)):
            x = chron[i - self.SEQ_LEN : i]
            y = chron[i]
            samples.append((x, y))
        return samples

    def _run_training(self, draws: List[int], epochs: int) -> None:
        """Core training loop."""
        if not TORCH_AVAILABLE or self._net is None:
            return
        samples = self._make_samples(draws)
        if len(samples) < self.BATCH_SIZE:
            logger.warning(
                f"[LSTM] Not enough samples ({len(samples)}) for a full batch – skipping."
            )
            return

        criterion = nn.CrossEntropyLoss()
        self._net.train()
        final_loss = 0.0

        for _epoch in range(epochs):
            random.shuffle(samples)
            epoch_loss = 0.0
            n_batches = 0

            for i in range(0, len(samples), self.BATCH_SIZE):
                batch = samples[i : i + self.BATCH_SIZE]
                xs = torch.tensor(
                    [s[0] for s in batch], dtype=torch.long, device=self._device
                )
                ys = torch.tensor(
                    [s[1] for s in batch], dtype=torch.long, device=self._device
                )

                self._optimizer.zero_grad()           # type: ignore[union-attr]
                logits = self._net(xs)
                loss = criterion(logits, ys)
                loss.backward()
                nn.utils.clip_grad_norm_(self._net.parameters(), 1.0)
                self._optimizer.step()               # type: ignore[union-attr]

                epoch_loss += loss.item()
                n_batches += 1

            final_loss = epoch_loss / max(n_batches, 1)
            self.loss_history.append(final_loss)

        self.trained_draws = len(draws)
        self._save()
        logger.info(
            f"[LSTM] Training done – draws={len(draws)}, epochs={epochs}, "
            f"samples={len(samples)}, final_loss={final_loss:.4f}"
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    @property
    def is_ready(self) -> bool:
        """True when the model has been trained on at least SEQ_LEN+1 draws."""
        return TORCH_AVAILABLE and self._net is not None and self.trained_draws > self.SEQ_LEN

    @property
    def model_available(self) -> bool:
        """True when PyTorch is installed (model can actually train)."""
        return TORCH_AVAILABLE and self._net is not None

    def train_full(self, draws: List[int]) -> None:
        """Cold-start full training on all available draws."""
        if not TORCH_AVAILABLE:
            return
        logger.info(f"[LSTM] Cold-start training on {len(draws)} draws …")
        with self._lock:
            self._run_training(draws, self.EPOCHS_INIT)

    def update(self, draws: List[int]) -> None:
        """Incremental update on the latest draw window (called every poll)."""
        if not TORCH_AVAILABLE:
            return
        with self._lock:
            self._run_training(draws, self.EPOCHS_UPDATE)

    def predict(self, recent_context: List[int]) -> Dict[int, float]:
        """Thread-safe wrapper around :meth:`_predict`."""
        with self._lock:
            return self._predict(recent_context)

    def _predict(self, recent_context: List[int]) -> Dict[int, float]:
        """
        Return a probability distribution {0: p0, 1: p1, …, 9: p9} for the
        next draw given the most-recent draws in *recent_context* (newest-first).
        """
        if not self.is_ready:
            return {i: 0.1 for i in range(10)}

        # Build a SEQ_LEN window in chronological order
        chron = list(reversed(recent_context[: self.SEQ_LEN]))
        # Pad with median value (5) if context is shorter than SEQ_LEN
        while len(chron) < self.SEQ_LEN:
            chron.insert(0, 5)

        self._net.eval()  # type: ignore[union-attr]
        with torch.no_grad():
            x = torch.tensor(
                [chron[-self.SEQ_LEN :]], dtype=torch.long, device=self._device
            )
            logits = self._net(x)                         # (1, 10)
            probs = torch.softmax(logits, dim=-1).squeeze(0).tolist()

        return {i: float(probs[i]) for i in range(10)}

    def get_summary(self, recent_context: List[int]) -> Dict[str, Any]:
        """Return inference results + model diagnostics for logging / scoring."""
        probs = self.predict(recent_context)
        top = max(probs.items(), key=lambda kv: kv[1])
        return {
            "scores": probs,
            "top_prediction": top[0],
            "top_confidence": top[1],
            "trained_draws": self.trained_draws,
            "is_trained": self.is_ready,
            "last_loss": self._last_loss(),
            "model_available": TORCH_AVAILABLE,
        }


# ---------------------------------------------------------------------------
# Module-level singleton  (one model shared across all imports)
# ---------------------------------------------------------------------------
_GLOBAL_MODEL: Optional["DeepSequenceModel"] = None
_STASHED_MODEL: Optional["DeepSequenceModel"] = None
# Guards every read/swap of the two globals above. The API server is
# threaded, so two threads racing into/out of isolation must not both
# stash (the second would overwrite the live model with the isolated
# one) or both construct a singleton. Construction happens under the
# lock too: it is rare, and correctness beats a slow first call.
_GLOBAL_MODEL_LOCK = threading.RLock()


def _model_is_trained(model: Optional["DeepSequenceModel"]) -> bool:
    return bool(model is not None and (
        getattr(model, "checkpoint_loaded", False)
        or getattr(model, "is_ready", False)
        or getattr(model, "trained_draws", 0)))


def _model_is_isolated(model: Optional["DeepSequenceModel"]) -> bool:
    # ``is True`` (not truthiness): only a real per-instance opt-out
    # counts, never a stray truthy attribute.
    return model is not None and \
        getattr(model, "checkpoint_disabled", None) is True


def _default_model_path(model_path: Optional[str],
                        current: Optional["DeepSequenceModel"]) -> str:
    if model_path:
        return model_path
    if current is not None and getattr(current, "model_path", None):
        return str(current.model_path)
    from config import Config  # lazy -- avoids circular import at module load
    return Config.LSTM_MODEL_PATH


def _make_isolated_model(model_path: str) -> "DeepSequenceModel":
    # When the env flag is set the constructor already disables
    # checkpoint I/O; only an explicit isolated=True request needs
    # the flag passed through.
    if checkpoint_disabled():
        model = DeepSequenceModel(model_path)
    else:
        model = DeepSequenceModel(model_path, disable_checkpoint=True)
    try:
        model.checkpoint_disabled = True
    except Exception:
        pass
    return model


def get_global_model(model_path: Optional[str] = None,
                     isolated: Optional[bool] = None) -> "DeepSequenceModel":
    """
    Return (and lazily create) the process-wide DeepSequenceModel singleton.

    Parameters
    ----------
    model_path : path to save/load weights.  Defaults to Config.LSTM_MODEL_PATH
                 but Config is imported lazily to avoid circular imports.
    isolated   : True forces an untrained, checkpoint-disabled model
                 (backtest/sample isolation) without mutating the
                 process environment; the live singleton is stashed
                 and restored by the next non-isolated call. The
                 BDG_DISABLE_CHECKPOINT env flag forces isolation
                 too and cannot be overridden by ``isolated=False``.

    Isolation invariants (all under ``_GLOBAL_MODEL_LOCK``):

    * The stash is written only when empty. Re-calling while
      isolated returns the same isolated model -- even if it has
      been trained on isolation-only data in the meantime -- and
      never overwrites the stashed live model with it.
    * Concurrent isolated callers therefore share one instance.
    * The first non-isolated call restores the stashed live model
      exactly; with no stash, an isolated placeholder is replaced by
      a live model that may load its checkpoint.
    """
    global _GLOBAL_MODEL, _STASHED_MODEL
    with _GLOBAL_MODEL_LOCK:
        want_isolated = checkpoint_disabled() or isolated is True
        if want_isolated:
            if _GLOBAL_MODEL is not None and not _model_is_isolated(_GLOBAL_MODEL):
                # Live singleton (trained or not): serving/training it
                # under isolation would leak live data in, or
                # isolation training back into the live model. Stash
                # it -- but only if no live model is already stashed.
                if _STASHED_MODEL is None:
                    _STASHED_MODEL = _GLOBAL_MODEL
                else:
                    logger.warning(
                        "[LSTM] Live model already stashed; discarding "
                        "the current singleton instead of overwriting "
                        "the stash.")
                logger.info("[LSTM] Isolating live singleton "
                            "(checkpoint disabled).")
                _GLOBAL_MODEL = _make_isolated_model(
                    _default_model_path(model_path, _STASHED_MODEL))
            elif _GLOBAL_MODEL is None:
                _GLOBAL_MODEL = _make_isolated_model(
                    _default_model_path(model_path, None))
            # else: isolated model already serving (possibly trained
            # on isolation-only data since); keep it and, crucially,
            # leave the stash holding the live model untouched.
        else:
            if _STASHED_MODEL is not None:
                _GLOBAL_MODEL = _STASHED_MODEL
                _STASHED_MODEL = None
            elif _model_is_isolated(_GLOBAL_MODEL):
                # Isolation came first (no live model to restore):
                # replace the placeholder so the checkpoint can load.
                _GLOBAL_MODEL = DeepSequenceModel(
                    _default_model_path(model_path, _GLOBAL_MODEL))
            elif _GLOBAL_MODEL is None:
                _GLOBAL_MODEL = DeepSequenceModel(
                    _default_model_path(model_path, None))
        return _GLOBAL_MODEL
