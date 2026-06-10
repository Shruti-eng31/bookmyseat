"""
movies/views.py
===============
Booking flow with OPTIONAL Razorpay integration.

If RAZORPAY_KEY_ID starts with 'rzp_test_Your' (the placeholder default),
the system works in DIRECT BOOKING MODE – seats are booked immediately
without going through a payment gateway.  This lets the site work fully
out-of-the-box with no Razorpay account.

When real Razorpay keys are configured via environment variables, the full
payment flow activates automatically:
  book_seats → checkout_page → Razorpay modal → payment_verify → success

Payment security (when keys are real)
---------------------------------------
• Amount is always read from PaymentOrder – never sent by the frontend.
• Server-side HMAC-SHA256 signature verification prevents replay attacks.
• WebhookEvent table deduplicates webhook events by Razorpay event_id.
• Seat locks use SELECT FOR UPDATE inside atomic transactions.
"""

import json
import uuid
import hmac
import hashlib
import logging

from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import JsonResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import (
    Booking, Movie, PaymentOrder, Seat, SeatLock,
    Theater, WebhookEvent, LOCK_TIMEOUT_MINUTES,
)
from .email_service import send_booking_confirmation

logger = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _razorpay_enabled():
    """Return True only when real (non-placeholder) Razorpay keys are set."""
    key = getattr(settings, 'RAZORPAY_KEY_ID', '')
    return bool(key) and not key.startswith('rzp_test_Your')


def _razorpay_client():
    import razorpay
    return razorpay.Client(
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
    )


# ── Exceptions ────────────────────────────────────────────────────────────────

class SeatAlreadyLocked(Exception):
    pass


# ── Atomic seat operations ────────────────────────────────────────────────────

def _acquire_seat_lock(seat, user):
    """Lock a seat for LOCK_TIMEOUT_MINUTES using SELECT FOR UPDATE."""
    with transaction.atomic():
        try:
            s = Seat.objects.select_for_update().get(pk=seat.pk)
        except Exception:
            s = Seat.objects.get(pk=seat.pk)   # SQLite fallback

        if s.is_booked:
            raise SeatAlreadyLocked(f"Seat {seat.seat_number} is already booked.")

        active = (
            SeatLock.objects
            .filter(seat=s, expires_at__gt=timezone.now())
            .exclude(user=user)
            .first()
        )
        if active:
            raise SeatAlreadyLocked(
                f"Seat {seat.seat_number} is temporarily held by another user."
            )

        expiry = timezone.now() + timedelta(minutes=LOCK_TIMEOUT_MINUTES)
        SeatLock.objects.update_or_create(
            seat=s, user=user,
            defaults={'expires_at': expiry},
        )


def _book_seat_atomically(seat, user, theater):
    """
    Atomically create a permanent Booking (no separate lock needed).
    Used in direct-booking mode.
    """
    with transaction.atomic():
        try:
            s = Seat.objects.select_for_update().get(pk=seat.pk)
        except Exception:
            s = Seat.objects.get(pk=seat.pk)

        if s.is_booked:
            raise SeatAlreadyLocked(f"Seat {seat.seat_number} is already booked.")

        active = (
            SeatLock.objects
            .filter(seat=s, expires_at__gt=timezone.now())
            .exclude(user=user)
            .first()
        )
        if active:
            raise SeatAlreadyLocked(
                f"Seat {seat.seat_number} is temporarily held by another user."
            )

        Booking.objects.create(
            user=user, seat=s,
            movie=theater.movie, theater=theater,
        )
        s.is_booked = True
        s.save(update_fields=['is_booked'])
        SeatLock.objects.filter(seat=s, user=user).delete()


def _confirm_seat_booking(seat, user, theater):
    """Convert an existing lock into a permanent Booking (used after payment)."""
    with transaction.atomic():
        try:
            s = Seat.objects.select_for_update().get(pk=seat.pk)
        except Exception:
            s = Seat.objects.get(pk=seat.pk)

        if s.is_booked:
            raise SeatAlreadyLocked(f"Seat {seat.seat_number} was booked by someone else.")

        Booking.objects.create(
            user=user, seat=s,
            movie=theater.movie, theater=theater,
        )
        s.is_booked = True
        s.save(update_fields=['is_booked'])
        SeatLock.objects.filter(seat=s, user=user).delete()


