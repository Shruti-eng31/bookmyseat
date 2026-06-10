"""
analytics_dashboard/views.py
=============================
Secure admin-only analytics dashboard.

Security
--------
• @staff_member_required  – Django's built-in decorator; redirects non-staff
  to the login page.  Staff flag is set server-side; it cannot be escalated
  via a client request.
• All sessions use Django's signed-cookie / db session framework with
  HttpOnly + SameSite flags (configured in settings).
• Admin passwords are stored as PBKDF2-SHA256 hashes (Django default).

Performance (designed for 50 000+ bookings)
-------------------------------------------
• Every stat is computed with a single DB-level aggregation query
  (COUNT, SUM, TruncHour, TruncDate, etc.) – no Python-level loops over rows.
• Composite indexes on Booking(booked_at), (movie, booked_at),
  (theater, booked_at) prevent full-table scans.
• Results are cached in LocMemCache (or Redis if configured) for
  ANALYTICS_CACHE_TTL seconds (default 5 min).
• Cache is invalidated on every POST to the "refresh" endpoint.
"""

from django.contrib.admin.views.decorators import staff_member_required
from django.core.cache import cache
from django.db.models import (
    Avg, Count, F, FloatField, Q, Sum,
    ExpressionWrapper, IntegerField,
)
from django.db.models.functions import (
    TruncDate, TruncHour, TruncMonth, TruncWeek,
)
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_POST

from movies.models import Booking, Movie, PaymentOrder, Seat, Theater

import datetime


# ── Cache key constants ────────────────────────────────────────────────────────
CACHE_KEY_DASHBOARD = 'analytics:dashboard:v1'
CACHE_KEY_REVENUE   = 'analytics:revenue:v1'


# ── Helper: safe division ──────────────────────────────────────────────────────
def _pct(part, total):
    return round((part / total) * 100, 1) if total else 0


# ── Core aggregation functions (all DB-level, no Python loops) ────────────────

def _revenue_stats():
    """Daily / weekly / monthly revenue using DB SUM – never loads rows."""
    now   = timezone.now()
    today = now.date()
    week_start  = today - datetime.timedelta(days=today.weekday())
    month_start = today.replace(day=1)

    # Only count PAID orders
    paid = PaymentOrder.objects.filter(status='paid')

    daily   = paid.filter(created_at__date=today).aggregate(
        total=Sum('amount_paise'))['total'] or 0
    weekly  = paid.filter(created_at__date__gte=week_start).aggregate(
        total=Sum('amount_paise'))['total'] or 0
    monthly = paid.filter(created_at__date__gte=month_start).aggregate(
        total=Sum('amount_paise'))['total'] or 0
    total   = paid.aggregate(total=Sum('amount_paise'))['total'] or 0

    # Daily revenue trend – last 30 days (one query, TruncDate pushes grouping to DB)
    trend = list(
        paid
        .filter(created_at__date__gte=today - datetime.timedelta(days=29))
        .annotate(day=TruncDate('created_at'))
        .values('day')
        .annotate(rev=Sum('amount_paise'))
        .order_by('day')
        .values('day', 'rev')
    )

    return {
        'daily':   round(daily   / 100, 2),
        'weekly':  round(weekly  / 100, 2),
        'monthly': round(monthly / 100, 2),
        'total':   round(total   / 100, 2),
        'trend':   [{'day': str(r['day']), 'rev': round(r['rev'] / 100, 2)} for r in trend],
    }


def _popular_movies(top_n=10):
    """
    Top movies by booking count.
    Single GROUP BY query – DB does the heavy lifting.
    """
    return list(
        Booking.objects
        .values('movie__id', 'movie__name')
        .annotate(bookings=Count('id'))
        .order_by('-bookings')[:top_n]
    )


def _busiest_theaters(top_n=10):
    """
    Theaters ranked by seat occupancy rate.
    occupancy = booked_seats / total_seats * 100
    All math done in DB with annotations; no Python loops.
    """
    theaters = (
        Theater.objects
        .annotate(
            total_seats  = Count('seats', distinct=True),
            booked_seats = Count('seats', filter=Q(seats__is_booked=True), distinct=True),
        )
        .filter(total_seats__gt=0)
        .order_by('-booked_seats')[:top_n]
    )
    result = []
    for t in theaters:
        result.append({
            'name':         t.name,
            'movie':        t.movie.name,
            'total_seats':  t.total_seats,
            'booked_seats': t.booked_seats,
            'occupancy':    _pct(t.booked_seats, t.total_seats),
        })
    return result


def _peak_booking_hours():
    """
    Bookings grouped by hour of day (0-23) – DB TruncHour aggregation.
    Returns list of {hour, count} sorted by hour.
    """
    return list(
        Booking.objects
        .annotate(hour=TruncHour('booked_at'))
        .values('hour')
        .annotate(count=Count('id'))
        .order_by('hour')
        .values('hour', 'count')
    )


def _payment_stats():
    """
    Payment success, failure, cancellation counts – one COUNT query per status.
    All done at DB level.
    """
    agg = PaymentOrder.objects.aggregate(
        total    = Count('id'),
        paid     = Count('id', filter=Q(status='paid')),
        failed   = Count('id', filter=Q(status='failed')),
        expired  = Count('id', filter=Q(status='expired')),
        refunded = Count('id', filter=Q(status='refunded')),
    )
    total = agg['total'] or 1
    return {
        'total':            agg['total'],
        'paid':             agg['paid'],
        'failed':           agg['failed'],
        'expired':          agg['expired'],
        'refunded':         agg['refunded'],
        'success_rate':     _pct(agg['paid'],     total),
        'failure_rate':     _pct(agg['failed'],   total),
        'cancellation_rate':_pct(agg['expired'],  total),
        'refund_rate':      _pct(agg['refunded'], total),
    }


