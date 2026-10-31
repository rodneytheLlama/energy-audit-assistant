"""The fixed summary fields.  ``SUMMARY_SCHEMA`` is sent to the model as the tool's input schema;
``check_shape`` enforces the same rules locally so a non-conforming reply never reaches the verifier."""
from __future__ import annotations

from .facts import FIGURES

STATUSES = ("normal", "attention", "alert")
MAX_ACTIONS = 4

SUMMARY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "status", "overview", "key_figures", "anomaly_notes", "data_quality", "actions"],
    "properties": {
        "headline": {"type": "string", "maxLength": 160, "description": "One sentence, the single most important thing about the day."},
        "status": {"type": "string", "enum": list(STATUSES), "description": "Copy the status from the fact sheet."},
        "overview": {"type": "string", "maxLength": 700, "description": "Two to four sentences on energy, peak demand and how the day compares with typical."},
        "key_figures": {"type": "array", "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False, "required": ["key", "value"],
            "properties": {"key": {"type": "string", "enum": list(FIGURES)}, "value": {"type": "number", "description": "Copy the value from the fact sheet."}}}},
        "anomaly_notes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["anomaly_id", "note"],
            "properties": {"anomaly_id": {"type": "integer", "description": "The id from the fact sheet."},
                           "note": {"type": "string", "maxLength": 300, "description": "One or two plain sentences about this flag."}}}},
        "data_quality": {"type": "string", "maxLength": 400, "description": "State data gaps or low coverage, or say the data was complete."},
        "actions": {"type": "array", "maxItems": MAX_ACTIONS, "items": {"type": "string", "maxLength": 200}},
    },
}


def check_shape(obj) -> list[str]:
    """Return a list of structural problems (empty list = conforms)."""
    errs: list[str] = []
    if not isinstance(obj, dict):
        return ["The reply is not a JSON object."]
    req = SUMMARY_SCHEMA["required"]
    props = SUMMARY_SCHEMA["properties"]
    for k in req:
        if k not in obj:
            errs.append(f"Missing field '{k}'.")
    for k in obj:
        if k not in props:
            errs.append(f"Unexpected field '{k}'.")
    if errs:
        return errs

    def s(name, v, mx):
        if not isinstance(v, str) or not v.strip():
            errs.append(f"'{name}' must be a non-empty string.")
        elif len(v) > mx:
            errs.append(f"'{name}' is longer than {mx} characters.")

    s("headline", obj["headline"], 160)
    s("overview", obj["overview"], 700)
    s("data_quality", obj["data_quality"], 400)
    if obj["status"] not in STATUSES:
        errs.append(f"'status' must be one of {', '.join(STATUSES)}.")
    kf = obj["key_figures"]
    if not isinstance(kf, list) or len(kf) > 8:
        errs.append("'key_figures' must be a list of at most 8 items.")
    else:
        for i, it in enumerate(kf):
            if not isinstance(it, dict) or set(it) != {"key", "value"} or it.get("key") not in FIGURES \
                    or isinstance(it.get("value"), bool) or not isinstance(it.get("value"), (int, float)):
                errs.append(f"key_figures[{i}] must be {{key (one of the listed keys), value (number)}}.")
    an = obj["anomaly_notes"]
    if not isinstance(an, list):
        errs.append("'anomaly_notes' must be a list.")
    else:
        for i, it in enumerate(an):
            if not isinstance(it, dict) or set(it) != {"anomaly_id", "note"} or isinstance(it.get("anomaly_id"), bool) \
                    or not isinstance(it.get("anomaly_id"), int) or not isinstance(it.get("note"), str) or not it["note"].strip() \
                    or len(it["note"]) > 300:
                errs.append(f"anomaly_notes[{i}] must be {{anomaly_id (integer), note (string up to 300 characters)}}.")
    ac = obj["actions"]
    if not isinstance(ac, list) or len(ac) > MAX_ACTIONS or any(not isinstance(x, str) or not x.strip() or len(x) > 200 for x in ac):
        errs.append(f"'actions' must be a list of at most {MAX_ACTIONS} short strings.")
    return errs