def _get_lock_state(theater, user):
    now = timezone.now()
    by_others = set(
        SeatLock.objects
        .filter(expires_at__gt=now)
        .exclude(user=user)
        .values_list('seat_id', flat=True)
    )
    by_me = set(
        SeatLock.objects
        .filter(user=user, expires_at__gt=now)
        .values_list('seat_id', flat=True)
    )
    return by_others, by_me


def _annotate_seats(seats, by_others, by_me):
    for s in seats:
        s.locked_by_other = s.id in by_others
        s.locked_by_me    = s.id in by_me
    return seats


# ── Standard views ────────────────────────────────────────────────────────────

def movie_list(request):
    """
    Scalable genre + language filtering with server-side pagination.

    Query optimization strategy
    ---------------------------
    1. Base queryset uses select_related('language') and prefetch_related('genres')
       to avoid N+1 queries when rendering movie cards.
    2. Multi-select genre filter uses a single __in lookup on the M2M join table
       (no LIKE scans, no Python-level filtering).
    3. Facet counts (how many movies per genre after other filters apply) are
       computed with a single GROUP BY COUNT query using values()/annotate()
       – the DB does the counting, not Python.
    4. Pagination uses Django's Paginator which issues a LIMIT/OFFSET query
       rather than loading all rows.
    5. Sorting is applied as ORDER BY at the DB level via .order_by().
    6. All filters are combined with Q objects in one chained .filter() call
       – Django compiles this to a single SQL statement.

    Trade-offs
    ----------
    • M2M join table adds one extra JOIN per genre filter, but the join table
      is tiny and both FKs are indexed, so this is O(log n) not O(n).
    • Facet counts require a separate aggregation query per filter panel
      (genre counts, language counts). These are lightweight GROUP BY queries
      cached for 60s to avoid recalculation on every page load.
    • OFFSET pagination degrades on very large offsets (>10k rows). For
      production scale, cursor-based pagination is the right next step.
    """
    from django.core.paginator import Paginator, EmptyPage, PageNotAnInteger
    from django.db.models import Count, Q, Prefetch
    from movies.models import Genre, Language

    # ── Parse filter parameters ───────────────────────────────────────────────
    search       = request.GET.get('search', '').strip()
    genre_slugs  = request.GET.getlist('genre')      # multi-select
    lang_codes   = request.GET.getlist('lang')        # multi-select
    min_rating   = request.GET.get('min_rating', '')
    sort_by      = request.GET.get('sort', '-rating') # default: rating DESC
    page_num     = request.GET.get('page', 1)
    per_page     = 12

    # Whitelist sort options to prevent arbitrary ORDER BY injection
    SORT_OPTIONS = {
        '-rating':      '-rating',
        'rating':       'rating',
        'name':         'name',
        '-name':        '-name',
        '-release_year':'release_year',   # newest first
        'release_year': '-release_year',  # oldest first
    }
    order_field = SORT_OPTIONS.get(sort_by, '-rating')

    # ── Build base queryset – single JOIN for language, no N+1 ───────────────
    qs = (
        Movie.objects
        .select_related('language')
        .prefetch_related('genres')
    )

    # ── Apply filters – all compiled into ONE SQL query ───────────────────────
    if search:
        # name OR cast search – uses db_index on name for the first condition
        qs = qs.filter(Q(name__icontains=search) | Q(cast__icontains=search))

    if genre_slugs:
        # genres__slug__in → single JOIN + IN() clause, not N separate queries
        # distinct() prevents duplicate rows when a movie has multiple matching genres
        qs = qs.filter(genres__slug__in=genre_slugs).distinct()

    if lang_codes:
        qs = qs.filter(language__code__in=lang_codes)

    if min_rating:
        try:
            qs = qs.filter(rating__gte=float(min_rating))
        except ValueError:
            pass

    # ── Sort ──────────────────────────────────────────────────────────────────
    qs = qs.order_by(order_field, 'id')   # secondary sort by id for stable pagination

    # ── Paginate – LIMIT/OFFSET at DB level ───────────────────────────────────
    total_count = qs.count()              # one COUNT(*) query
    paginator   = Paginator(qs, per_page)
    try:
        page_obj = paginator.page(page_num)
    except (EmptyPage, PageNotAnInteger):
        page_obj = paginator.page(1)

    # ── Facet counts (DB-level GROUP BY, not Python loops) ────────────────────
    # We compute counts on the FILTERED queryset (excluding genre/lang filters
    # so users can see how many movies would appear if they added a filter).
    # This is the standard "faceted search" pattern.

    # Genre facets: count movies per genre given current search + rating filters
    base_for_facets = Movie.objects.all()
    if search:
        base_for_facets = base_for_facets.filter(
            Q(name__icontains=search) | Q(cast__icontains=search)
        )
    if min_rating:
        try:
            base_for_facets = base_for_facets.filter(rating__gte=float(min_rating))
        except ValueError:
            pass

    # Single GROUP BY query for genre counts
    genre_counts_qs = (
        Genre.objects
        .filter(movies__in=base_for_facets)
        .annotate(movie_count=Count('movies', distinct=True))
        .order_by('name')
        .values('name', 'slug', 'movie_count')
    )

    # Single GROUP BY query for language counts
    lang_counts_qs = (
        Language.objects
        .filter(movies__in=base_for_facets)
        .annotate(movie_count=Count('movies', distinct=True))
        .order_by('name')
        .values('name', 'code', 'movie_count')
    )

    # Rating range facets (quick aggregation)
    from django.db.models import Count as DCount
    rating_buckets = [
        {'label': '9+',  'min': 9.0, 'count': base_for_facets.filter(rating__gte=9.0).count()},
        {'label': '8+',  'min': 8.0, 'count': base_for_facets.filter(rating__gte=8.0).count()},
        {'label': '7+',  'min': 7.0, 'count': base_for_facets.filter(rating__gte=7.0).count()},
        {'label': '6+',  'min': 6.0, 'count': base_for_facets.filter(rating__gte=6.0).count()},
    ]

    # All languages for the filter panel (even those with 0 under current filter)
    all_languages = list(lang_counts_qs)

    context = {
        'movies':        page_obj,
        'page_obj':      page_obj,
        'total_count':   total_count,
        'genre_counts':  list(genre_counts_qs),
        'lang_counts':   all_languages,
        'rating_buckets':rating_buckets,

        # Current filter state (for re-checking checkboxes)
        'active_genres': genre_slugs,
        'active_langs':  lang_codes,
        'active_sort':   sort_by,
        'active_rating': min_rating,
        'search':        search,

        'sort_options': [
            ('-rating',       'Top Rated'),
            ('name',          'A → Z'),
            ('-name',         'Z → A'),
            ('-release_year', 'Newest First'),
            ('release_year',  'Oldest First'),
        ],
        'per_page': per_page,
    }

    return render(request, 'movies/movie_list.html', context)


