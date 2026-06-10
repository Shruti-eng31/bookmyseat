"""
movies/email_service.py
=======================
Background email queue for booking confirmations.

Architecture
------------
• A single daemon thread runs a queue (queue.Queue) and processes email
  jobs without blocking the HTTP request/response cycle.
• The HTTP handler calls send_booking_confirmation() which puts a job on
  the queue and returns immediately — the user sees the success page in
  milliseconds regardless of SMTP latency.
• The worker thread picks up the job, renders the HTML template, and sends
  via Django's mail backend.
• On failure the job is re-queued with exponential back-off up to
  EMAIL_MAX_RETRIES times, then marked permanently failed.

Security
--------
• Recipient email is read from the DB (user.email) — never from any
  client-supplied input.
• The EmailLog stores only metadata (status, retry count, error message).
  Full email body is NOT stored, so sensitive data (payment ID, seat
  numbers) is not persisted in a secondary table.
• Error messages are sanitised before logging — no passwords or secrets
  are logged.
• The SMTP password is read from environment variables only; it never
  appears in source code.

Monitoring
----------
• Every attempt updates EmailLog.status and EmailLog.error_message.
• Failed emails (status='failed') are visible in Django admin under
  Movies → Email logs.
• The /analytics/ dashboard shows failed email count as a KPI.
"""

import logging
import queue
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import strip_tags

logger = logging.getLogger('movies.email')

# ── In-process job queue (no Redis / Celery required) ────────────────────────
_email_queue   = queue.Queue()
_worker_thread = None
_worker_lock   = threading.Lock()

MAX_RETRIES        = getattr(settings, 'EMAIL_MAX_RETRIES', 3)
BACKOFF_BASE       = getattr(settings, 'EMAIL_RETRY_BACKOFF_BASE', 60)  # seconds


# ── Queue a job ───────────────────────────────────────────────────────────────

def send_booking_confirmation(user, theater, booked_seats, payment_id=None):
    """
    Queue a booking confirmation email.  Returns immediately — does NOT block.

    Parameters
    ----------
    user         : django.contrib.auth.models.User
    theater      : movies.models.Theater
    booked_seats : list of movies.models.Seat
    payment_id   : str | None  (Razorpay payment_id or None for direct booking)
    """
    if not user.email:
        logger.warning(
            "Booking confirmation skipped – user %s has no email address.",
            user.username,
        )
        return

    # Create EmailLog entry immediately (status=pending) so the admin can see it
    from movies.models import EmailLog, Booking

    # Link to first booking for this user+theater (best-effort)
    booking = Booking.objects.filter(
        user=user, theater=theater,
    ).order_by('-booked_at').first()

    log = EmailLog.objects.create(
        booking      = booking,
        recipient    = user.email,
        subject      = f'Booking Confirmed – {theater.movie.name} | CineVerse',
        status       = EmailLog.STATUS_PENDING,
        next_retry_at= timezone.now(),
    )

    job = {
        'log_id':      log.id,
        'user_id':     user.id,
        'theater_id':  theater.id,
        'seat_ids':    [s.id for s in booked_seats],
        'payment_id':  payment_id,
        'attempt':     0,
    }

    _email_queue.put(job)
    _ensure_worker_running()
    logger.info("Email job queued for user=%s log_id=%s", user.username, log.id)


# ── Worker thread ─────────────────────────────────────────────────────────────

def _ensure_worker_running():
    global _worker_thread
    with _worker_lock:
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_thread = threading.Thread(
                target=_worker_loop,
                name='EmailWorker',
                daemon=True,   # dies with the process — no orphan threads
            )
            _worker_thread.start()
            logger.debug("Email worker thread started.")


def _worker_loop():
    """
    Continuously drains the queue.
    Runs in a daemon thread — safe to stop when Django shuts down.
    """
    logger.info("Email worker running.")
    while True:
        try:
            job = _email_queue.get(timeout=30)   # block max 30s then re-check
        except queue.Empty:
            continue

        try:
            _process_job(job)
        except Exception as exc:
            # Catch-all so the worker thread never dies on an unexpected error
            logger.exception("Unexpected error in email worker: %s", exc)
        finally:
            _email_queue.task_done()


