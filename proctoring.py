"""SRT's side of the proctoring service (rdc-proctor, hr.rdcc.ai/proctor).

The service keeps the photos, who consented and each person's timeline, and it
alone decides when somebody is stopped: the rules are its own, the same for
every test RDC proctors (LMS, Campus Recruitment, SRT). Nothing about faces is
stored here.

SRT talks to it over the private Docker network with its own key. The
candidate's page talks to it directly, with a token good for that one test.

  - An access code is camera-checked when HR ticks it. The service remembers
    the tick under the code itself (its "test_ref"), so SRT needs no column.
  - An attempt is known there by SRT's session_id (its "test_id").
  - An employee is known by employee code, exactly as in LMS, so the photo LMS
    already holds is the one the person is compared with. Anybody without a
    photo is compared with the selfie taken when they start.

A service that does not answer never keeps anybody from their test. They show
to HR as "not watched".

urllib only, like identity.py: no new dependency.
"""
import hashlib
import json
import logging
import os
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

logger = logging.getLogger(__name__)

# What the person is told. The service says the same on their screen.
STOPPED_MESSAGE = "You are violating Rules. Please contact HR to retake."

_ID = re.compile(r"^[0-9a-fA-F-]{36}$")


class ProctorError(Exception):
    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


def _url() -> str:
    return os.environ.get("PROCTOR_URL", "").strip().rstrip("/")


def _key() -> str:
    return os.environ.get("PROCTOR_API_KEY", "").strip()


def public_base() -> str:
    """Where the candidate's browser finds the service."""
    return os.environ.get("PROCTOR_PUBLIC_PATH", "/proctor").strip().rstrip("/")


def configured() -> bool:
    """Both set, and the key long enough to be a real one (the service ignores keys under 24 characters)."""
    return bool(_url()) and len(_key()) >= 24


