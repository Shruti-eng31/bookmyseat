from django.urls import path
from . import views

urlpatterns = [
    path('', views.movie_list, name='movie_list'),
    path('<int:movie_id>/', views.movie_detail, name='movie_detail'),
    path('<int:movie_id>/theaters', views.theater_list, name='theater_list'),

    # Seat selection + lock
    path('theater/<int:theater_id>/seats/book/', views.book_seats, name='book_seats'),
    path('theater/<int:theater_id>/release-locks/', views.release_my_locks, name='release_locks'),

    # Payment flow
    path('checkout/<int:order_id>/', views.checkout_page, name='checkout'),
    path('payment/verify/', views.payment_verify, name='payment_verify'),
    path('payment/failed/', views.payment_failed, name='payment_failed'),

    # Razorpay server-to-server webhook (no CSRF – signature-protected)
    path('webhook/razorpay/', views.razorpay_webhook, name='razorpay_webhook'),
]
