import os
from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, JSONResponse, FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from supabase import create_client
from apscheduler.schedulers.background import BackgroundScheduler

from gmail_client import build_flow, get_gmail_service, get_calendar_service, fetch_recent_messages
from classifier import classify
from datetime import datetime, timedelta
import asyncio
import hashlib
import hmac
import html
import urllib.parse
import base64
import email.utils
from email.mime.text import MIMEText

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])


# ---------------------------------------------------------------------------
# Password gate. Every page and action needs the site password, which lives in
# the SITE_PASSWORD variable on Railway (never in this repo). Until SITE_PASSWORD
# is set, the site stays open (as it always was) and the page shows a red warning.
# ---------------------------------------------------------------------------
SITE_PASSWORD = os.environ.get("SITE_PASSWORD", "")
SESSION_COOKIE = "batcave_session"
OPEN_PATHS = {"/login", "/logout"}


def _session_value() -> str:
    """The cookie value a logged-in browser holds. Changing SITE_PASSWORD logs every browser out."""
    return hmac.new(SITE_PASSWORD.encode(), b"batcave-session-v1", hashlib.sha256).hexdigest()


def _is_logged_in(request: Request) -> bool:
    if not SITE_PASSWORD:
        return True  # no password set up yet: leave the site open
    cookie = request.cookies.get(SESSION_COOKIE, "")
    return hmac.compare_digest(cookie, _session_value())


@app.middleware("http")
async def require_password(request: Request, call_next):
    if request.url.path in OPEN_PATHS or _is_logged_in(request):
        return await call_next(request)
    # the page itself sends people to the login screen; behind-the-scenes calls just get "not allowed"
    if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/login", status_code=303)
    return JSONResponse({"error": "login required"}, status_code=401)


def _login_page(message: str = "") -> HTMLResponse:
    note = f'<p class="note">{html.escape(message)}</p>' if message else ""
    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Batcave</title>