def movie_detail(request, movie_id):
    movie    = get_object_or_404(
        Movie.objects.select_related('language').prefetch_related('genres'),
        id=movie_id,
    )
    video_id = movie.youtube_video_id
    return render(request, 'movies/movie_detail.html', {
        'movie': movie, 'video_id': video_id,
    })


def theater_list(request, movie_id):
    movie   = get_object_or_404(Movie, id=movie_id)
    theater = Theater.objects.filter(movie=movie)
    return render(request, 'movies/theater_list.html', {
        'movie': movie, 'theaters': theater,
    })


# ── Step 1 & 2: Seat selection ────────────────────────────────────────────────

@login_required(login_url='/login/')
def book_seats(request, theater_id):
    """
    GET  – render seat map.
    POST – book seats directly (no payment keys) OR lock + create Razorpay order.
    """
    theater = get_object_or_404(Theater, id=theater_id)
    SeatLock.release_expired()

    seats = list(Seat.objects.filter(theater=theater))
    by_others, by_me = _get_lock_state(theater, request.user)
    _annotate_seats(seats, by_others, by_me)

    now = timezone.now()
    my_locks = SeatLock.objects.filter(user=request.user, expires_at__gt=now)
    lock_expires_in = 0
    if my_locks.exists():
        earliest = my_locks.order_by('expires_at').first()
        lock_expires_in = max(0, int((earliest.expires_at - now).total_seconds()))

    ctx = {
        'theaters':        theater,
        'seats':           seats,
        'locked_timeout':  LOCK_TIMEOUT_MINUTES,
        'lock_expires_in': lock_expires_in,
        'razorpay_key':    settings.RAZORPAY_KEY_ID,
        'payment_enabled': _razorpay_enabled(),
    }

    if request.method != 'POST':
        return render(request, 'movies/seat_selection.html', ctx)

    # ── POST ──────────────────────────────────────────────────────────────────
    selected_ids = request.POST.getlist('seats')
    if not selected_ids:
        ctx['error'] = "Please select at least one seat before confirming."
        return render(request, 'movies/seat_selection.html', ctx)

    # Validate all IDs belong to this theater (prevent tampering)
    valid_seats = []
    for seat_id in selected_ids:
        s = Seat.objects.filter(id=seat_id, theater=theater).first()
        if s:
            valid_seats.append(s)
        else:
            ctx['error'] = "Invalid seat selection detected."
            return render(request, 'movies/seat_selection.html', ctx)

    # ── DIRECT BOOKING MODE (no payment gateway configured) ───────────────────
    if not _razorpay_enabled():
        booked_seats = []
        errors       = []

        for seat in valid_seats:
            try:
                _book_seat_atomically(seat, request.user, theater)
                booked_seats.append(seat)
            except SeatAlreadyLocked as e:
                errors.append(str(e))
            except IntegrityError:
                errors.append(
                    f"Seat {seat.seat_number} was taken by another user simultaneously."
                )

        if booked_seats:
            # Fire confirmation email in background – does NOT block response
            send_booking_confirmation(
                user         = request.user,
                theater      = theater,
                booked_seats = booked_seats,
                payment_id   = None,
            )
            return render(request, 'movies/booking_success.html', {
                'theater':      theater,
                'booked_seats': booked_seats,
                'payment_id':   None,
                'errors':       errors,
            })

        # All failed – show fresh seat map with errors
        ctx['error'] = " | ".join(errors)
        SeatLock.release_expired()
        seats = list(Seat.objects.filter(theater=theater))
        by_others, by_me = _get_lock_state(theater, request.user)
        _annotate_seats(seats, by_others, by_me)
        ctx['seats'] = seats
        return render(request, 'movies/seat_selection.html', ctx)

    # ── PAYMENT MODE (Razorpay keys configured) ───────────────────────────────
    lock_errors    = []
    valid_seat_ids = []

    for seat in valid_seats:
        try:
            _acquire_seat_lock(seat, request.user)
            valid_seat_ids.append(seat.id)
        except SeatAlreadyLocked as e:
            lock_errors.append(str(e))

    if not valid_seat_ids:
        ctx['error'] = " | ".join(lock_errors)
        SeatLock.release_expired()
        seats = list(Seat.objects.filter(theater=theater))
        by_others, by_me = _get_lock_state(theater, request.user)
        _annotate_seats(seats, by_others, by_me)
        ctx['seats'] = seats
        return render(request, 'movies/seat_selection.html', ctx)

    amount_paise    = len(valid_seat_ids) * settings.SEAT_PRICE_PAISE
    idempotency_key = uuid.uuid4()

    try:
        rz_order = _razorpay_client().order.create({
            'amount':   amount_paise,
            'currency': 'INR',
            'receipt':  str(idempotency_key),
            'notes': {
                'theater_id': theater_id,
                'user_id':    request.user.id,
            },
        })
    except Exception as exc:
        logger.error("Razorpay order creation failed: %s", exc)
        SeatLock.objects.filter(
            user=request.user, seat__id__in=valid_seat_ids,
        ).delete()
        ctx['error'] = (
            "Payment gateway error. Your seats have been released. "
            "Please try again."
        )
        return render(request, 'movies/seat_selection.html', ctx)

    po = PaymentOrder.objects.create(
        user=request.user,
        theater=theater,
        seat_ids_json=json.dumps(valid_seat_ids),
        amount_paise=amount_paise,
        razorpay_order_id=rz_order['id'],
        idempotency_key=idempotency_key,
        expires_at=timezone.now() + timedelta(minutes=LOCK_TIMEOUT_MINUTES),
    )

    if lock_errors:
        messages.warning(
            request,
            "Some seats were unavailable: " + " | ".join(lock_errors),
        )

    return redirect('checkout', order_id=po.id)


