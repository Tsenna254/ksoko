import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import DatabaseError
from django.db import transaction
from django.contrib.auth import get_user_model
from django.db.models import Avg, Count, F, Q, Max
from django.http import JsonResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_cookie

from . import filters
from .cod import sync_cod_fee
from .throttle import limited, too_many
from .recommend import recent_queries, record_search, recommend_for, personalisation_off
from .forms import BidForm, ListingForm, RegisterForm, ReviewForm, DisputeForm
from .models import (AccountSecurity, Bid, Campaign, Category, ChatMessage, Listing,
                     MediaAsset, Order, Review, Watch, FilterParameter, FilterOption,
                     ListingAttribute, Dispute)

logger = logging.getLogger(__name__)


def _limits():
    return {"max_images": settings.MAX_LISTING_IMAGES, "max_mb": settings.MAX_IMAGE_MB,
            "cod_percent": settings.COD_LISTING_FEE_PERCENT}


def _listings():
    return Listing.objects.select_related("category", "seller").prefetch_related(
        "images", "campaign_entries__campaign", "fees"
    ).with_counts()


@cache_page(60 * 5, key_prefix="home_v1")
@vary_on_cookie
def home(request):
    live = _listings().active()
    recs, rec_mode = recommend_for(request, 8)
    return render(request, "market/home.html", {
        "deals": live.filter(listing_type=Listing.Type.BUY, original_price__isnull=False)[:8],
        "auctions": live.filter(listing_type=Listing.Type.AUCTION).order_by("ends_at")[:4],
        "recent": live[:8],
        "categories": Category.objects.top(),
        "banners": MediaAsset.objects.filter(is_active=True, placement=MediaAsset.Placement.HOME)[:3],
        "campaigns": Campaign.objects.filter(is_published=True, featured=True, ends_at__gt=timezone.now()).order_by("starts_at")[:3],
        "recs": recs, "rec_mode": rec_mode,
        "recent_searches": recent_queries(request),
        "personalise_on": not personalisation_off(request),
    })


def listing_list(request):
    qs = _listings().active()
    q = request.GET.get("q", "").strip()
    if q and limited(request, "search", 60, 60):
        return too_many(request)
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(description__icontains=q))
    slug = request.GET.get("category", "")
    current = Category.objects.select_related("parent").filter(slug=slug).first() if slug else None
    if slug:
        qs = qs.filter(category__in=current.family_ids()) if current else qs.none()

    specs = filters.load_parameters()
    qs = filters.sort(filters.apply(qs, request.GET, specs), request.GET.get("sort", "new"))

    page = Paginator(qs, 12).get_page(request.GET.get("page"))
    if q and request.GET.get("page") in (None, "", "1"):
        record_search(request, q, current, page.paginator.count)
    suggested = recommend_for(request, 4)[0] if not page.object_list else []
    params = request.GET.copy()
    params.pop("page", None)

    brands = []
    if current:
        brand_param = FilterParameter.objects.filter(name__iexact="Brand").first()
        if brand_param:
            active_listings = Listing.objects.filter(
                status=Listing.Status.ACTIVE, category__in=current.family_ids()
            )
            brand_option_ids = ListingAttribute.objects.filter(
                listing__in=active_listings, parameter=brand_param, option__isnull=False
            ).values_list("option_id", flat=True)
            valid_ids = current.family_ids()
            if current.parent_id:
                valid_ids.append(current.parent_id)
            brands = FilterOption.objects.filter(
                pk__in=brand_option_ids, parameter=brand_param
            ).filter(
                Q(categories__isnull=True) | Q(categories__in=valid_ids)
            ).distinct().order_by("value")

    context = {
        "page": page, "q": q, "slug": slug, "querystring": params.urlencode(),
        "suggested": suggested, "current_category": current,
        "category_root": (current.parent or current) if current else None,
        "subcategories": (current.parent or current).children.all() if current else [],
        "brands": brands,
        "list_banner": MediaAsset.objects.filter(is_active=True, placement=MediaAsset.Placement.LISTINGS).first(),
    }
    context.update(filters.toolbar(request, current, specs))
    context["landing"] = bool(current and not q and not context["chips"] and page.number == 1)
    return render(request, "market/listing_list.html", context)


