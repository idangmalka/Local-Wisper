"""Tell meeting speakers apart, offline: one voice embedding per transcribed chunk, matched
against the voices heard so far ("Speaker 1", "Speaker 2", ...).

Uses sherpa-onnx (bundles its own ONNX Runtime; has CPython 3.15 Windows wheels) and a 40 MB
NeMo TitaNet-small speaker-embedding model, downloaded once from the sherpa-onnx GitHub release and checked
against its SHA-256. Runs on the CPU in about 0.1-0.2 s per 15 s meeting chunk.

    tracker = SpeakerTracker()            # one per meeting (and per audio source)
    tracker.label(samples_int16_16k)      # -> "Speaker 1" / "Speaker 2" / None (too little speech)
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
_RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
MODELS = {  # file name -> SHA-256 (from the release's checksum.txt)
    "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx":
        "98daf9bcf1c8abf3db374fec4c27a5eda7c58705bb3f180d057b085a72a88bb5",
    "wespeaker_en_voxceleb_resnet34_LM.onnx":
        "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b",
    "nemo_en_titanet_small.onnx":
        "ad4a1802485d8b34c722d2a9d04249662f2ece5d28a7a039063ca22f515a789e",
}
DEFAULT_MODEL = "nemo_en_titanet_small.onnx"
# Cosine similarity at or above which a chunk is the same voice as an existing speaker.
# Tuned with scripts/diarize_eval.py on Windows TTS voices and real speakers: lower merges similar
# voices, higher splits one real voice into several speakers.
DEFAULT_THRESHOLD = 0.5


def model_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LocalWisper" / "models"


def ensure_model(name: str = DEFAULT_MODEL, folder: Path | None = None) -> Path:
    """Return the model path, downloading it the first time (about 40 MB for the default)."""
    folder = folder or model_dir()
    path = folder / name
    if path.exists():
        return path
    import httpx

    folder.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    digest = hashlib.sha256()
    log.info("Downloading speaker model %s", name)
    # IPv4 only: IPv6 connections stall or get reset on some networks (same as the Claude client).
    transport = httpx.HTTPTransport(local_address="0.0.0.0", retries=3)
    with httpx.Client(transport=transport, follow_redirects=True, timeout=60) as client:
        for attempt in range(3):
            digest = hashlib.sha256()
            try:
                with client.stream("GET", _RELEASE + name) as resp:
                    resp.raise_for_status()
                    with tmp.open("wb") as fh:
                        for block in resp.iter_bytes(1 << 20):
                            digest.update(block)
                            fh.write(block)
                break
            except httpx.TransportError:
                if attempt == 2:
                    raise
                log.warning("Speaker model download interrupted, retrying")
    if digest.hexdigest() != MODELS.get(name):
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Checksum mismatch for {name}")
    tmp.replace(path)
    return path


def _voiced(samples: np.ndarray, frame: int = 480) -> np.ndarray:
    """Drop pauses (30 ms frames well below the chunk's loud level) so silence does not dilute the voice."""
    x = samples.astype(np.float32) / 32768.0
    peak = float(np.abs(x).max()) if len(x) else 0.0
    if peak > 3e-4:
        x = x * (0.9 / peak)  # quiet calls (low app volume) would otherwise fall under the floor below
    n = len(x) // frame
    if n == 0:
        return x
    frames = x[: n * frame].reshape(n, frame)
    rms = np.sqrt((frames ** 2).mean(axis=1))
    keep = rms > max(0.005, 0.1 * np.percentile(rms, 95))
    return frames[keep].reshape(-1)


@dataclass
class _Speaker:
    name: str
    centroid: np.ndarray
    count: int = 1


@dataclass
class SpeakerTracker:
    model: Path | None = None
    threshold: float = DEFAULT_THRESHOLD
    max_speakers: int = 8
    min_seconds: float = 1.0  # less voiced audio than this gives no reliable embedding
    prefix: str = "Speaker"
    num_threads: int = 2
    speakers: list[_Speaker] = field(default_factory=list)

    def __post_init__(self) -> None:
        import sherpa_onnx

        path = self.model or ensure_model()
        config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=self.num_threads,
                                                             provider="cpu")
        if not config.validate():
            raise RuntimeError(f"Bad speaker model config: {path}")
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
        self._lock = threading.Lock()

    def embed(self, samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> np.ndarray | None:
        """Unit-length voice embedding of int16 (or float -1..1) mono audio, or None if too little speech."""
        if samples.dtype != np.int16:
            samples = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
        voiced = _voiced(samples)
        if len(voiced) < self.min_seconds * sample_rate:
            return None
        with self._lock:
            stream = self._extractor.create_stream()
            stream.accept_waveform(sample_rate=sample_rate, waveform=voiced)
            stream.input_finished()
            vec = np.asarray(self._extractor.compute(stream), dtype=np.float32)
        return vec / (np.linalg.norm(vec) + 1e-9)

    def label(self, samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> str | None:
        """Name the voice in this chunk, adding a new speaker when it matches none heard so far."""
        vec = self.embed(samples, sample_rate)
        if vec is None:
            return None
        with self._lock:
            best, score = None, -1.0
            for spk in self.speakers:
                sim = float(np.dot(vec, spk.centroid / np.linalg.norm(spk.centroid)))
                if sim > score:
                    best, score = spk, sim
            if best is None or (score < self.threshold and len(self.speakers) < self.max_speakers):
                best = _Speaker(f"{self.prefix} {len(self.speakers) + 1}", vec.copy())
                self.speakers.append(best)
            else:
                best.centroid = best.centroid + vec  # running sum; normalised when compared
                best.count += 1
            return best.name

    def merge_similar(self, threshold: float | None = None) -> dict[str, str]:
        """Merge speakers whose voices turned out to match once more audio was heard.

        Early chunks can split one voice into two speakers. Call this when the meeting ends and
        rewrite earlier transcript lines with the returned {old name: kept name} mapping.
        Averaged voices are more alike than single chunks, so the bar is higher than for
        `label` (at the same 0.5, three different female TTS voices were merged into one).
        """
        threshold = self.threshold + 0.1 if threshold is None else threshold
        renames: dict[str, str] = {}
        with self._lock:
            merged = True
            while merged:
                merged = False
                for i, a in enumerate(self.speakers):
                    for b in self.speakers[i + 1:]:
                        sim = float(np.dot(a.centroid, b.centroid) /
                                    (np.linalg.norm(a.centroid) * np.linalg.norm(b.centroid)))
                        if sim >= threshold:
                            a.centroid, a.count = a.centroid + b.centroid, a.count + b.count
                            self.speakers.remove(b)
                            renames[b.name] = a.name
                            for old, new in renames.items():
                                if new == b.name:
                                    renames[old] = a.name
                            merged = True
                            break
                    if merged:
                        break
        return renames

    def rename(self, old: str, new: str) -> None:
        """Let the user give a speaker a real name ("Speaker 2" -> "Dana")."""
        for spk in self.speakers:
            if spk.name == old:
                spk.name = new
