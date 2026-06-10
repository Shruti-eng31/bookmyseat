from django.contrib import admin
from .models import (
    Movie, Theater, Seat, Booking, SeatLock,
    PaymentOrder, WebhookEvent, Genre, Language, EmailLog,
)


@admin.register(Genre)
class GenreAdmin(admin.ModelAdmin):
    list_display  = ['name', 'slug', 'movie_count']
    prepopulated_fields = {'slug': ('name',)}
    search_fields = ['name']

    def movie_count(self, obj):
        return obj.movies.count()
    movie_count.short_description = 'Movies'


@admin.register(Language)
class LanguageAdmin(admin.ModelAdmin):
    list_display  = ['name', 'code', 'movie_count']
    search_fields = ['name', 'code']

    def movie_count(self, obj):
        return obj.movies.count()
    movie_count.short_description = 'Movies'


@admin.register(Movie)
class MovieAdmin(admin.ModelAdmin):
    list_display   = ['name', 'language', 'release_year', 'rating', 'genre_list_display', 'has_trailer']
    list_filter    = ['language', 'release_year', 'genres', 'rating']
    search_fields  = ['name', 'cast']
    filter_horizontal = ['genres']

    def has_trailer(self, obj):
        return bool(obj.trailer_url)
    has_trailer.boolean           = True
    has_trailer.short_description = 'Trailer?'

    def genre_list_display(self, obj):
        return ', '.join(obj.genres.values_list('name', flat=True)) or '—'
    genre_list_display.short_description = 'Genres'


@admin.register(Theater)
class TheaterAdmin(admin.ModelAdmin):
    list_display = ['name', 'movie', 'time']


@admin.register(Seat)
class SeatAdmin(admin.ModelAdmin):
    list_display = ['theater', 'seat_number', 'is_booked']


@admin.register(SeatLock)
class SeatLockAdmin(admin.ModelAdmin):
    list_display  = ['seat', 'user', 'locked_at', 'expires_at', 'is_expired']
    list_filter   = ['expires_at']
    actions       = ['release_selected_locks']

    def is_expired(self, obj):
        return obj.is_expired
    is_expired.boolean           = True
    is_expired.short_description = 'Expired?'

    def release_selected_locks(self, request, queryset):
        queryset.delete()
        self.message_user(request, "Selected locks released.")
    release_selected_locks.short_description = "Release selected seat locks"


@admin.register(PaymentOrder)
class PaymentOrderAdmin(admin.ModelAdmin):
    list_display   = [
        'razorpay_order_id', 'user', 'theater',
        'amount_rupees_display', 'status', 'created_at',
    ]
    list_filter    = ['status', 'created_at']
    search_fields  = ['razorpay_order_id', 'razorpay_payment_id', 'user__username']
    readonly_fields = [
        'razorpay_order_id', 'razorpay_payment_id', 'razorpay_signature',
        'idempotency_key', 'created_at', 'updated_at',
    ]

    def amount_rupees_display(self, obj):
        return f'₹{obj.amount_rupees:.2f}'
    amount_rupees_display.short_description = 'Amount'


@admin.register(WebhookEvent)
class WebhookEventAdmin(admin.ModelAdmin):
    list_display    = ['event_id', 'event_type', 'received_at', 'processed']
    list_filter     = ['event_type', 'processed']
    search_fields   = ['event_id', 'event_type']
    readonly_fields = ['event_id', 'event_type', 'payload', 'received_at']


@admin.register(Booking)
class BookingAdmin(admin.ModelAdmin):
    list_display = ['user', 'seat', 'movie', 'theater', 'booked_at']


@admin.register(EmailLog)
class EmailLogAdmin(admin.ModelAdmin):
    list_display   = [
        'id', 'masked_recipient', 'subject_short', 'status',
        'retry_count', 'created_at', 'sent_at',
    ]
    list_filter    = ['status', 'created_at']
    search_fields  = ['subject']
    readonly_fields= [
        'booking', 'recipient', 'subject', 'status', 'retry_count',
        'next_retry_at', 'error_message', 'created_at', 'sent_at',
    ]
    actions = ['retry_failed_emails']

    # --- display helpers ---
    def masked_recipient(self, obj):
        """Show domain only – never expose full email in admin list."""
        parts = obj.recipient.split('@')
        return f'****@{parts[-1]}' if len(parts) == 2 else '****'
    masked_recipient.short_description = 'Recipient'

    def subject_short(self, obj):
        return obj.subject[:60] + ('…' if len(obj.subject) > 60 else '')
    subject_short.short_description = 'Subject'

    # --- bulk retry action ---
    def retry_failed_emails(self, request, queryset):
        from movies.email_service import send_booking_confirmation
        from django.utils import timezone

        count = 0
        for log in queryset.filter(status=EmailLog.STATUS_FAILED):
            if log.booking:
                b = log.booking
                log.status      = EmailLog.STATUS_PENDING
                log.retry_count = 0
                log.next_retry_at = timezone.now()
                log.save(update_fields=['status', 'retry_count', 'next_retry_at'])
                send_booking_confirmation(
                    user         = b.user,
                    theater      = b.theater,
                    booked_seats = [b.seat],
                    payment_id   = None,
                )
                count += 1
        self.message_user(request, f'{count} email(s) re-queued for retry.')
    retry_failed_emails.short_description = 'Retry selected failed emails'