def _request(path: str, payload=None, method: str | None = None, timeout: float = 5) -> bytes:
    if not configured():
        raise ProctorError("Camera checks are not set up on this server.")
    req = urllib.request.Request(
        _url() + path,
        data=None if payload is None else json.dumps(payload).encode("utf-8"),
        headers={"X-Proctor-Key": _key(), "Content-Type": "application/json"},
        method=method or ("GET" if payload is None else "POST"),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise ProctorError(f"The proctoring service answered {exc.code}", exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProctorError("The proctoring service did not answer.") from exc


def _call(path: str, payload=None, method: str | None = None, timeout: float = 5) -> dict:
    return json.loads(_request(path, payload, method, timeout))


# ── Which access codes are camera-checked ────────────────────────────────────
def mark_code(code: str, by: str) -> None:
    _call(f"/api/app/tests/{quote(code, safe='')}", {"proctored": True, "by": by}, method="PUT")


def checked_codes(timeout: float = 4) -> set:
    return set(_call("/api/app/tests", timeout=timeout)["proctored"])


# ── One attempt ──────────────────────────────────────────────────────────────
def person_of(details: dict) -> str:
    """The employee code, as LMS sends it; for an outside candidate, a name made from the e-mail address."""
    code = (details.get("employee_code") or "").strip()
    if code:
        return code
    email = (details.get("captured_email") or "").strip().lower()
    return "srt-ext-" + hashlib.sha256(email.encode("utf-8")).hexdigest()[:32]


def _who(session_id: str, details: dict, test_name: str) -> dict:
    return {"test_id": session_id, "test_name": test_name, "person_id": person_of(details), "kind": "employee",
            "name": details.get("candidate_name"), "email": details.get("captured_email")}


def open_sitting(session_id: str, details: dict, test_name: str) -> dict:
    """Open the sitting, or reopen it (a page reload), and get what the page needs to start its camera."""
    given = _call("/api/app/sessions", _who(session_id, details, test_name))
    return {"base": public_base(), "session_id": given["session_id"], "token": given["token"]}


def find_sitting(session_id: str, timeout: float = 5) -> dict | None:
    rows = _call(f"/api/app/sessions?{urlencode({'test_id': session_id, 'limit': 1})}", timeout=timeout)["sessions"]
    return rows[0] if rows else None


def stopped(session_ids, timeout: float = 4) -> dict:
    """Which of these attempts the service has stopped: {session_id: reason}.

    Never raises: a service that cannot be reached must not hold anybody's
    answers back, so its silence means "none".
    """
    ids = [s for s in session_ids if s]
    if not ids or not configured():
        return {}
    found: dict = {}
    try:
        for i in range(0, len(ids), 200):                 # the service takes 200 at a time
            found.update(_call("/api/app/sessions/stopped", {"test_ids": ids[i:i + 200]}, timeout=timeout)["stopped"])
    except ProctorError as exc:
        logger.warning("Could not ask which attempts were stopped: %s", exc)
    return found


def finish(session_id: str, details: dict, test_name: str, code: str | None, started_at: str | None) -> None:
    """The answers are in. With `code`, an attempt the service never heard of is listed as not watched."""
    body = _who(session_id, details, test_name)
    if code and started_at:
        body.update(test_ref=code, started_at=started_at)
    try:
        _call("/api/app/sessions/finish", body, timeout=10)
    except ProctorError as exc:
        logger.warning("Could not close the camera checks of %s (the service closes them itself later): %s",
                       session_id, exc)


# ── For HR ───────────────────────────────────────────────────────────────────
def sittings(timeout: float = 5) -> list:
    return _call("/api/app/sessions?limit=1000", timeout=timeout)["sessions"]


def sitting(sitting_id: str) -> dict:
    if not _ID.match(sitting_id):
        raise ProctorError("No such sitting", 404)
    return _call(f"/api/app/sessions/{sitting_id}")


def release(sitting_id: str, by: str) -> None:
    _call(f"/api/app/sessions/{quote(str(sitting_id), safe='')}/release", {"by": by})


def photo(frame_id: int, viewer: str) -> bytes:
    """One photo. The service notes who looked at it."""
    return _request(f"/api/app/frames/{int(frame_id)}/image?{urlencode({'viewer': viewer})}")


# ── Words ────────────────────────────────────────────────────────────────────
# The most serious first; HR's list shows the first one.
REASONS = {
    "moved_away":         "Moved away from the test for over 10 seconds, or a third time",
    "phone_seen":         "A mobile phone was seen: look at the photo",
    "second_person":      "Another person at the screen: look at the photo",
    "identity_mismatch":  "Face did not match, twice",
    "start_mismatch":     "Start selfie did not match the photo on record",
    "camera_off":         "Camera off for over 30 seconds",
    "released":           "Suspended, then let go on by HR",
    "two_people":         "Another person was in one photo: look at it",
    "not_watched":        "Not watched: the camera check never started",
    "camera_unavailable": "Took the test without a camera",
    "check_failed":       "Start photos could not be sent; took the test without the camera",
    "start_face_unclear": "No single clear face in the start photos, 3 times",
    "app_switch":         "Left the page twice or more, over 5 seconds each",
    "left_test":          "Left the page once, over 5 seconds",
    "moved":              "Moved away from the test, up to 10 seconds, not more than twice",
    "reselfie_missed":    "Face did not match once, and no second photo came",
    "face_unclear":       "No clear face in the check photos for about 3 minutes",
    "focus_lost":         "Something else was opened over the test, over 5 seconds",
    "no_face_twice":      "Out of the camera for over 30 seconds, twice",
    "liveness_failed":    "The head turn at the start did not come through",
    "no_contact":         "Nothing heard from the device for over 3 minutes",
    "offline_too_long":   "Network lost for over 2 minutes",
    "no_photos":          "No check photo arrived for several minutes",
    "reselfie_not_sent":  "A second photo could not be sent",
    "face_unconfirmed":   "Finished while the face was still being checked again",
    "no_reference":       "No photo on record: compared with the selfie taken at the start",
}
_ORDER = list(REASONS)


def reason_words(reason: str | None) -> str:
    return REASONS.get(reason or "", str(reason or "stopped").replace("_", " "))


def reasons(row: dict) -> list:
    """What was noted about a sitting, in words, the most serious first."""
    flags = set(row.get("flags") or []) | {f for f in (row.get("end_reason"), row.get("would_end")) if f}
    for said, implied in (("moved_away", "moved"), ("second_person", "two_people"), ("app_switch", "left_test")):
        if said in flags:
            flags.discard(implied)
    return [reason_words(f) for f in sorted(flags, key=lambda f: (_ORDER.index(f) if f in REASONS else len(_ORDER), f))]


def _secs(ms) -> str:
    return f"{round((ms or 0) / 1000)} s"


def _look(d: dict) -> str:
    return f"one look takes {(d.get('ms') or 0) / 1000:.1f} s"


EVENTS = {
    "started":                   lambda d: "Test started, camera on" if not d.get("flagged") else
                                           f"Test started. Noted: {reason_words(d['flagged'])}",
    "start_face_unclear":        lambda d: "No single clear face in the start photos; asked to try again",
    "liveness_failed":           lambda d: "The head turn did not come through",
    "start_mismatch":            lambda d: f"Start selfie did not match the photo on record ({d.get('score')})",
    "blocked":                   lambda d: f"Not let in: {reason_words(d.get('reason'))}",
    "camera_unavailable":        lambda d: "No working camera at the start",
    "check_failed":              lambda d: "The start photos could not be sent",
    "match":                     lambda d: "Photo matched" + (f" ({d['score']})" if d.get("score") is not None else ""),
    "mismatch":                  lambda d: "No face in a check photo" if d.get("score") is None else
                                           f"Photo did not match ({d['score']})",
    "first_clear_face":          lambda d: "First clear face kept to compare with",
    "second_person":             lambda d: f"{d.get('faces') or 2} people at the screen",
    "second_person_unconfirmed": lambda d: "The device thought it saw two people; the photo shows one",
    "phone_seen":                lambda d: "A mobile phone was seen",
    "app_switch":                lambda d: f"Left the page for {_secs(d.get('ms'))}",
    "app_switch_short":          lambda d: f"Left the page for {_secs(d.get('ms'))} (short)",
    "out_of_view":               lambda d: "Out of the camera's view for over 10 s" if (d.get("ms") or 0) > 10000 else
                                           f"Out of the camera's view for {_secs(d.get('ms'))}",
    "out_of_view_short":         lambda d: f"Out of the camera's view for {_secs(d.get('ms'))} (short)",
    "away_unconfirmed":          lambda d: "The device saw nobody; the photo shows a face",
    "face_unclear":              lambda d: "No clear face in the check photos for about 3 minutes",
    "ended":                     lambda d: f"Suspended: {reason_words(d.get('reason'))}",
    "released":                  lambda d: f"Let go on by {d.get('by')}",
    "focus_lost":                lambda d: f"Something else open over the test for {_secs(d.get('ms'))}",
    "camera_off":                lambda d: f"Camera off for {_secs(d.get('ms'))}",
    "camera_off_short":          lambda d: f"Camera off for {_secs(d.get('ms'))}",
    "offline":                   lambda d: f"Network lost for {_secs(d.get('ms'))}",
    "offline_short":             lambda d: f"Network lost for {_secs(d.get('ms'))}",
    "no_contact":                lambda d: f"Nothing heard from the device for {d.get('seconds')} s",
    "no_face":                   lambda d: f"Out of the camera for {d.get('seconds')} s",
    "no_face_long":              lambda d: f"Out of the camera for over {d.get('seconds')} s",
    "face_back":                 lambda d: "Back in front of the camera",
    "no_photos":                 lambda d: "No check photo for several minutes",
    "phone_check_on":            lambda d: f"Looking for mobile phones ({_look(d)})",
    "phone_check_light":         lambda d: f"Looking for mobile phones with the lighter detector: slow device ({_look(d)})",
    "phone_check_unavailable":   lambda d: "This device cannot look for mobile phones",
    "detector_unavailable":      lambda d: "This device cannot count faces itself; the server did it from small photos",
    "reselfie_missed":           lambda d: "No second photo came after one that did not match",
    "reselfie_not_sent":         lambda d: "A second photo could not be sent",
    "reopened":                  lambda d: "The page was opened again",
    "not_watched":               lambda d: "The camera check never started",
    "finished":                  lambda d: "Finished" + (f". {d['matched']} check photo{'' if d['matched'] == 1 else 's'} matched"
                                                         if d.get("matched") else ""),
}
_ALERTS = {"ended", "blocked", "out_of_view", "phone_seen", "second_person", "mismatch", "start_mismatch",
           "camera_unavailable", "check_failed", "not_watched", "app_switch", "focus_lost", "camera_off",
           "reselfie_missed", "no_contact"}
_QUIET = {"would_end", "would_block"}          # said by the reasons at the top

FRAMES = {"start": "Start selfie", "turn_a": "Head turn 1", "turn_b": "Head turn 2", "random": "Check photo",
          "reselfie": "Second photo", "second_person": "Two people?", "away": "Nobody in view?",
          "phone_seen": "Mobile phone seen"}


def _timeline(events: list) -> list:
    return [{"at": e["at"], "alert": e["type"] in _ALERTS,
             "text": EVENTS[e["type"]](e.get("detail") or {}) if e["type"] in EVENTS else e["type"].replace("_", " ")}
            for e in events if e["type"] not in _QUIET]


def _frame(f: dict, threshold: float) -> dict:
    label, score = FRAMES.get(f["trigger"], f["trigger"]), f.get("score")
    other_face = False
    if f.get("decision") == "unclear":
        label += " · face not clear"
    elif score is not None:
        label += f" · match {float(score):.2f}"
        other_face = float(score) < threshold
    return {"id": f["id"], "at": f["at"], "label": label,
            "alert": other_face or f.get("decision") in ("reselfie", "warn", "end")
                     or f["trigger"] in ("phone_seen", "second_person")}


def _photo_note(d: dict) -> str:
    """The service deletes the pictures after some hours; what each one showed stays in the timeline."""
    hours, kept = d.get("photo_hours"), [f.get("has_image") for f in d["frames"]]
    if not kept or all(kept):
        return f"Photos are deleted {hours} hours after they are taken." if hours and kept else ""
    return ("Some photos have" if any(kept) else "The photos have") + " been deleted" + \
        (f", {hours} hours after they were taken" if hours else "") + ". What they showed is listed below."


def detail(d: dict) -> dict:
    """One sitting for HR's page: what was noted, the photos and what happened when."""
    s, consent = d["session"], d.get("consent")
    source = (d.get("reference") or {}).get("source")
    return {
        "id": s["id"],
        "session_id": s["test_id"],
        "reasons": reasons(s),
        "compared_with": "the photo on record in LMS" if source else "the selfie taken at the start",
        "consent": {"at": consent["accepted_at"], "notice": consent["notice_version"]} if consent else None,
        "photos": [_frame(f, s.get("threshold") or 0.363) for f in d["frames"] if f.get("has_image")],
        "photo_note": _photo_note(d),
        "events": _timeline(d["events"]),
    }


def state_words(row: dict) -> str:
    status = row.get("status")
    if status == "ended":
        return "Suspended"
    if not row.get("started_at"):
        return "Not watched" if status == "finished" else "Camera check not started"
    if status == "running":
        return "Nothing heard for a while" if row.get("silent") else "Being watched"
    return "Finished"


def colour(row: dict) -> str:
    """An attempt whose camera check never started is one to look at, whatever the service noted."""
    if row.get("status") == "ended" or not row.get("started_at"):
        return "red"
    return row["colour"] if row.get("colour") in ("red", "amber", "green") else "green"
