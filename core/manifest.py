"""
core/manifest.py — environment manifest for every experiment (§4.5 step 1)
==========================================================================
Records everything that affects latency, memory and energy results:
git commit, OS, kernel, Python, Pi model, RAM, CPU governor, throttling
state, Ollama version and the model digest, plus the AgentEdge settings
that define the experimental condition.
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import psutil

from config import settings as cfg


def _run(cmd) -> Optional[str]:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().replace("\x00", "").strip() or None
    except OSError:
        return None


def _git_info(root: str) -> Dict[str, Any]:
    commit = _run(["git", "-C", root, "rev-parse", "HEAD"])
    dirty = _run(["git", "-C", root, "status", "--porcelain"])
    return {
        "commit": commit,
        "dirty": bool(dirty) if commit else None,
        "note": None if commit else "not a git repository — freeze the code (git init/commit) before Phase II runs",
    }


def _ollama_info() -> Dict[str, Any]:
    info: Dict[str, Any] = {"base_url": cfg.OLLAMA_BASE_URL, "model": cfg.OLLAMA_MODEL}
    try:
        import httpx
        with httpx.Client(timeout=5.0) as client:
            ver = client.get(f"{cfg.OLLAMA_BASE_URL}/api/version")
            if ver.status_code == 200:
                info["version"] = ver.json().get("version")
            tags = client.get(f"{cfg.OLLAMA_BASE_URL}/api/tags")
            if tags.status_code == 200:
                for m in tags.json().get("models", []):
                    if m.get("name", "").split(":")[0] == cfg.OLLAMA_MODEL.split(":")[0]:
                        info.update({
                            "model_tag": m.get("name"),
                            "digest": m.get("digest"),
                            "size_bytes": m.get("size"),
                            "quantization": (m.get("details") or {}).get("quantization_level"),
                            "parameter_size": (m.get("details") or {}).get("parameter_size"),
                        })
                        break
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"Ollama not reachable: {exc}"
    return info


def collect_manifest(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    vm = psutil.virtual_memory()
    manifest: Dict[str, Any] = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "project_version": cfg.PROJECT_VERSION,
        "git": _git_info(root),
        "platform": {
            "os": platform.platform(),
            "kernel": platform.release(),
            "machine": platform.machine(),
            "python": sys.version.split()[0],
            "os_release": _read("/etc/os-release"),
            "pi_model": _read("/proc/device-tree/model"),
            "cpu_count": psutil.cpu_count(),
            "ram_total_mb": round(vm.total / 1024 ** 2, 1),
            "cpu_governor": _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"),
            "throttled": _run(["vcgencmd", "get_throttled"]),
            "soc_temp": _run(["vcgencmd", "measure_temp"]),
        },
        "settings": {
            "agent_mode": cfg.AGENT_MODE,
            "hw_sensors": sorted(cfg.HW_SENSORS),
            "llm_provider": cfg.LLM_PROVIDER,
            "llm_model": cfg.OLLAMA_MODEL if cfg.LLM_PROVIDER == "ollama" else cfg.LLM_MODEL,
            "planner_fallback": cfg.PLANNER_FALLBACK,
            "safety_supervisor": cfg.SAFETY_SUPERVISOR,
            "execution_policy": cfg.EXECUTION_POLICY,
            "resource_source": cfg.RESOURCE_SOURCE,
            "resource_profile": cfg.RESOURCE_PROFILE,
            "ram_warn": cfg.RAM_WARN_THRESHOLD_PERCENT,
            "ram_critical": cfg.RAM_CRITICAL_THRESHOLD_PERCENT,
            "cpu_critical": cfg.CPU_CRITICAL_THRESHOLD_PERCENT,
            "ema_lambda": cfg.RESOURCE_EMA_LAMBDA,
            "hysteresis": cfg.RESOURCE_HYSTERESIS_PERCENT,
            "vibration_metric": cfg.VIBRATION_METRIC,
            "relay_gpio": cfg.RELAY_GPIO_PIN,
            "power_meter": cfg.POWER_METER_INA219_ADDR,
        },
        "user_notes": {
            "cooling": os.environ.get("AGENTEDGE_COOLING"),
            "power_supply": os.environ.get("AGENTEDGE_PSU"),
        },
    }
    if cfg.LLM_PROVIDER == "ollama":
        manifest["ollama"] = _ollama_info()
    if extra:
        manifest.update(extra)
    return manifest


def write_manifest(path: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    m = collect_manifest(extra)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(m, f, indent=2, default=str)
    return m
