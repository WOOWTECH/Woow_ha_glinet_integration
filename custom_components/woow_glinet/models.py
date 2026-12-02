"""The router models this integration was tested on, and what the setup flow tells people about the one they add.

The integration works the same way for every GL.iNet router on firmware 4.x (one /rpc API; features the firmware lacks are
switched off on their own), so the model is never needed to make it work: it is detected after login, and the list below
only says how sure we are. A model picked by hand in the setup form is checked against the detected one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .sanitize import as_dict

MODEL_AUTO = "auto"
MODEL_OTHER = "other"


@dataclass(frozen=True)
class TestedModel:
    key: str  # what system.get_info "model" says
    name: str  # how people know it
    firmware: str  # the firmware it was tested on
    secure_firmware: str  # GL.iNet's minimum security firmware for this model (security notice of 2026-11-20)
    notes: dict[str, str]  # "zh" / "en": what differs on it


TESTED_MODELS: dict[str, TestedModel] = {
    model.key: model
    for model in (
        TestedModel(
            "be6500", "GL-BE6500 (Flint 3e)", "4.9.2", "4.9.2",
            {"zh": "大陸版韌體也可以。移除固定 IP、改裝置名稱、風扇、網孔速度、Tailscale 狀態都有。",
             "en": "The China edition firmware works too. Removing fixed IPs, renaming devices, fan, port speeds and Tailscale status "
                   "are all there."},
        ),
        TestedModel(
            "sft1200", "GL-SFT1200 (Opal)", "4.8.3", "4.8.5",
            {"zh": "這個韌體不能透過 API 移除固定 IP、也不能改裝置名稱（面板會改顯示說明）；沒有風扇、網孔速度這類資料。",
             "en": "This firmware cannot remove a fixed IP or rename a device through its API (the panel explains instead), and "
                   "reports no fan or port speeds."},
        ),
    )
}
MODEL_CHOICES = [MODEL_AUTO, *TESTED_MODELS, MODEL_OTHER]

_TEXT = {
    "zh": {
        "tested": "已實測：這個機型和這個韌體版本都測過。",
        "tested_other_firmware": "這個機型已實測（韌體 {tested}），這台是 {firmware}：應該都能用，少數功能可能不同。",
        "untested": "這個機型還沒實測。GL.iNet 韌體 4.x 共通的功能應該都能用，韌體沒有的功能會自動停用。",
        "mismatch": "注意：你選的是 {selected}，但這台路由器回報的是 {detected}，以實際偵測到的為準。",
        "insecure": "注意：韌體 {firmware} 低於 GL.iNet 公告的這個機型最低安全版本 {secure}，建議先到路由器的「系統 → 升級」升級。",
        "unknown_firmware": "（未知）",
    },
    "en": {
        "tested": "Tested: this model and this firmware version.",
        "tested_other_firmware": "This model was tested on firmware {tested}; this one runs {firmware}: it should all work, a few "
                                 "features may differ.",
        "untested": "This model has not been tested yet. What GL.iNet firmware 4.x has in common should work; features the firmware "
                    "lacks are switched off on their own.",
        "mismatch": "Note: you picked {selected}, but this router says it is {detected}. What it says is what counts.",
        "insecure": "Note: firmware {firmware} is older than the minimum security version GL.iNet published for this model ({secure}). "
                    "Upgrade it first under System > Upgrade on the router.",
        "unknown_firmware": "(unknown)",
    },
}


def _version(value: str) -> tuple[int, ...] | None:
    """'4.9.2' -> (4, 9, 2); None when it does not start like a version."""
    numbers = re.match(r"^\s*(\d+(?:\.\d+)*)", str(value or ""))
    return tuple(int(n) for n in numbers.group(1).split(".")) if numbers else None


def detect_model(info: Any) -> tuple[str, str, str]:
    """(key, name, firmware) from system.get_info: key is the tested model's, or '' for any other router."""
    info = as_dict(info)
    board = as_dict(info.get("board_info"))
    key = str(info.get("model") or "").strip().lower()
    if key not in TESTED_MODELS:  # older or odd firmware: "GL.iNet GL-BE6500" in board_info.model
        from_board = re.sub(r"^(gl\.inet\s+)?gl-", "", str(board.get("model") or "").strip().lower())
        key = from_board if from_board in TESTED_MODELS else key
    tested = TESTED_MODELS.get(key)
    name = tested.name if tested else (str(board.get("model") or "").strip() or str(info.get("model") or "").strip() or "GL.iNet")
    return (key if tested else ""), name, str(info.get("firmware_version") or "").strip()


def describe(info: Any, selected: str, language: str) -> dict[str, str]:
    """The setup flow's confirm step: {model, firmware, status, notes}, in Chinese for a zh* language and English otherwise."""
    text = _TEXT["zh" if str(language or "").lower().startswith("zh") else "en"]
    lang = "zh" if text is _TEXT["zh"] else "en"
    key, name, firmware = detect_model(info)
    tested = TESTED_MODELS.get(key)
    if tested is None:
        status = text["untested"]
    elif _version(firmware) == _version(tested.firmware):
        status = text["tested"]
    else:
        status = text["tested_other_firmware"].format(tested=tested.firmware, firmware=firmware or text["unknown_firmware"])
    notes = [tested.notes[lang]] if tested else []
    if selected in TESTED_MODELS and selected != key:
        notes.append(text["mismatch"].format(selected=TESTED_MODELS[selected].name, detected=name))
    current, secure = _version(firmware), _version(tested.secure_firmware) if tested else None
    if current and secure and current < secure:
        notes.append(text["insecure"].format(firmware=firmware, secure=tested.secure_firmware))
    return {"model": name, "firmware": firmware or text["unknown_firmware"], "status": status, "notes": "\n\n".join(notes)}