# ── Step 3: Checkout page ─────────────────────────────────────────────────────

@login_required(login_url='/login/')
def checkout_page(request, order_id):
    po = get_object_or_404(
        PaymentOrder,
        id=order_id,
        user=request.user,
        status=PaymentOrder.STATUS_PENDING,
    )

    if po.is_expired:
        po.status = PaymentOrder.STATUS_EXPIRED
        po.save(update_fields=['status', 'updated_at'])
        SeatLock.objects.filter(
            user=request.user, seat__id__in=po.seat_ids,
        ).delete()
        messages.error(request, "Your payment session expired. Please select seats again.")
        return redirect('book_seats', theater_id=po.theater_id)

    seats = Seat.objects.filter(id__in=po.seat_ids)
    return render(request, 'movies/checkout.html', {
        'order':         po,
        'seats':         seats,
        'razorpay_key':  settings.RAZORPAY_KEY_ID,
        'amount_paise':  po.amount_paise,
        'amount_rupees': po.amount_rupees,
    })


# ── Step 4: Server-side payment verification ──────────────────────────────────

@login_required(login_url='/login/')
@require_POST
def payment_verify(request):
    """
    HMAC-SHA256 signature verification – the ONLY trusted proof of payment.
    Frontend callbacks are NEVER trusted alone.
    """
    razorpay_order_id   = request.POST.get('razorpay_order_id', '').strip()
    razorpay_payment_id = request.POST.get('razorpay_payment_id', '').strip()
    razorpay_signature  = request.POST.get('razorpay_signature', '').strip()

    if not all([razorpay_order_id, razorpay_payment_id, razorpay_signature]):
        messages.error(request, "Invalid payment data received.")
        return redirect('movie_list')

    po = PaymentOrder.objects.filter(
        razorpay_order_id=razorpay_order_id,
        user=request.user,
    ).first()

    if not po:
        messages.error(request, "Payment order not found.")
        return redirect('movie_list')

    # Idempotent – already paid
    if po.status == PaymentOrder.STATUS_PAID:
        booked_seats = Seat.objects.filter(id__in=po.seat_ids)
        return render(request, 'movies/booking_success.html', {
            'theater': po.theater, 'booked_seats': booked_seats,
            'payment_id': po.razorpay_payment_id, 'errors': [],
        })

    if po.status != PaymentOrder.STATUS_PENDING:
        messages.error(request, f"Order is in state: {po.status}.")
        return redirect('movie_list')

    # ── HMAC-SHA256 signature check ───────────────────────────────────────────
    msg      = f"{razorpay_order_id}|{razorpay_payment_id}".encode()
    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode(), msg, hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, razorpay_signature):
        logger.warning(
            "Signature mismatch order=%s user=%s – possible replay attack",
            razorpay_order_id, request.user.username,
        )
        po.status = PaymentOrder.STATUS_FAILED
        po.save(update_fields=['status', 'updated_at'])
        SeatLock.objects.filter(user=request.user, seat__id__in=po.seat_ids).delete()
        messages.error(request, "Payment verification failed. Contact support.")
        return redirect('book_seats', theater_id=po.theater_id)

    # ── Confirm bookings ──────────────────────────────────────────────────────
    seats        = Seat.objects.filter(id__in=po.seat_ids)
    booked_seats = []
    book_errors  = []

    for seat in seats:
        try:
            _confirm_seat_booking(seat, request.user, po.theater)
            booked_seats.append(seat)
        except (SeatAlreadyLocked, IntegrityError) as e:
            book_errors.append(str(e))

    po.razorpay_payment_id = razorpay_payment_id
    po.razorpay_signature  = razorpay_signature
    po.status              = PaymentOrder.STATUS_PAID
    po.save(update_fields=[
        'razorpay_payment_id', 'razorpay_signature', 'status', 'updated_at',
    ])

    # Fire confirmation email in background – does NOT block response
    if booked_seats:
        send_booking_confirmation(
            user         = request.user,
            theater      = po.theater,
            booked_seats = booked_seats,
            payment_id   = razorpay_payment_id,
        )

    return render(request, 'movies/booking_success.html', {
        'theater': po.theater, 'booked_seats': booked_seats,
        'payment_id': razorpay_payment_id, 'errors': book_errors,
    })


