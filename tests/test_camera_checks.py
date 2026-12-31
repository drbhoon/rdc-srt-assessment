"""Camera checks: SRT's side of the proctoring service, with the service itself replaced by a small stand-in.

Covers what SRT decides: which codes are watched, that a stopped attempt keeps
its answers and is not scored until HR decides, that nobody starts again by
themselves after a stop, that a silent service never keeps anybody from their
test, and that an SRT without the service behaves exactly as before.
"""
import time
from datetime import datetime, timedelta, timezone

import pytest

import database
import main
import proctoring
from test_pm_api import ADMIN, EMPLOYEE, EXTERNAL, PERSON, api  # noqa: F401  (api is a fixture)
from test_pqi_flow import pqi  # noqa: F401

KEY = "k" * 32


class Service:
    """Just enough of rdc-proctor's /api/app."""

    def __init__(self):
        self.down, self.codes, self.rows, self.finished, self.calls = False, set(), {}, [], []

    def request(self, path, payload=None, method=None, timeout=5):
        import json
        self.calls.append(path)
        if self.down:
            raise proctoring.ProctorError("The proctoring service did not answer.")
        return json.dumps(self.answer(path, payload, method)).encode()

    def answer(self, path, body, method):
        if path.startswith("/api/app/tests/"):
            assert method == "PUT" and body["proctored"] and body["by"]
            self.codes.add(path.rsplit("/", 1)[1])
            return {"ok": True}
        if path == "/api/app/tests":
            return {"proctored": sorted(self.codes)}
        if path == "/api/app/sessions/stopped":
            return {"stopped": {i: self.rows[i]["end_reason"] for i in body["test_ids"]
                                if i in self.rows and self.rows[i]["status"] == "ended"}}
        if path == "/api/app/sessions/finish":
            self.finished.append(body)
            return {"ok": True}
        if path.endswith("/release"):
            row = next(r for r in self.rows.values() if r["id"] == path.split("/")[-2])
            if row["status"] != "ended" or not row["started_at"]:
                raise proctoring.ProctorError("409", 409)
            row.update(status="running", end_reason=None, flags=["released"])
            return {"ok": True}
        if path == "/api/app/sessions":
            row = self.rows.setdefault(body["test_id"], {
                **body, "id": f"00000000-0000-0000-0000-{len(self.rows):012d}", "status": "created", "colour": "green",
                "flags": [], "end_reason": None, "would_end": None, "started_at": None, "silent": False,
                "created_at": datetime.now(timezone.utc).isoformat()})
            return {"session_id": row["id"], "token": "t", "status": row["status"]}
        if path.startswith("/api/app/sessions?"):
            rows = list(self.rows.values())
            if "test_id=" in path:
                rows = [r for r in rows if f"test_id={r['test_id']}&" in path]
            return {"sessions": rows}
        raise AssertionError(path)

    def begin(self, sid, minutes_ago=0):
        self.rows[sid].update(status="running",
                              started_at=(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat())

    def stop(self, sid, reason="moved_away"):
        self.rows[sid].update(status="ended", end_reason=reason, colour="red")


@pytest.fixture
def service(monkeypatch):
    s = Service()
    monkeypatch.setenv("PROCTOR_URL", "http://proctor:8000")
    monkeypatch.setenv("PROCTOR_API_KEY", KEY)
    monkeypatch.setattr(proctoring, "_request", s.request)
    for store in (main._checked_codes, main._watched, main._unopened, main._just_stopped):
        store.clear()
    yield s
    for store in (main._checked_codes, main._watched, main._unopened, main._just_stopped):
        store.clear()


def code_for(client, kind="plant_manager", camera=True):
    r = client.post("/api/admin/generate-code", headers=ADMIN,
                    json={"label": "x", "max_uses": 10, "assessment_type": kind, "camera_checks": camera})
    assert r.status_code == 200, r.text
    assert r.json().get("camera_checks", False) is camera
    return r.json()["code"]


def begin(client, code, body=EXTERNAL):
    return client.post("/api/start-session", json={**body, "access_code": code})


def started(client, service, kind="plant_manager", body=EXTERNAL):
    code = code_for(client, kind)
    data = begin(client, code, body).json()
    service.begin(data["session_id"])
    return code, data["session_id"], data["questions"]


def stored(sid):
    main._cache.clear()
    return database.get_session(sid)


def decide(client, sid, decision):
    return client.post(f"/api/admin/camera/{sid}/{decision}", headers=ADMIN)


def wait_for(condition):
    for _ in range(100):
        if condition():
            return True
        time.sleep(0.02)
    return False


# ── Without the service, and without the tick ────────────────────────────────
def test_not_connected_changes_nothing(api, monkeypatch):
    monkeypatch.delenv("PROCTOR_URL", raising=False)
    monkeypatch.setattr(proctoring.urllib.request, "urlopen", lambda *a, **k: pytest.fail("a call was made"))
    assert api.get("/api/admin/camera/available", headers=ADMIN).json() == {"available": False}
    assert api.post("/api/admin/generate-code", headers=ADMIN, json={"camera_checks": True}).status_code == 503
    code = api.post("/api/admin/generate-code", headers=ADMIN, json={}).json()["code"]
    assert "camera_checks" not in api.get("/api/admin/access-codes", headers=ADMIN).json()[0]
    data = begin(api, code).json()
    assert set(data) == {"session_id", "questions", "total_questions"}
    assert api.post("/api/camera/open", json={"session_id": data["session_id"]}).json()["watched"] is False
    r = api.post("/api/submit-all", json={"session_id": data["session_id"], "answers": {}})
    assert r.json()["status"] == "processing"


def test_an_unticked_code_is_not_watched(api, service):
    code = code_for(api, camera=False)
    assert "camera_checks" not in api.post("/api/validate-code", json={"code": code}).json()
    sid = begin(api, code).json()["session_id"]
    assert service.rows == {}
    assert api.post("/api/camera/open", json={"session_id": sid}).json() == {"watched": False}


# ── Starting ─────────────────────────────────────────────────────────────────
def test_a_ticked_code_is_watched(api, service, monkeypatch):
    monkeypatch.setattr(main, "resolve_employee", lambda **k: {"ok": True, "person": PERSON})
    code = code_for(api)
    assert api.post("/api/validate-code", json={"code": code}).json()["camera_checks"] is True
    assert api.get("/api/admin/access-codes", headers=ADMIN).json()[0]["camera_checks"] is True
    data = begin(api, code, EMPLOYEE).json()
    assert set(data) == {"session_id", "questions", "total_questions"}
    row = service.rows[data["session_id"]]
    # The employee code, as LMS sends it: that is what finds the photo LMS already has.
    assert (row["person_id"], row["kind"], row["name"], row["email"]) == ("E1001", "employee", "Master Name", "person@rdc.in")
    main._cache.clear()                                    # a restart: the person is read from the database again
    given = api.post("/api/camera/open", json={"session_id": data["session_id"]}).json()
    assert given == {"watched": True, "proctor_base": "/proctor", "proctor_session_id": row["id"], "proctor_token": "t"}


def test_an_outside_candidate_is_known_by_the_email_address():
    one = proctoring.person_of({"employee_code": None, "captured_email": "A@x.com "})
    assert one == proctoring.person_of({"captured_email": "a@x.com"}) != proctoring.person_of({"captured_email": "b@x.com"})
    assert len(one) <= 64 and "x.com" not in one


def test_a_code_is_not_generated_when_the_tick_cannot_be_kept(api, service):
    service.down = True
    r = api.post("/api/admin/generate-code", headers=ADMIN, json={"camera_checks": True})
    assert r.status_code == 503 and "not generated" in r.json()["detail"]
    assert api.get("/api/admin/access-codes", headers=ADMIN).json() == []


def test_a_silent_service_never_keeps_anybody_from_the_test(api, service):
    code = code_for(api)
    service.down = True
    assert api.post("/api/validate-code", json={"code": code}).json()["camera_checks"] is True      # last known
    sid = begin(api, code).json()["session_id"]
    assert api.post("/api/camera/open", json={"session_id": sid}).json() == {"watched": False}
    assert api.get("/api/admin/sessions", headers=ADMIN).status_code == 200
    service.down = False
    assert api.post("/api/submit-all", json={"session_id": sid, "answers": {}}).json()["status"] == "processing"
    # Told of the code at the end, the service lists the attempt as not watched.
    assert wait_for(lambda: service.finished)
    assert service.finished[0]["test_ref"] == code and service.finished[0]["started_at"]


def test_the_service_coming_back_is_used_when_the_page_opens(api, service):
    code = code_for(api)
    service.down = True
    sid = begin(api, code).json()["session_id"]
    service.down = False
    assert api.post("/api/camera/open", json={"session_id": sid}).json()["watched"] is True


# ── Stopped ──────────────────────────────────────────────────────────────────
def test_stopped_answers_are_kept_and_not_scored(api, service):
    code, sid, qs = started(api, service)
    given = {qs[0]["srt_id"]: "I would stop the pour.", qs[1]["srt_id"]: "  ", "SRT-UNKNOWN": "x"}
    # The page is not believed: only the service can stop a test.
    assert api.post("/api/camera/stopped", json={"session_id": sid, "answers": given}).json() == {"status": "in_progress"}
    assert not stored(sid).get("collected_answers")
    service.stop(sid)
    assert api.post("/api/camera/stopped", json={"session_id": sid, "answers": given}).json() == {"status": "suspended"}
    row = stored(sid)
    assert row["collected_answers"] == {qs[0]["srt_id"]: "I would stop the pour."}
    assert row["status"] == "suspended" and row["error"].startswith("Suspended: Moved away")
    assert not row["scores"] and api.fake.calls == []

    # Neither the page nor a bulk action gets it scored, and nobody starts again by themselves.
    r = api.post("/api/submit-all", json={"session_id": sid, "answers": {qs[2]["srt_id"]: "later"}})
    assert (r.status_code, r.json()["detail"]) == (423, proctoring.STOPPED_MESSAGE)
    assert begin(api, code).status_code == 423
    assert api.post(f"/api/admin/rescore/{sid}", headers=ADMIN).status_code == 409
    assert api.post(f"/api/admin/force-reset/{sid}", headers=ADMIN).status_code == 409
    assert api.post("/api/admin/rescore-stuck", headers=ADMIN).json()["scheduled"] == 0
    assert api.post("/api/admin/rescore-validation-batch", headers=ADMIN).json()["scheduled"] == 0
    assert stored(sid)["collected_answers"] == {qs[0]["srt_id"]: "I would stop the pour."}
    assert api.post("/api/camera/open", json={"session_id": sid}).json()["stopped"] == "suspended"
    # Somebody else with the same code is not affected.
    assert begin(api, code, {**EXTERNAL, "email": "other@example.com"}).status_code == 200


def test_a_submit_after_the_stop_is_held_with_its_answers(api, service):
    _, sid, qs = started(api, service)
    service.stop(sid, "second_person")
    assert api.post("/api/submit-all", json={"session_id": sid, "answers": {qs[0]["srt_id"]: "mine"}}).status_code == 423
    assert (stored(sid)["status"], stored(sid)["collected_answers"]) == ("suspended", {qs[0]["srt_id"]: "mine"})


def test_hr_opening_the_list_first_does_not_lose_the_answers(api, service):
    _, sid, qs = started(api, service)
    service.stop(sid)
    row = api.get("/api/admin/sessions", headers=ADMIN).json()[0]
    assert row["status"] == "suspended" and row["camera"]["state"] == "Suspended" and row["camera"]["colour"] == "red"
    answers = {qs[0]["srt_id"]: "sent a moment later"}
    api.post("/api/camera/stopped", json={"session_id": sid, "answers": answers})
    assert stored(sid)["collected_answers"] == answers
    api.post("/api/camera/stopped", json={"session_id": sid, "answers": {qs[0]["srt_id"]: "changed afterwards"}})
    assert stored(sid)["collected_answers"] == answers


def test_a_stop_the_page_never_reported_still_blocks_a_new_start(api, service):
    code, sid, _ = started(api, service)
    service.stop(sid)
    assert begin(api, code).status_code == 423
    assert stored(sid)["status"] == "suspended"


# ── HR decides ───────────────────────────────────────────────────────────────
def test_hr_lets_them_continue(api, service):
    code, sid, qs = started(api, service)
    service.stop(sid)
    api.post("/api/camera/stopped", json={"session_id": sid, "answers": {qs[0]["srt_id"]: "one"}})
    row = api.get("/api/admin/camera/sittings", headers=ADMIN).json()[0]
    assert row["can_continue"] and 88 <= row["minutes_left"] <= main.ASSESSMENT_MINUTES and row["answers"] == 1
    assert decide(api, sid, "continue").json() == {"status": "in_progress"}
    assert (stored(sid)["status"], stored(sid)["error"]) == ("in_progress", None)
    assert api.post("/api/camera/open", json={"session_id": sid}).json()["proctor_token"] == "t"
    r = api.post("/api/submit-all", json={"session_id": sid, "answers": {qs[0]["srt_id"]: "one", qs[1]["srt_id"]: "two"}})
    assert r.json()["status"] == "processing" and len(stored(sid)["collected_answers"]) == 2
    assert decide(api, sid, "accept").status_code == 409                       # decided already


def test_hr_cannot_let_them_continue_when_the_time_is_over(api, service):
    _, sid, qs = started(api, service)
    service.begin(sid, minutes_ago=main.ASSESSMENT_MINUTES + 1)
    service.stop(sid)
    api.post("/api/camera/stopped", json={"session_id": sid, "answers": {qs[0]["srt_id"]: "one"}})
    assert api.get("/api/admin/camera/sittings", headers=ADMIN).json()[0]["can_continue"] is False
    assert decide(api, sid, "continue").status_code == 409
    assert service.rows[sid]["status"] == "ended"


def test_hr_accepts_the_answers(api, service):
    _, sid, qs = started(api, service)
    service.stop(sid)
    api.post("/api/camera/stopped", json={"session_id": sid, "answers": {q["srt_id"]: "an answer" for q in qs[:3]}})
    assert decide(api, sid, "accept").json() == {"status": "processing"}
    row = stored(sid)
    assert row["status"] == "completed" and row["report"]["overall_score_out_of_300"] > 0


def test_hr_allows_a_retake(api, service):
    code, sid, _ = started(api, service)
    service.stop(sid)
    api.post("/api/camera/stopped", json={"session_id": sid})
    assert decide(api, sid, "accept").status_code == 409                       # nothing was answered
    assert decide(api, sid, "retake").json() == {"status": "set_aside"}
    assert "Retake allowed by admin" in stored(sid)["error"]
    again = begin(api, code)
    assert again.status_code == 200 and again.json()["session_id"] != sid
    assert api.post("/api/submit-all", json={"session_id": sid, "answers": {}}).status_code == 423


def test_nobody_decides_without_being_hr(api, service):
    _, sid, _ = started(api, service)
    service.stop(sid)
    api.post("/api/camera/stopped", json={"session_id": sid})
    for decision in ("continue", "accept", "retake"):
        assert api.post(f"/api/admin/camera/{sid}/{decision}").status_code == 401
    assert stored(sid)["status"] == "suspended"
    assert decide(api, sid, "forget").status_code == 404


# ── PQI ──────────────────────────────────────────────────────────────────────
def test_pqi_suspended_saves_nothing_and_is_not_swept(pqi, service):
    code, sid, qs = started(pqi, service, "pqi")
    save = lambda text: pqi.post("/api/save-answer", json={"session_id": sid, "srt_id": qs[0]["srt_id"], "text": text})  # noqa: E731
    assert save("first").status_code == 200
    service.stop(sid)
    assert save("after the stop").status_code == 423
    assert stored(sid)["collected_answers"] == {qs[0]["srt_id"]: "first"}
    assert begin(pqi, code).status_code == 423
    # Long past its deadline it still waits for HR.
    session = main._get(sid)
    session["deadline_at"] = "2020-01-01T00:00:00Z"
    pqi.get("/api/admin/sessions", headers=ADMIN)
    assert stored(sid)["status"] == "suspended" and pqi.fake.calls == []
    assert decide(pqi, sid, "retake").status_code == 200
    again = begin(pqi, code)
    assert again.status_code == 200 and again.json()["session_id"] != sid and again.json()["resumed"] is False


def test_pqi_time_starts_when_the_test_is_shown(pqi, service, monkeypatch):
    code = code_for(pqi, "pqi")
    data = begin(pqi, code).json()
    sid, before = data["session_id"], data["deadline_at"]
    time.sleep(1.1)
    left = pqi.post("/api/camera/started", json={"session_id": sid}).json()["remaining_seconds"]
    assert left >= main.ASSESSMENT_MINUTES * 60 - 1
    assert stored(sid)["deadline_at"] > before
    # Asking again cannot buy more than the ten minutes of setup, nor anything once an answer is saved.
    with monkeypatch.context() as later:
        later.setattr(database, "_utcnow", lambda: datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1))
        pqi.post("/api/camera/started", json={"session_id": sid})
    capped = datetime.fromisoformat(database.get_session(sid)["deadline_at"].rstrip("Z"))
    assert timedelta(minutes=9) < capped - datetime.fromisoformat(before.rstrip("Z")) <= timedelta(minutes=10, seconds=1)