<style>
  body {{ background:#000; color:#fff; font-family:system-ui,sans-serif; display:flex; min-height:100vh;
         align-items:center; justify-content:center; margin:0; }}
  form {{ background:#111; border:1px solid #b026ff; border-radius:12px; padding:32px; width:min(320px,85vw); }}
  h1 {{ margin:0 0 20px; font-size:22px; color:#b026ff; }}
  input {{ width:100%; box-sizing:border-box; padding:10px; border-radius:8px; border:1px solid #444;
          background:#000; color:#fff; font-size:16px; margin-bottom:14px; }}
  button {{ width:100%; padding:10px; border:0; border-radius:8px; background:#b026ff; color:#fff;
           font-size:16px; cursor:pointer; }}
  .note {{ color:#ff8080; font-size:14px; margin:0 0 14px; }}
</style></head>
<body><form method="post" action="/login">
  <h1>The Batcave</h1>{note}
  <input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password">
  <button type="submit">Enter</button>
</form></body></html>""")


@app.get("/login")
def login_form():
    if not SITE_PASSWORD:
        return RedirectResponse("/", status_code=303)
    return _login_page()


@app.post("/login")
async def login_submit(request: Request):
    form = urllib.parse.parse_qs((await request.body()).decode())
    password = form.get("password", [""])[0]
    if not SITE_PASSWORD or not hmac.compare_digest(password.encode(), SITE_PASSWORD.encode()):
        await asyncio.sleep(1)  # slows down anyone trying to guess
        return _login_page("Wrong password.")
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(SESSION_COOKIE, _session_value(), max_age=60 * 60 * 24 * 365,
                        httponly=True, secure=True, samesite="lax")
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/")
def serve_dashboard():
    return FileResponse("dashboard.html")


def save_credentials(creds: dict):
    row = {
        "id": "me",
        "token": creds["token"],
        "refresh_token": creds["refresh_token"],
        "token_uri": creds["token_uri"],
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
        "scopes": ",".join(creds["scopes"]) if creds.get("scopes") else "",
    }
    supabase.table("app_credentials").upsert(row).execute()


def load_credentials():
    result = supabase.table("app_credentials").select("*").eq("id", "me").execute()
    if not result.data:
        return None
    row = result.data[0]
    return {
        "token": row["token"],
        "refresh_token": row["refresh_token"],
        "token_uri": row["token_uri"],
        "client_id": row["client_id"],
        "client_secret": row["client_secret"],
        "scopes": row["scopes"].split(",") if row["scopes"] else [],
    }


@app.get("/auth/start")
def auth_start():
    flow = build_flow()
    auth_url, _ = flow.authorization_url(access_type="offline", prompt="consent")
    return RedirectResponse(auth_url)


@app.get("/auth/callback")
def auth_callback(request: Request):
    flow = build_flow()
    flow.fetch_token(authorization_response=str(request.url))
    creds = flow.credentials
    save_credentials({
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": creds.scopes,
    })
    return JSONResponse({"status": "connected"})


def _create_calendar_event(creds, summary, date, time=None, description="Added from JARVIS", end_time=None):
    """Creates a real Google Calendar event. Returns both the id (needed to delete it later) and the link."""
    service = get_calendar_service(creds)
    time = time[:5] if time else time
    end_time = end_time[:5] if end_time else end_time
    if time:
        start_dt = datetime.fromisoformat(f"{date}T{time}:00")
        end_dt = start_dt + timedelta(hours=1)
        if end_time:
            candidate = datetime.fromisoformat(f"{date}T{end_time}:00")
            if candidate > start_dt:
                end_dt = candidate
        event = {
            "summary": summary,
            "start": {"dateTime": start_dt.isoformat(), "timeZone": "America/Chicago"},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": "America/Chicago"},
            "description": description,
        }
    else:
        end_date = (datetime.fromisoformat(date) + timedelta(days=1)).date().isoformat()
        event = {
            "summary": summary,
            "start": {"date": date},
            "end": {"date": end_date},
            "description": description,
        }
    created = service.events().insert(calendarId="primary", body=event).execute()
    return {"id": created.get("id"), "link": created.get("htmlLink")}


def _fetch_calendar_events(creds, days_ahead=30):
    """Pulls upcoming events straight from Google Calendar, so things added there (not through JARVIS) still show up here."""
    service = get_calendar_service(creds)
    now = datetime.utcnow()
    time_min = now.isoformat() + "Z"
    time_max = (now + timedelta(days=days_ahead)).isoformat() + "Z"
    events_result = service.events().list(
        calendarId="primary", timeMin=time_min, timeMax=time_max,
        singleEvents=True, orderBy="startTime", maxResults=100,
    ).execute()

    parsed = []
    for e in events_result.get("items", []):
        start = e.get("start", {})
        if "date" in start:
            due_date, due_time = start["date"], None
        elif "dateTime" in start:
            dt = datetime.fromisoformat(start["dateTime"])
            due_date, due_time = dt.date().isoformat(), dt.strftime("%H:%M")
        else:
            continue
        parsed.append({
            "id": f"gcal-{e['id']}",
            "text": e.get("summary", "(no title)"),
            "due_date": due_date,
            "due_time": due_time,
            "source": "calendar",
            "done": False,
            "calendar_event_link": e.get("htmlLink"),
        })
    return parsed


def _social_ids():
    """Calendar event ids you've marked as social."""
    try:
        return {r["event_id"] for r in supabase.table("social_events").select("event_id").execute().data}
    except Exception as e:
        print(f"social_events table unavailable: {e}")
        return set()


def _calendar_done_ids():
    """Calendar events you've checked off in JARVIS (the real event stays on Google Calendar)."""
    try:
        return {r["event_id"] for r in supabase.table("calendar_done").select("event_id").execute().data}
    except Exception as e:
        print(f"calendar_done table unavailable: {e}")
        return set()


# What the last sync did, so the site can say why it failed. Resets when Railway restarts.
last_sync = {"time": None, "ok": None, "message": "No sync has run since the server started."}


def _friendly_error(e: Exception) -> str:
    """Turns a raw error into something Barak can act on."""
    text = str(e)
    low = text.lower()
    if "credit balance" in low:
        return "Out of Anthropic API credit. Add credit at console.anthropic.com (Plans & Billing), in the same organization as the API key."
    if "invalid x-api-key" in low or "authentication_error" in low:
        return "The Anthropic API key in Railway is wrong or was deleted. Make a new key and update ANTHROPIC_API_KEY in Railway."
    if "invalid_grant" in low or "token has been expired or revoked" in low or "refresherror" in type(e).__name__.lower():
        return "Google sign-in expired. Visit /auth/start on this site to sign in again."
    if "rate_limit" in low or "overloaded" in low:
        return "Anthropic was busy. The next sync will try again."
    return f"Unexpected error: {text[:200]}"


@app.get("/sync/status")
def sync_status():
    return {**last_sync, "password_set": bool(SITE_PASSWORD)}


def _unclassified(email: dict) -> dict:
    """Used when the AI can't be reached: the email is still saved, and the next sync tries again."""
    return {
        "category": "other", "summary": None, "full_summary": None,
        "action_needed": None, "due_date": None, "due_time": None,
        "needs_reply": False, "source": "unclassified", "confidence": None,
    }


@app.post("/sync")
def sync():
    """Pulls recent emails, classifies the ones not seen before, and saves them to Supabase.
    Emails already classified are skipped, so each email costs one AI call, once.
    If the AI fails, the email is saved anyway (category "other") and retried on the next sync.
    Action items found in emails are saved as SUGGESTED tasks (approved = false).
    They only become real tasks (and Calendar events) when you approve them on the Tasks page."""
    def finish(ok, message, status_code=200, **extra):
        last_sync.update(time=datetime.now().isoformat(timespec="seconds"), ok=ok, message=message)
        body = {"ok": ok, "message": message, **extra}
        return body if status_code == 200 else JSONResponse(body, status_code=status_code)

    creds = load_credentials()
    if not creds:
        return finish(False, "Not signed in to Google. Visit /auth/start on this site.", 401)

    try:
        service = get_gmail_service(creds)
        messages = fetch_recent_messages(service)
    except Exception as e:
        print(f"Sync failed reading Gmail: {e}")
        return finish(False, _friendly_error(e), 502)

    # Look up which of these emails are already saved, so we don't pay to classify them again.
    ids = [m["id"] for m in messages]
    known = {}
    if ids:
        rows = supabase.table("emails").select("id, archived, source").in_("id", ids).execute().data
        known = {r["id"]: r for r in rows}

    results = []
    skipped = 0
    ai_error = None  # once the AI fails (no credit, bad key), stop calling it for the rest of this sync
    for email in messages:
        existing = known.get(email["id"])
        if existing and (existing.get("archived") or existing.get("source") != "unclassified"):
            skipped += 1
            continue

        if ai_error:
            result = _unclassified(email)
        else:
            try:
                result = classify(email)
            except Exception as e:
                print(f"Classification error on email {email['id']}: {e}")
                ai_error = e
                result = _unclassified(email)

        row = {
            "id": email["id"],
            "sender": email["sender"],
            "subject": email["subject"],
            "category": result["category"],
            "summary": result["summary"],
            "action_needed": result.get("action_needed"),
            "body": email["body"],
            "full_summary": result.get("full_summary"),
            "needs_reply": result.get("needs_reply", False),
            "source": result["source"],
            "confidence": result.get("confidence"),
            "received_at": email["received_at"],
            "due_date": result.get("due_date"),
            "due_time": result.get("due_time"),
            "thread_id": email["thread_id"],
            "message_id_header": email.get("message_id_header"),
        }
        supabase.table("emails").upsert(row).execute()

        existing_email = supabase.table("emails").select("task_dismissed").eq("id", email["id"]).execute().data
        was_dismissed = existing_email[0].get("task_dismissed") if existing_email else False

        if result.get("action_needed") and not was_dismissed:
            existing = supabase.table("tasks").select("id").eq("source_email_id", email["id"]).execute()
            if not existing.data:
                supabase.table("tasks").insert({
                    "text": result["action_needed"],
                    "due_date": result.get("due_date"),
                    "due_time": result.get("due_time"),
                    "source": "ai",
                    "source_email_id": email["id"],
                    "done": False,
                    "approved": False,
                }).execute()

        results.append(row)

    saved = len(results)
    if ai_error:
        return finish(False, _friendly_error(ai_error) + f" ({saved} emails saved without summaries.)",
                      synced=saved, skipped=skipped)
    return finish(True, f"{saved} new emails, {skipped} already saved.", synced=saved, skipped=skipped)


@app.post("/calendar/event")
def create_calendar_event(payload: dict):
    """payload = {"summary": "...", "date": "YYYY-MM-DD", "time": "HH:MM" (optional)}"""
    creds = load_credentials()
    if not creds:
        return JSONResponse({"error": "not authenticated, visit /auth/start first"}, status_code=401)
    event = _create_calendar_event(creds, payload["summary"], payload["date"], payload.get("time"))
    return {"status": "created", "link": event["link"]}


@app.get("/calendar/week")
def calendar_week(start: str):
    """start = first day of the week, like 2026-11-08. Returns that week's Google Calendar events."""
    creds = load_credentials()
    if not creds:
        return JSONResponse({"error": "not authenticated, visit /auth/start first"}, status_code=401)
    try:
        start_date = datetime.fromisoformat(start).date()
    except ValueError:
        return JSONResponse({"error": "start must look like 2026-11-08"}, status_code=400)
    end_date = start_date + timedelta(days=7)  # exclusive

    service = get_calendar_service(creds)
    # ask for a slightly wider window, then keep only events whose date falls inside the week
    time_min = (datetime.combine(start_date, datetime.min.time()) - timedelta(days=1)).isoformat() + "Z"
    time_max = (datetime.combine(end_date, datetime.min.time()) + timedelta(days=1)).isoformat() + "Z"
    try:
        result = service.events().list(
            calendarId="primary", timeMin=time_min, timeMax=time_max,
            singleEvents=True, orderBy="startTime", maxResults=250, timeZone="America/Chicago",
        ).execute()
    except Exception as e:
        print(f"Could not read calendar week: {e}")
        return JSONResponse({"error": "could not read calendar"}, status_code=502)

    social_ids = _social_ids()
    events = []
    for e in result.get("items", []):
        # events JARVIS made for tasks are tasks, not social plans
        if (e.get("description") or "").strip() == "Added from JARVIS":
            continue
        if e.get("status") == "cancelled":
            continue
        s, en = e.get("start", {}), e.get("end", {})
        base = {
            "id": e["id"],
            "title": e.get("summary", "(no title)"),
            "location": e.get("location"),
            "link": e.get("htmlLink"),
            "social": e["id"] in social_ids,
        }
        if "date" in s:
            day = datetime.fromisoformat(s["date"]).date()
            last = datetime.fromisoformat(en["date"]).date() if "date" in en else day + timedelta(days=1)
            multi_day = (last - day).days > 1
            day, last = max(day, start_date), min(last, end_date)
            while day < last:
                events.append({**base, "date": day.isoformat(), "all_day": True, "start_time": None, "end_time": None, "multi_day": multi_day})
                day += timedelta(days=1)
        elif "dateTime" in s:
            sdt = datetime.fromisoformat(s["dateTime"])
            if not (start_date <= sdt.date() < end_date):
                continue
            edt = datetime.fromisoformat(en["dateTime"]) if "dateTime" in en else None
            events.append({
                **base, "date": sdt.date().isoformat(), "all_day": False,
                "start_time": sdt.strftime("%H:%M"), "end_time": edt.strftime("%H:%M") if edt else None,
                "multi_day": bool(edt and edt.date() != sdt.date()),
            })
    return events


def _http_status(e):
    return getattr(getattr(e, "resp", None), "status", None)


@app.delete("/calendar/event/{event_id}")
def delete_calendar_event(event_id: str):
    """Deletes an event from Google Calendar and forgets any social/done marks for it."""
    creds = load_credentials()
    if not creds:
        return JSONResponse({"error": "not authenticated, visit /auth/start first"}, status_code=401)
    try:
        service = get_calendar_service(creds)
        service.events().delete(calendarId="primary", eventId=event_id).execute()
    except Exception as e:
        status = _http_status(e)
        if status not in (404, 410):  # already gone counts as deleted
            print(f"Could not delete calendar event {event_id}: {e}")
            if status == 403:
                return JSONResponse({"error": "Google won't let this account delete that event"}, status_code=403)
            return JSONResponse({"error": "could not delete the event"}, status_code=502)
    for table in ("social_events", "calendar_done"):
        try:
            supabase.table(table).delete().eq("event_id", event_id).execute()
        except Exception as e:
            print(f"Could not clean up {table} for {event_id}: {e}")
    return {"status": "deleted"}


@app.patch("/calendar/event/{event_id}")
def edit_calendar_event(event_id: str, payload: dict):
    """payload = {"title": "...", "date": "YYYY-MM-DD", "time": "HH:MM" (optional), "end_time": "HH:MM" (optional)}"""
    creds = load_credentials()
    if not creds:
        return JSONResponse({"error": "not authenticated, visit /auth/start first"}, status_code=401)
    title = (payload.get("title") or "").strip()
    date = payload.get("date")
    if not title or not date:
        return JSONResponse({"error": "title and date are required"}, status_code=400)
    time = (payload.get("time") or "")[:5] or None
    end_time = (payload.get("end_time") or "")[:5] or None
    try:
        service = get_calendar_service(creds)
        ev = service.events().get(calendarId="primary", eventId=event_id).execute()
        ev["summary"] = title
        if time:
            start_dt = datetime.fromisoformat(f"{date}T{time}:00")
            end_dt = start_dt + timedelta(hours=1)
            if end_time:
                candidate = datetime.fromisoformat(f"{date}T{end_time}:00")
                if candidate > start_dt:
                    end_dt = candidate
            ev["start"] = {"dateTime": start_dt.isoformat(), "timeZone": "America/Chicago"}
            ev["end"] = {"dateTime": end_dt.isoformat(), "timeZone": "America/Chicago"}
        else:
            next_day = (datetime.fromisoformat(date) + timedelta(days=1)).date().isoformat()
            ev["start"] = {"date": date}
            ev["end"] = {"date": next_day}
        updated = service.events().update(calendarId="primary", eventId=event_id, body=ev).execute()
    except ValueError:
        return JSONResponse({"error": "that date or time doesn't look right"}, status_code=400)
    except Exception as e:
        print(f"Could not edit calendar event {event_id}: {e}")
        if _http_status(e) == 403:
            return JSONResponse({"error": "Google won't let this account change that event"}, status_code=403)
        return JSONResponse({"error": "could not save the change"}, status_code=502)
    return {"status": "updated", "link": updated.get("htmlLink")}


@app.post("/social/toggle")
def social_toggle(payload: dict):
    """payload = {"event_id": "...", "social": true or false}"""
    event_id = payload["event_id"]
    if payload.get("social"):
        supabase.table("social_events").upsert({"event_id": event_id}).execute()
    else:
        supabase.table("social_events").delete().eq("event_id", event_id).execute()
    return {"status": "ok"}


@app.post("/social/event")
def social_event(payload: dict):
    """payload = {"title": "...", "date": "YYYY-MM-DD", "time": "HH:MM" (optional), "end_time": "HH:MM" (optional)}"""
    creds = load_credentials()
    if not creds:
        return JSONResponse({"error": "not authenticated, visit /auth/start first"}, status_code=401)
    title = (payload.get("title") or "").strip()
    date = payload.get("date")
    if not title or not date:
        return JSONResponse({"error": "title and date are required"}, status_code=400)
    social = payload.get("social", True)
    try:
        event = _create_calendar_event(
            creds, title, date, payload.get("time") or None,
            description="Social event added from JARVIS" if social else "Event added from JARVIS",
            end_time=payload.get("end_time") or None,
        )
    except Exception as e:
        print(f"Could not create calendar event: {e}")
        return JSONResponse({"error": "could not create the calendar event"}, status_code=502)
    if social:
        try:
            supabase.table("social_events").upsert({"event_id": event["id"]}).execute()
        except Exception as e:
            # the event is on your calendar either way; only the social marking failed
            print(f"Event created but could not mark it social: {e}")
    return {"status": "created", "id": event["id"], "link": event["link"]}


@app.get("/tasks")
def list_tasks():
    db_tasks = supabase.table("tasks").select("*").order("due_date").execute().data
    creds = load_credentials()
    if not creds:
        return db_tasks

    try:
        cal_events = _fetch_calendar_events(creds)
    except Exception as e:
        print(f"Could not fetch calendar events: {e}")
        return db_tasks

    done_ids = _calendar_done_ids()
    existing_keys = {(t.get("text"), t.get("due_date")) for t in db_tasks}
    merged = list(db_tasks)
    for ev in cal_events:
        if (ev["text"], ev["due_date"]) not in existing_keys:
            ev["done"] = ev["id"][len("gcal-"):] in done_ids
            merged.append(ev)
    return merged


@app.post("/tasks")
def create_task(payload: dict):
    """payload = {"text": "...", "due_date": "YYYY-MM-DD" (optional), "due_time": "HH:MM" (optional)}"""
    row = {
        "text": payload["text"],
        "due_date": payload.get("due_date"),
        "due_time": payload.get("due_time"),
        "source": "manual",
        "done": False,
        "approved": True,
    }
    if row["due_date"]:
        creds = load_credentials()
        if creds:
            try:
                event = _create_calendar_event(creds, row["text"], row["due_date"], row["due_time"])
                row["calendar_event_id"] = event["id"]
                row["calendar_event_link"] = event["link"]
            except Exception as e:
                print(f"Could not auto-create calendar event: {e}")
    created = supabase.table("tasks").insert(row).execute()
    return created.data[0]


@app.post("/tasks/{task_id}/approve")
def approve_task(task_id: str):
    """Turns a suggested task into a real one, and adds it to Google Calendar if it has a due date."""
    found = supabase.table("tasks").select("*").eq("id", task_id).execute().data
    if not found:
        return JSONResponse({"error": "task not found"}, status_code=404)
    t = found[0]

    update = {"approved": True}
    if t.get("due_date") and not t.get("calendar_event_id"):
        creds = load_credentials()
        if creds:
            try:
                event = _create_calendar_event(creds, t["text"], t["due_date"], t.get("due_time"))
                update["calendar_event_id"] = event["id"]
                update["calendar_event_link"] = event["link"]
            except Exception as e:
                print(f"Could not create calendar event for approved task {task_id}: {e}")

    updated = supabase.table("tasks").update(update).eq("id", task_id).execute()
    return updated.data[0]


@app.patch("/tasks/{task_id}")
def update_task(task_id: str, payload: dict):
    """payload = {"done": true or false}"""
    if task_id.startswith("gcal-"):
        event_id = task_id[len("gcal-"):]
        try:
            if payload["done"]:
                supabase.table("calendar_done").upsert({"event_id": event_id}).execute()
            else:
                supabase.table("calendar_done").delete().eq("event_id", event_id).execute()
        except Exception as e:
            print(f"Could not save done state for calendar event {event_id}: {e}")
            return JSONResponse({"error": "could not save"}, status_code=500)
        return {"status": "updated"}
    supabase.table("tasks").update({"done": payload["done"]}).eq("id", task_id).execute()
    return {"status": "updated"}


@app.delete("/tasks/{task_id}")
def delete_task(task_id: str):
    """Deletes the task (or dismisses a suggestion), removes its Calendar event if it has one,
    and marks the originating email so a future sync doesn't just recreate the same task."""
    if task_id.startswith("gcal-"):
        creds = load_credentials()
        if not creds:
            return JSONResponse({"error": "not authenticated"}, status_code=401)
        real_event_id = task_id[len("gcal-"):]
        try:
            service = get_calendar_service(creds)
            service.events().delete(calendarId="primary", eventId=real_event_id).execute()
        except Exception as e:
            print(f"Could not delete calendar event {real_event_id}: {e}")
        return {"status": "deleted"}

    task = supabase.table("tasks").select("*").eq("id", task_id).execute().data
    if task:
        t = task[0]
        if t.get("calendar_event_id"):
            creds = load_credentials()
            if creds:
                try:
                    service = get_calendar_service(creds)
                    service.events().delete(calendarId="primary", eventId=t["calendar_event_id"]).execute()
                except Exception as e:
                    print(f"Could not delete calendar event for task {task_id}: {e}")
        if t.get("source_email_id"):
            supabase.table("emails").update({"task_dismissed": True}).eq("id", t["source_email_id"]).execute()
    supabase.table("tasks").delete().eq("id", task_id).execute()
    return {"status": "deleted"}


@app.get("/emails")
def list_emails(category: str | None = None):
    # archived emails are hidden from the dashboard (they are still in Gmail)
    query = supabase.table("emails").select("*").eq("archived", False).order("received_at", desc=True)
    if category:
        query = query.eq("category", category)
    return query.execute().data


@app.delete("/emails/{email_id}")
def delete_email(email_id: str):
    """Moves the email to Trash in Gmail (recoverable for 30 days) and removes it from the dashboard's view."""
    creds = load_credentials()
    if not creds:
        return JSONResponse({"error": "not authenticated, visit /auth/start first"}, status_code=401)

    service = get_gmail_service(creds)
    service.users().messages().trash(userId="me", id=email_id).execute()

    # unlink any task tied to this email so it isn't lost, but no longer blocks deletion
    supabase.table("tasks").update({"source_email_id": None}).eq("source_email_id", email_id).execute()

    supabase.table("emails").delete().eq("id", email_id).execute()
    return {"status": "trashed"}


@app.post("/emails/{email_id}/reply")
def send_reply(email_id: str, payload: dict):
    """payload = {"body": "reply text"} -- sends immediately once you click Send on the dashboard."""
    creds = load_credentials()
    if not creds:
        return JSONResponse({"error": "not authenticated, visit /auth/start first"}, status_code=401)

    record = supabase.table("emails").select("*").eq("id", email_id).single().execute().data
    if not record:
        return JSONResponse({"error": "email not found"}, status_code=404)

    service = get_gmail_service(creds)
    _, to_addr = email.utils.parseaddr(record["sender"])

    msg = MIMEText(payload["body"])
    msg["to"] = to_addr
    subject = record["subject"] or ""
    msg["subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    if record.get("message_id_header"):
        msg["In-Reply-To"] = record["message_id_header"]
        msg["References"] = record["message_id_header"]

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    message_body = {"raw": raw}
    if record.get("thread_id"):
        message_body["threadId"] = record["thread_id"]

    sent = service.users().messages().send(userId="me", body=message_body).execute()
    return {"status": "sent", "id": sent.get("id")}


# Re-syncs every 2 hours automatically once the app is running.
scheduler = BackgroundScheduler()
scheduler.add_job(sync, "interval", hours=2)
scheduler.start()
