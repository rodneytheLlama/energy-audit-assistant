"""The fixed summary fields.  ``SUMMARY_SCHEMA`` is sent to the model as the tool's input schema;
``check_shape`` enforces the same rules locally so a non-conforming reply never reaches the verifier."""
# WHERE THIS FITS: step 2.  This is "the form with labelled boxes": the writer must fill in exactly these
# boxes (headline, status, overview ...) and nothing else, so the reply is predictable and checkable.
# WHAT GOES IN, WHAT COMES OUT: SUMMARY_SCHEMA is data (sent to the AI); check_shape(reply) returns a
# list of problems, empty when the reply fits the form.
# Two copies of the rules exist on purpose: the schema tells the AI what to do, and check_shape()
# enforces it locally in case the reply ignored the request.
from __future__ import annotations

from .facts import FIGURES

# The only three allowed values for the status box, and the cap on how many suggested actions are shown.
STATUSES = ("normal", "attention", "alert")
MAX_ACTIONS = 4

# The form itself, in JSON Schema format.  Handy things to notice: "additionalProperties": False means
# no extra boxes may be invented; "enum" means the answer must be picked from a fixed list (so key_figures
# can only name keys from FIGURES); "maxLength" keeps the text short; "description" is a hint for the AI.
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


# Job: a strict, dependency-free (no extra libraries) check of the reply's structure only: right boxes,
# right types, sensible lengths.  It does not look at whether numbers are TRUE; that is verify.py's job.
# It returns messages written so they can be fed back to the writer when it retries.
def check_shape(obj) -> list[str]:
    """Return a list of structural problems (empty list = conforms)."""
    errs: list[str] = []
    if not isinstance(obj, dict):
        return ["The reply is not a JSON object."]
    # ---- Step 1: are all the boxes present, and no unknown extras? (stop early if not) ----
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

    # Small helper: a text box must be a non-blank string no longer than its limit.
    def s(name, v, mx):
        if not isinstance(v, str) or not v.strip():
            errs.append(f"'{name}' must be a non-empty string.")
        elif len(v) > mx:
            errs.append(f"'{name}' is longer than {mx} characters.")

    # ---- Step 2: check each box in turn ----
    s("headline", obj["headline"], 160)
    s("overview", obj["overview"], 700)
    s("data_quality", obj["data_quality"], 400)
    if obj["status"] not in STATUSES:
        errs.append(f"'status' must be one of {', '.join(STATUSES)}.")
    kf = obj["key_figures"]
    # Note: True/False count as numbers in Python, so booleans are rejected explicitly below.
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