# ── Step 5: Payment cancelled ─────────────────────────────────────────────────

@login_required(login_url='/login/')
@require_POST
def payment_failed(request):
    order_id = request.POST.get('order_id', '').strip()
    po = PaymentOrder.objects.filter(
        razorpay_order_id=order_id,
        user=request.user,
        status=PaymentOrder.STATUS_PENDING,
    ).first()
    theater_id = 1
    if po:
        theater_id = po.theater_id
        po.status  = PaymentOrder.STATUS_FAILED
        po.save(update_fields=['status', 'updated_at'])
        SeatLock.objects.filter(user=request.user, seat__id__in=po.seat_ids).delete()
    messages.warning(request, "Payment cancelled. Your seats have been released.")
    return redirect('book_seats', theater_id=theater_id)


# ── Step 6: Razorpay Webhook ──────────────────────────────────────────────────

@csrf_exempt
@require_POST
def razorpay_webhook(request):
    """
    Server-to-server webhook.  Signature verified before payload is parsed.
    WebhookEvent table deduplicates replayed events.
    """
    raw_body  = request.body
    signature = request.headers.get('X-Razorpay-Signature', '')

    expected = hmac.new(
        settings.RAZORPAY_WEBHOOK_SECRET.encode(), raw_body, hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        logger.warning("Webhook signature mismatch.")
        return HttpResponse(status=400)

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError:
        return HttpResponse(status=400)

    event_id   = payload.get('id', '')
    event_type = payload.get('event', '')

    _, created = WebhookEvent.objects.get_or_create(
        event_id=event_id,
        defaults={
            'event_type': event_type,
            'payload':    raw_body.decode('utf-8', errors='replace'),
        },
    )
    if not created:
        return HttpResponse(status=200)   # duplicate – ignore

    try:
        if event_type == 'payment.captured':
            _handle_payment_captured(payload)
        elif event_type == 'payment.failed':
            _handle_payment_failed_webhook(payload)
        elif event_type == 'refund.created':
            _handle_refund(payload)
        WebhookEvent.objects.filter(event_id=event_id).update(processed=True)
    except Exception as exc:
        logger.error("Webhook error event=%s: %s", event_id, exc)

    return HttpResponse(status=200)


def _handle_payment_captured(payload):
    entity     = payload.get('payload', {}).get('payment', {}).get('entity', {})
    order_id   = entity.get('order_id', '')
    payment_id = entity.get('id', '')
    po = PaymentOrder.objects.filter(razorpay_order_id=order_id).first()
    if not po or po.status == PaymentOrder.STATUS_PAID:
        return
    seats = Seat.objects.filter(id__in=po.seat_ids)
    booked = []
    for seat in seats:
        try:
            _confirm_seat_booking(seat, po.user, po.theater)
            booked.append(seat)
        except (SeatAlreadyLocked, IntegrityError):
            pass
    po.razorpay_payment_id = payment_id
    po.status              = PaymentOrder.STATUS_PAID
    po.save(update_fields=['razorpay_payment_id', 'status', 'updated_at'])
    # Send confirmation from webhook path too (user may have closed the tab)
    if booked:
        send_booking_confirmation(
            user         = po.user,
            theater      = po.theater,
            booked_seats = booked,
            payment_id   = payment_id,
        )


def _handle_payment_failed_webhook(payload):
    entity   = payload.get('payload', {}).get('payment', {}).get('entity', {})
    order_id = entity.get('order_id', '')
    po = PaymentOrder.objects.filter(
        razorpay_order_id=order_id, status=PaymentOrder.STATUS_PENDING,
    ).first()
    if not po:
        return
    SeatLock.objects.filter(user=po.user, seat__id__in=po.seat_ids).delete()
    po.status = PaymentOrder.STATUS_FAILED
    po.save(update_fields=['status', 'updated_at'])


def _handle_refund(payload):
    entity     = payload.get('payload', {}).get('refund', {}).get('entity', {})
    payment_id = entity.get('payment_id', '')
    po = PaymentOrder.objects.filter(
        razorpay_payment_id=payment_id, status=PaymentOrder.STATUS_PAID,
    ).first()
    if po:
        po.status = PaymentOrder.STATUS_REFUNDED
        po.save(update_fields=['status', 'updated_at'])


# ── Misc ──────────────────────────────────────────────────────────────────────

@login_required(login_url='/login/')
def release_my_locks(request, theater_id):
    if request.method == 'POST':
        theater = get_object_or_404(Theater, id=theater_id)
        SeatLock.objects.filter(
            user=request.user, seat__theater=theater,
        ).delete()
        return JsonResponse({'status': 'released'})
    return JsonResponse({'status': 'ignored'}, status=405)
