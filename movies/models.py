from django.db import models
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.utils import timezone
import re

# How long a temporary seat lock lasts before auto-expiry
LOCK_TIMEOUT_MINUTES = 2


def validate_youtube_url(value):
    """
    Server-side validator that only accepts well-formed YouTube watch or
    short URLs.  Rejects anything that looks like an injection attempt or
    points to an untrusted host.
    """
    if not value:
        return  # blank is fine – trailer is optional

    # Only allow https to prevent javascript: / data: schemes
    pattern = re.compile(
        r'^https://(?:www\.)?(?:youtube\.com/watch\?v=|youtu\.be/)'
        r'([\w-]{11})'          # exactly 11-char video ID
        r'(?:[&?][\w=&%+-]*)?$' # optional extra query params
    )
    if not pattern.match(value):
        raise ValidationError(
            "Enter a valid YouTube URL "
            "(e.g. https://www.youtube.com/watch?v=XXXXXXXXXXX)."
        )


def extract_youtube_id(url):
    """Return the 11-character video ID from a YouTube URL, or None."""
    if not url:
        return None
    pattern = re.compile(
        r'(?:youtube\.com/watch\?v=|youtu\.be/)([\w-]{11})'
    )
    match = pattern.search(url)
    return match.group(1) if match else None


class Genre(models.Model):
    """
    Normalized genre table.

    Query optimization rationale
    ----------------------------
    Storing genres as a separate table with a ManyToMany relationship allows:
    • Exact-match lookups via the join table index (no LIKE scans)
    • COUNT aggregation per genre without loading any movie rows
    • Multi-select filters use a single IN() clause on the join table
    Trade-off: slightly more complex queries vs. a comma-separated TextField,
    but the join table is tiny (O(genres × movies)) and B-tree indexed.
    """
    name = models.CharField(max_length=100, unique=True, db_index=True)
    slug = models.SlugField(max_length=100, unique=True, db_index=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Language(models.Model):
    """
    Normalized language table – same rationale as Genre.
    """
    name = models.CharField(max_length=100, unique=True, db_index=True)
    code = models.CharField(max_length=10, unique=True, db_index=True,
                            help_text='ISO 639-1 code, e.g. en, hi, ta')

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Movie(models.Model):
    name        = models.CharField(max_length=255, db_index=True)
    image       = models.ImageField(upload_to="movies/")
    rating      = models.DecimalField(max_digits=3, decimal_places=1, db_index=True)
    cast        = models.TextField()
    description = models.TextField(blank=True, null=True)
    # Genre & language – normalized FK/M2M for efficient GROUP BY aggregation
    genres      = models.ManyToManyField(Genre,   blank=True, related_name='movies')
    language    = models.ForeignKey(
        Language, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='movies',
        db_index=True,
    )
    release_year = models.PositiveSmallIntegerField(
        null=True, blank=True, db_index=True,
        help_text='e.g. 2024'
    )
    # Trailer URL is optional; validated server-side before storage
    trailer_url = models.URLField(
        max_length=200,
        blank=True,
        null=True,
        validators=[validate_youtube_url],
        help_text="Paste a full YouTube URL, e.g. https://www.youtube.com/watch?v=XXXXXXXXXXX",
    )

    class Meta:
        # Composite index for sorting by rating DESC + name ASC (common listing query)
        indexes = [
            models.Index(fields=['-rating', 'name'], name='movie_rating_name_idx'),
            models.Index(fields=['language', 'rating'], name='movie_lang_rating_idx'),
            models.Index(fields=['release_year'],       name='movie_year_idx'),
        ]

    def __str__(self):
        return self.name

    @property
    def youtube_video_id(self):
        """Safe, pre-validated video ID used in templates (never raw URL)."""
        return extract_youtube_id(self.trailer_url)

    @property
    def genre_list(self):
        return list(self.genres.values_list('name', flat=True))

class Theater(models.Model):
    name = models.CharField(max_length=255)
    movie = models.ForeignKey(Movie,on_delete=models.CASCADE,related_name='theaters')
    time= models.DateTimeField()

    def __str__(self):
        return f'{self.name} - {self.movie.name} at {self.time}'

class Seat(models.Model):
    theater     = models.ForeignKey(Theater, on_delete=models.CASCADE, related_name='seats')
    seat_number = models.CharField(max_length=10)
    is_booked   = models.BooleanField(default=False)

    def __str__(self):
        return f'{self.seat_number} in {self.theater.name}'


class SeatLock(models.Model):
    """
    Temporary 2-minute hold placed on a seat while a user is in the checkout
    flow.

    Concurrency model (Strong Consistency via Row-Level Locking)
    ------------------------------------------------------------
    Acquiring a lock uses SELECT FOR UPDATE (row-level DB lock) wrapped in an
    atomic transaction, so two simultaneous requests for the same seat are
    serialised at the database layer.  The second request sees the lock
    already held by the first and raises SeatAlreadyLocked without writing
    anything.  This prevents race conditions even when multiple Django worker
    processes handle requests in parallel.

    The unique_together constraint on (seat, user) is a belt-and-suspenders
    guard: an IntegrityError fires if two rows somehow slip past the
    application-level check.

    Edge cases handled
    ------------------
    • User closes the app / network drop  → lock expires after 2 min via
      release_expired() called at the top of book_seats view on every page
      load (no cron/celery required for basic coverage).
    • Multiple devices for same user      → each lock is per-seat-per-user;
      a second device trying the same seat gets SeatAlreadyLocked.
    • Payment timeout                     → lock expires; seat freed
      automatically.
    """
    seat       = models.ForeignKey(Seat, on_delete=models.CASCADE, related_name='locks')
    user       = models.ForeignKey(User, on_delete=models.CASCADE, related_name='seat_locks')
    locked_at  = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        # One active lock per seat per user
        unique_together = [('seat', 'user')]

    def __str__(self):
        return f'Lock: {self.seat} by {self.user} until {self.expires_at}'

    @property
    def is_expired(self):
        return timezone.now() >= self.expires_at

    @classmethod
    def release_expired(cls):
        """Delete all locks whose expiry time has passed (background cleanup)."""
        cls.objects.filter(expires_at__lte=timezone.now()).delete()


class Booking(models.Model):
    user      = models.ForeignKey(User, on_delete=models.CASCADE)
    seat      = models.OneToOneField(Seat, on_delete=models.CASCADE)
    movie     = models.ForeignKey(Movie, on_delete=models.CASCADE)
    theater   = models.ForeignKey(Theater, on_delete=models.CASCADE)
    booked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Composite indexes for analytics queries – avoid full-table scans
        # on large datasets (50k+ bookings)
        indexes = [
            models.Index(fields=['booked_at'],          name='booking_booked_at_idx'),
            models.Index(fields=['movie', 'booked_at'],  name='booking_movie_date_idx'),
            models.Index(fields=['theater', 'booked_at'],name='booking_theater_date_idx'),
            models.Index(fields=['user', 'booked_at'],   name='booking_user_date_idx'),
        ]

    def __str__(self):
        return f'Booking by {self.user.username} for {self.seat.seat_number} at {self.theater.name}'


# ── Payment models ────────────────────────────────────────────────────────────

class PaymentOrder(models.Model):
    """
    One PaymentOrder is created server-side for each checkout attempt.

    Payment lifecycle
    -----------------
    PENDING  → order created in Razorpay, user on checkout page
    PAID     → Razorpay payment_id received AND server-side signature verified
    FAILED   → payment failed / user cancelled on Razorpay checkout
    EXPIRED  → seat lock timed out before payment completed
    REFUNDED → payment was reversed after being PAID

    Idempotency
    -----------
    razorpay_order_id is the Razorpay-assigned order ID and is globally unique.
    idempotency_key  is a UUID we generate; stored to deduplicate webhook events
    (see WebhookEvent).

    Fraud / replay-attack prevention
    ---------------------------------
    • The amount stored here is the source of truth.  The frontend never sends
      an amount – the server always reads it from this row.
    • Signature verification uses HMAC-SHA256 over
      (razorpay_order_id + "|" + razorpay_payment_id) with the secret key.
      A forged or replayed callback without the correct signature is rejected.
    • A PAID order cannot be paid again (idempotent status transition).
    """

    STATUS_PENDING  = 'pending'
    STATUS_PAID     = 'paid'
    STATUS_FAILED   = 'failed'
    STATUS_EXPIRED  = 'expired'
    STATUS_REFUNDED = 'refunded'

    STATUS_CHOICES = [
        (STATUS_PENDING,  'Pending'),
        (STATUS_PAID,     'Paid'),
        (STATUS_FAILED,   'Failed'),
        (STATUS_EXPIRED,  'Expired'),
        (STATUS_REFUNDED, 'Refunded'),
    ]

    user              = models.ForeignKey(User, on_delete=models.CASCADE, related_name='payment_orders')
    theater           = models.ForeignKey(Theater, on_delete=models.CASCADE)
    # JSON list of seat IDs being purchased e.g. "[1,2,3]"
    seat_ids_json     = models.TextField()
    amount_paise      = models.PositiveIntegerField(help_text='Total amount in paise (₹1 = 100 paise)')
    # Razorpay order ID – filled after successful Razorpay order creation
    razorpay_order_id = models.CharField(max_length=100, unique=True, db_index=True)
    # Filled after server-side payment verification
    razorpay_payment_id  = models.CharField(max_length=100, blank=True)
    razorpay_signature   = models.CharField(max_length=255, blank=True)
    # Client-generated idempotency key (UUID) – used to deduplicate webhooks
    idempotency_key   = models.UUIDField(unique=True, db_index=True)
    status            = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    created_at        = models.DateTimeField(auto_now_add=True)
    updated_at        = models.DateTimeField(auto_now=True)
    # Timeout: if still PENDING after this time, seats are released
    expires_at        = models.DateTimeField()

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Order {self.razorpay_order_id} [{self.status}] by {self.user.username}'

    @property
    def is_expired(self):
        return self.status == self.STATUS_PENDING and timezone.now() > self.expires_at

    @property
    def seat_ids(self):
        import json
        return json.loads(self.seat_ids_json)

    @property
    def amount_rupees(self):
        return self.amount_paise / 100


class WebhookEvent(models.Model):
    """
    Stores every incoming Razorpay webhook payload for idempotency.
    """
    event_id   = models.CharField(max_length=100, unique=True, db_index=True)
    event_type = models.CharField(max_length=100)
    payload    = models.TextField()
    received_at= models.DateTimeField(auto_now_add=True)
    processed  = models.BooleanField(default=False)

    def __str__(self):
        return f'WebhookEvent {self.event_id} [{self.event_type}] processed={self.processed}'


# ── Email tracking model ──────────────────────────────────────────────────────

class EmailLog(models.Model):
    """
    Audit log for every confirmation email attempt.

    Design decisions
    ----------------
    • Stored separately from Booking so the email system can be monitored
      independently of the booking system.
    • retry_count tracks how many send attempts have been made so the
      background queue knows when to give up (MAX_RETRIES).
    • No email body is stored — only metadata — so sensitive booking data
      (seat numbers, payment IDs) is not duplicated in the log table.
    • next_retry_at enables exponential back-off without a Celery broker.
    """
    STATUS_PENDING = 'pending'
    STATUS_SENT    = 'sent'
    STATUS_FAILED  = 'failed'
    STATUS_RETRYING= 'retrying'

    STATUS_CHOICES = [
        (STATUS_PENDING,  'Pending'),
        (STATUS_SENT,     'Sent'),
        (STATUS_FAILED,   'Failed (max retries)'),
        (STATUS_RETRYING, 'Retrying'),
    ]

    booking       = models.ForeignKey(
        'Booking', on_delete=models.CASCADE,
        related_name='email_logs', null=True, blank=True,
    )
    recipient     = models.EmailField()           # stored for retry – NOT shown in UI
    subject       = models.CharField(max_length=255)
    status        = models.CharField(max_length=20, choices=STATUS_CHOICES,
                                     default=STATUS_PENDING, db_index=True)
    retry_count   = models.PositiveSmallIntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)  # exception text for debugging
    created_at    = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at       = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes  = [
            models.Index(fields=['status', 'next_retry_at'],
                         name='emaillog_status_retry_idx'),
        ]

    def __str__(self):
        return f'EmailLog [{self.status}] to ****@{self.recipient.split("@")[-1]} at {self.created_at}'