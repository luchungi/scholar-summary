"""
External LLM server/model detection and exit-time model unloading for the TUI.

The TUI does not start, stop, or load models itself — the user manages oMLX or
LM Studio externally. On startup (and before starting any review), this module
probes which server currently has a model resident, wires it into `config` in
memory (without mutating `.env`), and resolves effective report settings via
`model_settings.resolve_report_settings`. On TUI exit, it unloads the resident
model so RAM is freed before opening the web app to read reports.
"""
from dataclasses import dataclass
from typing import List, Optional, Tuple

import config
import model_settings
from backend.framework_manager import FrameworkManager

SUPPORTED_FRAMEWORKS: Tuple[str, str] = ("omlx", "lmstudio")

FRAMEWORK_LABELS = {
    "omlx": "oMLX",
    "lmstudio": "LM Studio",
}


@dataclass(frozen=True)
class DetectedLLM:
    """Snapshot of the externally loaded LLM and its resolved report settings."""

    framework: Optional[str] = None
    model_key: Optional[str] = None
    thinking: Optional[bool] = None
    thinking_source: Optional[str] = None
    temperature: Optional[float] = None
    temperature_source: Optional[str] = None

    @property
    def online(self) -> bool:
        """True when a running server has a model loaded and ready."""
        return bool(self.framework and self.model_key)

    def status_text(self) -> str:
        """Compact single-line status summary for the TUI header bar."""
        if not self.online:
            return "LLM: Offline (load a model in oMLX or LM Studio, then press Ctrl+R)"
        fw_label = FRAMEWORK_LABELS.get(self.framework or "", (self.framework or "").upper())
        thinking_str = "on" if self.thinking else "off"
        t_src = f" ({self.thinking_source})" if self.thinking_source else ""
        temp_str = f"{self.temperature:g}" if self.temperature is not None else "?"
        temp_src = f" ({self.temperature_source})" if self.temperature_source else ""
        return (
            f"LLM: {fw_label} · {self.model_key} · "
            f"thinking={thinking_str}{t_src} · temp={temp_str}{temp_src}"
        )


def probe_order(preferred_framework: Optional[str] = None) -> List[str]:
    """
    Returns frameworks in probe order: preferred framework first, then the
    other supported framework as fallback.
    """
    pref = (preferred_framework or config.get_active_framework() or "omlx").lower()
    if pref not in SUPPORTED_FRAMEWORKS:
        pref = "omlx"
    other = "lmstudio" if pref == "omlx" else "omlx"
    return [pref, other]


def _probe_single_framework(framework: str) -> Optional[str]:
    """
    Returns the loaded model key for a framework if its server is ON and has a
    resident model, else None.
    """
    try:
        status = FrameworkManager.get_server_status(framework)
        if status.get("status") != "ON":
            return None
        loaded = FrameworkManager.get_loaded_model(framework)
        return loaded.strip() if isinstance(loaded, str) and loaded.strip() else None
    except Exception:
        return None


def detect_loaded_llm(preferred_framework: Optional[str] = None) -> DetectedLLM:
    """
    Probes the externally running LLM servers (preferred framework first, then
    fallback). When a loaded model is found, activates it in `config` in memory
    (leaving `.env` untouched) and returns its resolved report settings.
    """
    for fw in probe_order(preferred_framework):
        loaded_model = _probe_single_framework(fw)
        if loaded_model:
            config.set_active_framework(fw)
            config.set_active_model(loaded_model)
            settings = model_settings.resolve_report_settings(loaded_model)
            return DetectedLLM(
                framework=fw,
                model_key=loaded_model,
                thinking=settings.get("thinking"),
                thinking_source=settings.get("thinking_source"),
                temperature=settings.get("temperature"),
                temperature_source=settings.get("temperature_source"),
            )
    return DetectedLLM()


def unload_detected_model(detected: Optional[DetectedLLM] = None) -> Tuple[bool, str]:
    """
    Unloads whichever model is currently loaded on the active LLM server without
    stopping the server itself. Performs a live probe so models loaded after TUI
    startup are still caught and unloaded cleanly.

    Returns (ok, human_readable_message). Never raises.
    """
    preferred = detected.framework if (detected and detected.framework) else None
    live = detect_loaded_llm(preferred_framework=preferred)
    if not live.online or not live.framework:
        return True, "No model loaded; skipped unload."

    fw_label = FRAMEWORK_LABELS.get(live.framework, live.framework.upper())
    try:
        res = FrameworkManager.unload_models(live.framework)
        if res.get("status") == "success":
            return True, f"Unloaded {live.model_key} from {fw_label}."
        detail = res.get("detail") or res.get("error") or "Unknown error"
        return False, f"Failed to unload {live.model_key} from {fw_label}: {detail}"
    except Exception as exc:
        return False, f"Error unloading {live.model_key} from {fw_label}: {exc}"
