from decimal import ROUND_HALF_UP, Decimal
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Sum, Count, Q, F
from django.db.models.functions import TruncDate
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.core.cache import cache

from . import audit
from .forms import FeePaymentForm
from .gateways import GatewayError
from .models import Listing, ListingFee, Order, Payment, PageView
from .payments import start_gateway
from .throttle import limited, too_many

FEE = ListingFee.Status


def fee_for(value):
    """The fee on a given value: a percentage, rounded to whole shillings, at least KES 1."""
    return max(Decimal("1"), (value * settings.COD_LISTING_FEE_PERCENT / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def sync_cod_fee(listing):
    """Make the unpaid fee on this listing match the value that still needs covering.

    Returns the fee the seller still has to pay, or None when nothing is due.
    """
    fees = list(ListingFee.objects.filter(listing=listing).select_related("payment"))
    paid = sum((f.covers_value for f in fees if f.status == FEE.PAID), Decimal("0"))
    unpaid = [f for f in fees if f.status == FEE.UNPAID]
    in_progress = [f for f in unpaid if f.payment and f.payment.is_open]
    loose = [f for f in unpaid if f not in in_progress]

    wanted = listing.allow_cod and listing.listing_type == Listing.Type.BUY
    need = listing.price * listing.quantity - paid if wanted else Decimal("0")
    if need <= 0:
        for fee in loose:
            fee.delete()
        return None
    if in_progress:                                   # being paid right now: leave it alone
        return in_progress[0]
    fee = loose[0] if loose else ListingFee(listing=listing, seller=listing.seller)
    for extra in loose[1:]:
        extra.delete()
    fee.covers_value, fee.percent, fee.amount = need, settings.COD_LISTING_FEE_PERCENT, fee_for(need)
    fee.save()
    return fee


# ---- Seller pays the listing fee -------------------------------------------------------------

@login_required
def listing_fee_pay(request, pk):
    listing = get_object_or_404(Listing, pk=pk, seller=request.user)
    fee = sync_cod_fee(listing)
    if fee is None:
        messages.info(request, "There's no listing fee due on this item.")
        return redirect(listing)
    if fee.payment_id and fee.payment.is_open:
        return redirect("payment_detail", reference=fee.payment.reference)
    form = FeePaymentForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if limited(request, "feepay", 10, 3600, ident=request.user.pk):
            return too_many(request)
        with transaction.atomic():
            payment = Payment.objects.create(
                user=request.user, purpose=Payment.Purpose.LISTING_FEE, method=form.cleaned_data["method"],
                phone=form.cleaned_data["phone"], amount=fee.amount,
            )
            fee.payment = payment
            fee.save(update_fields=["payment"])
        try:
            url = start_gateway(request, payment)
        except GatewayError as exc:
            messages.error(request, str(exc))
            url = None
        return redirect(url or reverse("payment_detail", args=[payment.reference]))
    return render(request, "market/listing_fee.html", {"listing": listing, "fee": fee, "form": form})


# ---- Seller's sales and cash-on-delivery steps -----------------------------------------------

@login_required
def seller_sales(request):
    """Analytics dashboard for the seller's sales and COD deliveries."""
    seller = request.user

    # Base querysets
    completed_orders = Order.objects.filter(seller=seller, status=Order.Status.COMPLETED)
    recent_orders = list(
        Order.objects.filter(seller=seller)
        .select_related("buyer", "listing__category", "payment")
        .order_by("-created_at")[:10]
    )

    # 1. KPIs
    total_revenue = completed_orders.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    completed_count = completed_orders.count()
    avg_order_value = (total_revenue / completed_count) if completed_count > 0 else Decimal("0.00")
    
    # RESTORED: Available Payout (90% of revenue)
    available_payout = total_revenue * Decimal("0.90") 

    # Conversion Rate (Orders / Total Views on seller's listings)
    total_views = PageView.objects.filter(listing__seller=seller).count()
    conversion_rate = (completed_count / total_views * 100) if total_views > 0 else 0.0

    # 2. Charts Data (Last 30 Days)
    thirty_days_ago = timezone.now() - timedelta(days=30)
    daily_sales = (
        completed_orders.filter(completed_at__gte=thirty_days_ago)
        .annotate(date=TruncDate('completed_at'))
        .values('date')
        .annotate(revenue=Sum('amount'), orders=Count('id'))
        .order_by('date')
    )

    chart_labels = []
    chart_revenue_data = []
    chart_orders_data = []

    for entry in daily_sales:
        chart_labels.append(entry['date'].strftime('%b %d'))
        chart_revenue_data.append(float(entry['revenue']))
        chart_orders_data.append(entry['orders'])

    # 3. Sales by Category
    category_sales = (
        completed_orders.values('listing__category__name')
        .annotate(revenue=Sum('amount'))
        .order_by('-revenue')
    )

    cat_labels = []
    cat_data = []
    cat_colors = ['#F57C00', '#216E39', '#FBC02D', '#3E2415', '#8E7566']

    for idx, entry in enumerate(category_sales):
        if entry['listing__category__name']:
            cat_labels.append(entry['listing__category__name'])
            cat_data.append(float(entry['revenue']))

    # 4. Top Performing Listings
    top_listings = (
        completed_orders.values('listing__title', 'listing__category__name')
        .annotate(sold=Count('id'), revenue=Sum('amount'))
        .order_by('-revenue')[:4]
    )

    context = {
        "total_revenue": total_revenue,
        "completed_count": completed_count,
        "avg_order_value": avg_order_value,
        "available_payout": available_payout, # <-- RESTORED
        "conversion_rate": round(conversion_rate, 1),
        "chart_labels": chart_labels,
        "chart_revenue_data": chart_revenue_data,
        "chart_orders_data": chart_orders_data,
        "cat_labels": cat_labels,
        "cat_data": cat_data,
        "cat_colors": cat_colors[:len(cat_labels)],
        "top_listings": top_listings,
        "recent_orders": recent_orders,
        "has_sales": completed_count > 0 or bool(recent_orders)
    }
    return render(request, "market/seller_sales.html", context)


def _cod_payment_for_seller(request, reference):
    payment = get_object_or_404(Payment, reference=reference, method=Payment.Method.COD, status=Payment.Status.COD_PENDING)
    if not payment.orders.filter(seller=request.user).exists() or payment.orders.exclude(seller=request.user).exists():
        raise Http404
    return payment


@login_required
@require_POST
def sale_delivered(request, reference):
    payment = _cod_payment_for_seller(request, reference)
    if payment.mark_cod_delivered():
        audit.log(request, "cod.delivered", payment.reference, f"KES {payment.amount}")
        messages.success(request, "Marked as delivered. Our team will confirm it shortly.")
    return redirect("seller_sales")


@login_required
@require_POST
def sale_failed(request, reference):
    payment = _cod_payment_for_seller(request, reference)
    reason = request.POST.get("reason", "").strip()[:150] or "no reason given"
    payment.note = f"Seller reports delivery failed: {reason}"[:255]
    payment.save(update_fields=["note"])
    audit.log(request, "cod.delivery_failed_reported", payment.reference, reason)
    messages.info(request, "Thanks. Our team will review it and update the order.")
    return redirect("seller_sales")