def test_pqi_without_camera_checks_keeps_its_deadline(pqi, service):
    data = begin(pqi, code_for(pqi, "pqi", camera=False)).json()
    time.sleep(0.05)
    pqi.post("/api/camera/started", json={"session_id": data["session_id"]})
    assert stored(data["session_id"])["deadline_at"] == data["deadline_at"]


# ── Words ────────────────────────────────────────────────────────────────────
def test_words_for_hr():
    row = {"flags": ["moved", "phone_seen"], "end_reason": "moved_away", "would_end": None, "status": "ended", "started_at": "x"}
    assert proctoring.reasons(row) == [proctoring.REASONS["moved_away"], proctoring.REASONS["phone_seen"]]
    d = proctoring.detail({
        "session": {**row, "id": "a", "test_id": "b", "threshold": 0.363}, "reference": None, "consent": None,
        "frames": [{"id": 1, "at": "t", "trigger": "random", "score": 0.1, "decision": "ok", "has_image": True},
                   {"id": 2, "at": "t", "trigger": "random", "score": 0.7, "decision": "ok", "has_image": False}],
        "events": [{"at": "t", "type": "ended", "detail": {"reason": "moved_away"}}, {"at": "t", "type": "would_end", "detail": {}},
                   {"at": "t", "type": "something_new", "detail": None}]})
    assert [(p["id"], p["alert"]) for p in d["photos"]] == [(1, True)]
    assert d["photo_note"] == "Some photos have been deleted. What they showed is listed below."
    note = lambda *kept: proctoring._photo_note({"photo_hours": 24, "frames": [{"has_image": k} for k in kept]})
    assert note(True) == "Photos are deleted 24 hours after they are taken." and note() == ""
    assert note(False) == "The photos have been deleted, 24 hours after they were taken. What they showed is listed below."
    assert [e["text"] for e in d["events"]] == ["Suspended: " + proctoring.REASONS["moved_away"], "something new"]