def listing_detail(request, pk):
    listing = get_object_or_404(
        Listing.objects.select_related("seller", "category").prefetch_related("images"), pk=pk
    )
    user = request.user
    is_seller = user.is_authenticated and listing.seller_id == user.id
    return render(request, "market/listing_detail.html", {
        "listing": listing,
        "is_seller": is_seller,
        "can_bid": listing.is_auction and listing.is_open and not is_seller,
        "can_buy": not listing.is_auction and listing.is_open and not is_seller,
        "bid_form": BidForm(initial={"amount": listing.min_next_bid}),
        "bids": listing.bids.select_related("bidder")[:5],
        "bid_count": listing.bids.count(),
        "watching": user.is_authenticated and Watch.objects.filter(user=user, listing=listing).exists(),
        "similar": recommend_for(request, 4, seed=listing)[0],
        "attributes": listing.attributes.select_related("parameter", "option"),
        "reviews": listing.reviews.select_related("reviewer")[:10],
        "product_rating": listing.reviews.aggregate(avg=Avg("product_rating"), n=Count("id")),
        "seller_rating": Review.objects.filter(seller=listing.seller).aggregate(avg=Avg("seller_rating"), n=Count("id")),
        "won_order": (Order.objects.filter(listing=listing, buyer=user, status=Order.Status.UNPAID).first()
                      if user.is_authenticated else None),
        "order_to_rate": (Order.objects.filter(listing=listing, buyer=user,
                                               status=Order.Status.COMPLETED, review__isnull=True).first()
                          if user.is_authenticated else None),
    })


# ---- Customer uploads: creating, editing and deleting listings -------------