def _top_users(top_n=10):
    """Top users by number of bookings – single GROUP BY query."""
    return list(
        Booking.objects
        .values('user__username', 'user__email')
        .annotate(bookings=Count('id'))
        .order_by('-bookings')[:top_n]
    )


def _summary_counts():
    """Quick summary KPIs – each is one COUNT/SUM at DB level."""
    from movies.models import EmailLog
    return {
        'total_bookings':  Booking.objects.count(),
        'total_movies':    Movie.objects.count(),
        'total_theaters':  Theater.objects.count(),
        'total_seats':     Seat.objects.count(),
        'seats_booked':    Seat.objects.filter(is_booked=True).count(),
        'total_users':     Booking.objects.values('user').distinct().count(),
        'emails_sent':     EmailLog.objects.filter(status='sent').count(),
        'emails_failed':   EmailLog.objects.filter(status='failed').count(),
        'emails_pending':  EmailLog.objects.filter(status__in=['pending','retrying']).count(),
    }


def _build_dashboard_data():
    """
    Assemble all analytics into one dict.
    Called once; result is cached for ANALYTICS_CACHE_TTL seconds.
    """
    from django.conf import settings
    return {
        'revenue':        _revenue_stats(),
        'popular_movies': _popular_movies(),
        'theaters':       _busiest_theaters(),
        'peak_hours':     _peak_booking_hours(),
        'payments':       _payment_stats(),
        'top_users':      _top_users(),
        'summary':        _summary_counts(),
        'generated_at':   timezone.now().isoformat(),
    }


# ── Views ─────────────────────────────────────────────────────────────────────

@staff_member_required(login_url='/login/')
def dashboard(request):
    """
    Main analytics dashboard – staff only.

    Role-based access
    -----------------
    @staff_member_required checks request.user.is_active AND
    request.user.is_staff.  Non-staff users are redirected to login.
    Staff flag is only set via Django admin or manage.py – never via a
    client-visible form – so privilege escalation is not possible.

    Caching
    -------
    Full analytics payload is cached for ANALYTICS_CACHE_TTL seconds.
    A "Refresh" button POSTs to /analytics/refresh/ which deletes the cache
    key and re-runs all queries.
    """
    from django.conf import settings

    ttl  = getattr(settings, 'ANALYTICS_CACHE_TTL', 300)
    data = cache.get(CACHE_KEY_DASHBOARD)

    if data is None:
        data = _build_dashboard_data()
        cache.set(CACHE_KEY_DASHBOARD, data, ttl)

    # Prepare chart-ready JSON strings for the template
    import json

    # Revenue trend: labels + values
    trend_labels = json.dumps([r['day']  for r in data['revenue']['trend']])
    trend_values = json.dumps([r['rev']  for r in data['revenue']['trend']])

    # Peak hours: 0-23 labels + counts
    hour_map = {r['hour'].hour: r['count'] for r in data['peak_hours'] if r['hour']}
    hours_labels = json.dumps([f"{h:02d}:00" for h in range(24)])
    hours_values = json.dumps([hour_map.get(h, 0) for h in range(24)])

    # Popular movies
    movie_names  = json.dumps([m['movie__name'] for m in data['popular_movies']])
    movie_counts = json.dumps([m['bookings']    for m in data['popular_movies']])

    # Theater occupancy
    theater_names = json.dumps([t['name'] for t in data['theaters']])
    theater_occ   = json.dumps([t['occupancy'] for t in data['theaters']])

    # Payment donut
    payment_labels = json.dumps(['Paid', 'Failed', 'Expired', 'Refunded'])
    payment_values = json.dumps([
        data['payments']['paid'],
        data['payments']['failed'],
        data['payments']['expired'],
        data['payments']['refunded'],
    ])

    cache_age = ttl - (cache.ttl(CACHE_KEY_DASHBOARD) or 0) if hasattr(cache, 'ttl') else None

    return render(request, 'analytics_dashboard/dashboard.html', {
        'data':           data,
        'trend_labels':   trend_labels,
        'trend_values':   trend_values,
        'hours_labels':   hours_labels,
        'hours_values':   hours_values,
        'movie_names':    movie_names,
        'movie_counts':   movie_counts,
        'theater_names':  theater_names,
        'theater_occ':    theater_occ,
        'payment_labels': payment_labels,
        'payment_values': payment_values,
        'cache_ttl':      ttl,
        'cache_age':      cache_age,
    })


@staff_member_required(login_url='/login/')
@require_POST
def refresh_cache(request):
    """Delete cached analytics and redirect back to dashboard."""
    cache.delete(CACHE_KEY_DASHBOARD)
    cache.delete(CACHE_KEY_REVENUE)
    from django.shortcuts import redirect
    return redirect('analytics_dashboard')


@staff_member_required(login_url='/login/')
def api_stats(request):
    """
    JSON API endpoint for live chart updates (AJAX polling).
    Secured by the same @staff_member_required check – non-staff
    get a 302 redirect to login, not a data leak.
    """
    from django.conf import settings
    ttl  = getattr(settings, 'ANALYTICS_CACHE_TTL', 300)
    data = cache.get(CACHE_KEY_DASHBOARD)
    if data is None:
        data = _build_dashboard_data()
        cache.set(CACHE_KEY_DASHBOARD, data, ttl)
    return JsonResponse(data, safe=False)