def _process_job(job):
    """
    Render and send one email job.  On failure, re-queue with back-off.
    """
    import django
    # Needed when the thread starts before Django is fully ready
    try:
        django.setup()
    except RuntimeError:
        pass   # already set up

    from django.contrib.auth.models import User
    from movies.models import EmailLog, Seat, Theater

    log_id     = job['log_id']
    attempt    = job['attempt']
    payment_id = job.get('payment_id')

    try:
        log     = EmailLog.objects.get(pk=log_id)
        user    = User.objects.get(pk=job['user_id'])
        theater = Theater.objects.select_related('movie').get(pk=job['theater_id'])
        seats   = list(Seat.objects.filter(id__in=job['seat_ids']))
    except Exception as exc:
        logger.error("Email job %s: could not load objects – %s", log_id, exc)
        return

    # ── Build context — no raw secrets, no full user credentials ─────────────
    context = {
        'user':        user,
        'movie':       theater.movie,
        'theater':     theater,
        'seats':       seats,
        'seat_numbers': ', '.join(s.seat_number for s in seats),
        'payment_id':  payment_id or 'N/A (Direct Booking)',
        'booked_at':   timezone.now(),
        'support_email': 'support@cineverse.local',
        'site_name':   'CineVerse',
    }

    # ── Render templates ──────────────────────────────────────────────────────
    try:
        html_body  = render_to_string('emails/booking_confirmation.html', context)
        plain_body = render_to_string('emails/booking_confirmation.txt',  context)
    except Exception as exc:
        logger.error("Email job %s: template render failed – %s", log_id, exc)
        _mark_failed(log, f"Template error: {exc}")
        return

    # ── Send ──────────────────────────────────────────────────────────────────
    try:
        msg = EmailMultiAlternatives(
            subject      = log.subject,
            body         = plain_body,
            from_email   = settings.DEFAULT_FROM_EMAIL,
            to           = [user.email],      # from DB, not client input
        )
        msg.attach_alternative(html_body, 'text/html')
        msg.send(fail_silently=False)

        # ── Success ───────────────────────────────────────────────────────────
        log.status  = EmailLog.STATUS_SENT
        log.sent_at = timezone.now()
        log.save(update_fields=['status', 'sent_at'])
        logger.info(
            "Confirmation email sent: log_id=%s user=%s seats=%s",
            log_id, user.username, [s.seat_number for s in seats],
        )

    except Exception as exc:
        attempt += 1
        # Sanitise error — don't log SMTP password if it appears in the traceback
        safe_error = _sanitise_error(str(exc))
        logger.warning(
            "Email send failed (attempt %d/%d): log_id=%s error=%s",
            attempt, MAX_RETRIES, log_id, safe_error,
        )

        if attempt < MAX_RETRIES:
            # Exponential back-off: 60s, 120s, 240s
            delay        = BACKOFF_BASE * (2 ** (attempt - 1))
            next_retry   = timezone.now() + timedelta(seconds=delay)
            log.status        = EmailLog.STATUS_RETRYING
            log.retry_count   = attempt
            log.error_message = safe_error
            log.next_retry_at = next_retry
            log.save(update_fields=['status', 'retry_count', 'error_message', 'next_retry_at'])

            # Re-queue with incremented attempt counter after the back-off delay
            retry_job          = dict(job)
            retry_job['attempt'] = attempt
            threading.Timer(delay, lambda j=retry_job: _email_queue.put(j)).start()
            logger.info("Email job %s will retry in %ds.", log_id, delay)
        else:
            _mark_failed(log, safe_error)


def _mark_failed(log, error_msg):
    log.status        = log.STATUS_FAILED
    log.error_message = error_msg[:1000]   # cap length
    log.save(update_fields=['status', 'error_message'])
    logger.error(
        "Email permanently failed after %d retries: log_id=%s",
        MAX_RETRIES, log.id,
    )


def _sanitise_error(msg):
    """Remove anything that looks like a password or secret from error strings."""
    import re
    # Blank out SMTP password patterns
    msg = re.sub(r'(password|secret|token|key)\s*[=:]\s*\S+',
                 r'\1=***', msg, flags=re.IGNORECASE)
    return msg[:500]