@login_required
def create_listing(request):
    sec = getattr(request.user, "security", None)
    if sec and sec.business_status == AccountSecurity.BusinessStatus.REQUIRES_BUSINESS:
        messages.error(request, "You have reached the limit for individual sellers. You must register as a business to list more items.")
        return redirect("upgrade_to_business")

    form = ListingForm(request.POST or None, request.FILES or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        listing = form.save(seller=request.user)
        messages.success(request, "Your listing is live.")
        if sync_cod_fee(listing):
            messages.info(request, "One more step: pay the listing fee to switch on Pay on Delivery. Until then it sells prepaid.")
            return redirect("listing_fee_pay", pk=listing.pk)
        return redirect(listing)
    return render(request, "market/listing_form.html", {
        "form": form, "listing": None, **_limits(),
        "is_super_vendor": AccountSecurity.user_is_super_vendor(request.user),
    })


@login_required
def upgrade_to_business(request):
    sec = request.user.security
    if request.method == "POST":
        business_name = request.POST.get("business_name", "").strip()
        reg_number = request.POST.get("business_reg_number", "").strip()
        if not business_name or not reg_number:
            messages.error(request, "Both Business Name and Registration Number are required.")
        else:
            sec.business_name = business_name
            sec.business_reg_number = reg_number
            sec.business_status = AccountSecurity.BusinessStatus.PENDING
            sec.save(update_fields=["business_name", "business_reg_number", "business_status"])
            messages.success(request, "Your business details have been submitted for review. You can continue listing.")
            return redirect("my_listings")
    return render(request, "market/upgrade_to_business.html", {"sec": sec})


@login_required
def edit_listing(request, pk):
    sec = getattr(request.user, "security", None)
    if sec and sec.business_status == AccountSecurity.BusinessStatus.REQUIRES_BUSINESS:
        messages.error(request, "You have reached the limit for individual sellers. Please register as a business to manage your listings.")
        return redirect("upgrade_to_business")

    listing = get_object_or_404(Listing, pk=pk, seller=request.user)
    if listing.status != Listing.Status.ACTIVE:
        messages.error(request, "Sold or ended listings can't be edited.")
        return redirect(listing)
    form = ListingForm(request.POST or None, request.FILES or None, instance=listing, user=request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Listing updated.")
        if sync_cod_fee(listing):
            messages.info(request, "Pay on Delivery needs a listing fee for this item's value before it switches on.")
            return redirect("listing_fee_pay", pk=listing.pk)
        return redirect(listing)
    return render(request, "market/listing_form.html", {
        "form": form, "listing": listing, **_limits(),
        "is_super_vendor": AccountSecurity.user_is_super_vendor(request.user),
    })


@login_required
def delete_listing(request, pk):
    listing = get_object_or_404(Listing, pk=pk, seller=request.user)
    if listing.bids.exists() or listing.orders.exists():
        messages.error(request, "Listings with bids or sales can't be deleted.")
        return redirect(listing)
    if request.method == "POST":
        listing.delete()
        messages.success(request, "Listing deleted.")
        return redirect("my_listings")
    return render(request, "market/listing_confirm_delete.html", {"listing": listing})


@login_required
def my_listings(request):
    items = _listings().filter(seller=request.user).annotate(num_views=Count("views", distinct=True))
    return render(request, "market/my_listings.html", {"items": items})


# ---- Buying, bidding and watching ------------------------------------------

@login_required
@require_POST
def place_bid(request, pk):
    form = BidForm(request.POST)
    if limited(request, "bid", 30, 60, ident=request.user.pk):
        messages.error(request, "You're bidding too fast. Wait a moment and try again.")
        return redirect("listing_detail", pk=pk)
    with transaction.atomic():
        listing = get_object_or_404(Listing.objects.select_for_update(), pk=pk,
                                    listing_type=Listing.Type.AUCTION)
        error = None
        if listing.seller_id == request.user.id:
            error = "You can't bid on your own listing."
        elif not listing.is_open:
            error = "This auction has ended."
        elif not form.is_valid():
            error = "Enter a valid bid amount."
        elif form.cleaned_data["amount"] < listing.min_next_bid:
            error = f"Your bid must be at least KES {listing.min_next_bid:,.0f}."
        if error:
            messages.error(request, error)
        else:
            amount = form.cleaned_data["amount"]
            Bid.objects.create(listing=listing, bidder=request.user, amount=amount)
            listing.price = amount
            listing.save(update_fields=["price", "updated_at"])
            messages.success(request, f"You're the highest bidder at KES {amount:,.0f}.")
    return redirect("listing_detail", pk=pk)


@login_required
@require_POST
def toggle_watch(request, pk):
    listing = get_object_or_404(Listing, pk=pk)
    watch, created = Watch.objects.get_or_create(user=request.user, listing=listing)
    if not created:
        watch.delete()
    nxt = request.POST.get("next", "")
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        return redirect(nxt)
    return redirect(listing)


@login_required
def watchlist(request):
    ids = Watch.objects.filter(user=request.user).values_list("listing_id", flat=True)
    return render(request, "market/watchlist.html", {"items": _listings().filter(pk__in=ids)})


# ---- Orders, tracking, ratings and vendor profiles -------------------------

@login_required
def my_orders(request):
    orders = Order.objects.filter(buyer=request.user).select_related("listing", "seller", "review", "payment")
    return render(request, "market/my_orders.html", {"orders": orders})


def track_order(request, tracking_number):
    """Public tracking page. Anyone with the tracking number can see status.
    Full details (chat, actions) show only to the actual buyer or seller."""
    order = get_object_or_404(
        Order.objects.select_related("listing", "buyer", "seller", "payment"),
        tracking_number__iexact=tracking_number,
    )
    is_buyer = request.user.is_authenticated and request.user == order.buyer
    is_seller = request.user.is_authenticated and request.user == order.seller
    return render(request, "market/order_track.html", {
        "order": order,
        "tracking_number": order.tracking_number,
        "is_buyer": is_buyer,
        "is_seller": is_seller,
        "is_owner": is_buyer or is_seller,
        "timeline": _build_tracking_timeline(order),
    })


def _build_tracking_timeline(order):
    """Ordered list of steps with done/pending state and timestamps."""
    steps = [{
        "label": "Order placed", "time": order.created_at, "done": True,
        "detail": f"Order #{order.pk}",
    }]

    if order.payment and order.payment.paid_at:
        steps.append({
            "label": "Payment received", "time": order.payment.paid_at, "done": True,
            "detail": order.payment.get_method_display() + (
                f" · {order.payment.provider_ref}" if order.payment.provider_ref else ""
            ),
        })
    else:
        steps.append({"label": "Payment pending", "time": None, "done": False,
                      "detail": "Waiting for payment confirmation"})

    if order.shipped_at:
        steps.append({
            "label": "Shipped by seller", "time": order.shipped_at, "done": True,
            "detail": order.waybill_number or "Dispatched",
        })
    else:
        steps.append({"label": "Awaiting shipment", "time": None, "done": False, "detail": ""})

    if order.seller_confirmed_delivery:
        steps.append({
            "label": "Delivered by seller", "time": order.seller_confirmed_at, "done": True,
            "detail": "Awaiting buyer confirmation",
        })
    else:
        steps.append({"label": "Delivery confirmation", "time": None, "done": False, "detail": ""})

    if order.buyer_confirmed_delivery:
        steps.append({
            "label": "Received by buyer", "time": order.buyer_confirmed_at, "done": True,
            "detail": "",
        })
    else:
        steps.append({"label": "Buyer confirmation", "time": None, "done": False, "detail": ""})

    if order.completed_at:
        steps.append({
            "label": "Order completed", "time": order.completed_at, "done": True,
            "detail": "Funds released to seller",
        })

    return steps


@login_required
@require_POST
def mark_order_shipped(request, pk):
    order = get_object_or_404(Order, pk=pk, seller=request.user)
    waybill = request.POST.get("waybill_number", "").strip()[:50]
    if order.mark_shipped(waybill=waybill):
        messages.success(
            request,
            f"Order #{order.id} marked as Shipped. Tracking: {order.tracking_number}"
        )
    else:
        messages.error(request, "This order cannot be shipped right now.")
    return redirect(request.META.get("HTTP_REFERER", "seller_sales"))


@login_required
@require_POST
def confirm_order_delivery(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if request.user == order.buyer:
        is_completed = order.confirm_delivery("buyer")
        messages.success(request, "You confirmed delivery." if not is_completed
                         else "Delivery confirmed! Order is now complete.")
    elif request.user == order.seller:
        is_completed = order.confirm_delivery("seller")
        messages.success(request, "You confirmed delivery." if not is_completed
                         else "Delivery confirmed! Order is now complete.")
    else:
        messages.error(request, "You are not authorized to confirm this order.")
        return redirect("home")
    if request.user == order.seller:
        return redirect("seller_sales")
    return redirect("my_orders")


@login_required
def review_create(request, pk):
    order = get_object_or_404(Order.objects.select_related("listing", "seller"),
                              pk=pk, buyer=request.user)
    if order.status != Order.Status.COMPLETED:
        messages.info(request, "You can rate an order once your payment has been confirmed.")
        return redirect("my_orders")
    if Review.objects.filter(order=order).exists():
        messages.info(request, "You've already rated this order.")
        return redirect(order.listing)
    form = ReviewForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        review = form.save(commit=False)
        review.order, review.listing, review.seller, review.reviewer = order, order.listing, order.seller, request.user
        review.save()
        messages.success(request, "Thanks, your rating has been posted.")
        return redirect(order.listing)
    return render(request, "market/review_form.html", {"form": form, "order": order})


def seller_profile(request, username):
    seller = get_object_or_404(get_user_model(), username=username)
    return render(request, "market/seller_profile.html", {
        "seller": seller,
        "rating": Review.objects.filter(seller=seller).aggregate(avg=Avg("seller_rating"), n=Count("id")),
        "sales_count": Order.objects.filter(seller=seller).count(),
        "items": _listings().active().filter(seller=seller)[:12],
        "reviews": Review.objects.filter(seller=seller).select_related("reviewer", "listing")[:10],
    })


@login_required
def inbox(request):
    """A unified inbox for buyers and sellers to see their active chats."""
    orders = (
        Order.objects.filter(
            Q(buyer=request.user) | Q(seller=request.user),
            chat_messages__isnull=False
        )
        .annotate(last_message_time=Max("chat_messages__created_at"))
        .select_related("buyer", "seller", "listing")
        .order_by("-last_message_time")
        .distinct()
    )
    for order in orders:
        order.unread_count_for_user = ChatMessage.objects.filter(
            order=order, read_at__isnull=True
        ).exclude(sender=request.user).count()
    return render(request, "market/inbox.html", {"orders": orders})


# ---- Help Centre & Support Ticket submission ----------------------------------------------

def help_centre(request):
    """Public help centre page with FAQ, order lookup, and support ticket form."""
    return render(request, "market/help_centre.html", {
        "support_email": getattr(settings, "SUPPORT_EMAIL", "support@ksoko.onrender.com"),
    })


@require_POST
def submit_ticket(request):
    """Creates a SupportTicket from the Help Centre contact form."""
    from .models import SupportTicket

    category = request.POST.get("category", "").strip()
    order_number = request.POST.get("order_number", "").strip()[:50]
    mpesa_receipt = request.POST.get("mpesa_receipt", "").strip()[:50]
    phone_number = request.POST.get("phone_number", "").strip()
    email = request.POST.get("email", "").strip()
    description = request.POST.get("description", "").strip()

    if not phone_number or not email or not description:
        return JsonResponse({"ok": False, "error": "Phone, email, and message are required."}, status=400)
    if len(description) > 2000:
        return JsonResponse({"ok": False, "error": "Message is too long (max 2000 characters)."}, status=400)
    if len(phone_number) > 20 or len(email) > 254:
        return JsonResponse({"ok": False, "error": "Phone or email is too long."}, status=400)

    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({"ok": False, "error": "Enter a valid email address."}, status=400)

    valid_categories = {c[0] for c in SupportTicket.Category.choices}
    if category not in valid_categories:
        return JsonResponse({"ok": False, "error": "Select a valid support topic."}, status=400)

    ticket = SupportTicket.objects.create(
        user=request.user if request.user.is_authenticated else None,
        category=category,
        order_number=order_number,
        mpesa_receipt=mpesa_receipt.upper(),
        phone_number=phone_number,
        email=email,
        description=description,
    )

    try:
        from .models import SupportThread, SupportMessage
        thread = SupportThread.objects.create(
            user=request.user if request.user.is_authenticated else None,
            name=f"Ticket #{ticket.pk} — {request.user.username if request.user.is_authenticated else 'Guest'}",
            email=email,
            is_open=True,
        )
        SupportMessage.objects.create(
            thread=thread, sender=SupportMessage.Sender.VISITOR,
            body=f"[{category}] {description[:900]}",
        )
    except DatabaseError:
        logger.exception("Could not mirror support ticket %s to the support inbox", ticket.pk)

    return JsonResponse({"ok": True, "ticket_id": ticket.pk})


def terms_of_service(request):
    """User Agreement (Terms of Service) page."""
    return render(request, "market/terms_of_service.html")

def privacy_policy(request):
    """privacy policy page"""
    return render(request, "market/privacy_policy.html")

@login_required
def open_dispute(request, pk):
    """Buyer opens a dispute on a completed order."""
    order = get_object_or_404(
        Order.objects.select_related("listing", "seller"),
        pk=pk, buyer=request.user,
    )

    if order.status != Order.Status.COMPLETED:
        messages.error(request, "You can only dispute completed orders.")
        return redirect("my_orders")

    if order.completed_at and (timezone.now() - order.completed_at).days > 3:
        messages.error(request, "Disputes must be raised within 3 days of delivery.")
        return redirect("my_orders")

    if order.disputes.filter(status__in=[Dispute.Status.OPEN, Dispute.Status.UNDER_REVIEW]).exists():
        messages.info(request, "You already have an open dispute for this order.")
        return redirect("my_orders")

    if request.method == "POST":
        form = DisputeForm(request.POST, request.FILES)
        if form.is_valid():
            dispute = form.save(commit=False)
            dispute.order = order
            dispute.buyer = request.user
            dispute.save()

            from . import emailer

            emailer.notify_dispute_opened(dispute, request.build_absolute_uri("/"))
            
            messages.success(
                request,
                f"Dispute #{dispute.pk} opened. Our team will review it within 48 hours.",
            )
            return redirect("my_orders")
    else:
        form = DisputeForm()

    return render(request, "market/open_dispute.html", {"form": form, "order": order})


@login_required
def my_disputes(request):
    """unified dispute list - buyer's own disputes + disputes against seller's orders."""
    from django.db.models import Q

    disputes = list(
        Dispute.objects
        .filter(Q(buyer=request.user) | Q(order__seller=request.user))
        .select_related("order", "buyer", "order__seller", "resolved_by")
        .order_by("-created_at")
    )

    for d in disputes:
        d.user_role = "buyer" if d.buyer_id == request.user.id else "seller"

    open_count = sum(
            1 for d in disputes
            if d.status in (Dispute.Status.OPEN, Dispute.Status.UNDER_REVIEW)
        )

    return render(request, "market/my_disputes.html",{
            "disputes":disputes,
            "open_count":open_count,
        })

@login_required
def dispute_detail(request, pk):
    """single dispute - buyer, seller, and staff can view."""
    dispute = get_object_or_404(
        Dispute.objects.select_related(
            "order", "buyer", "order__seller", "order__payment", "resolved_by",
        ),
        pk=pk,
    )

    user = request.user
    is_buyer = dispute.buyer_id == user.id
    is_seller = dispute.order.seller_id == user.id
    if not (is_buyer or is_seller or user.is_staff):
        raise Http404

    return render(request, "market/dispute_detail.html", {
        "dispute": dispute,
        "order": dispute.order,
        "is_buyer": is_buyer,
        "is_seller": is_seller,
    })

@login_required
@require_POST
def dispute_respond(request, pk):
    """seller submits their side of the dispute """
    dispute= get_object_or_404(
        Dispute.objects.select_related("order"),
        pk=pk, order__seller=request.user,
    )
    if dispute.status in(
        Dispute.Status.RESOLVED_REFUND,
        Dispute.Status.RESOLVED_DISMISSED,
        Dispute.Status.WITHDRAWN,
    ):

        messages.error(request, "This dispute is already resolved.")
        return redirect("dispute_detail", pk=pk)

    text = request.POST.get("response", "").strip()[:2000]
    if not text:
        messages.error(request, "Please write your request first.")
        return redirect("dispute_detail", pk=pk)

    dispute.seller_response = text
    dispute.seller_responded_at = timezone.now()
    dispute.save(update_fields=["seller_response", "seller_responded_at"])
    messages.success(request, "Your response has been recorded.")
    return redirect("dispute_detail", pk=pk)