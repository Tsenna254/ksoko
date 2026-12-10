from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.contrib.auth import get_user_model
from django.db.models import Avg, Count, F, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from . import filters
from .cod import sync_cod_fee
from .throttle import limited, too_many
from .recommend import recent_queries, record_search, recommend_for, personalisation_off
from .forms import BidForm, ListingForm, RegisterForm, ReviewForm
from .models import (AccountSecurity, Bid, Campaign, Category, Listing, MediaAsset,
                     Order, Review, Watch, FilterParameter, FilterOption, ListingAttribute)


def _limits():
    return {"max_images": settings.MAX_LISTING_IMAGES, "max_mb": settings.MAX_IMAGE_MB, "cod_percent": settings.COD_LISTING_FEE_PERCENT}


def _listings():
    return Listing.objects.select_related("category", "seller").prefetch_related("images", "campaign_entries__campaign", "fees").with_counts()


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
    
    # ---- FETCH BRANDS FOR THE CAROUSEL ----
    brands = []
    if current:
        brand_param = FilterParameter.objects.filter(name__iexact="Brand").first()
        if brand_param:
            active_listings = Listing.objects.filter(
                status=Listing.Status.ACTIVE,
                category__in=current.family_ids()
            )
            brand_option_ids = ListingAttribute.objects.filter(
                listing__in=active_listings,
                parameter=brand_param,
                option__isnull=False
            ).values_list('option_id', flat=True)
            
            # Build valid IDs (current category + parent category)
            valid_ids = current.family_ids()
            if current.parent_id:
                valid_ids.append(current.parent_id)
            
            brands = FilterOption.objects.filter(
                pk__in=brand_option_ids,
                parameter=brand_param
            ).filter(
                Q(categories__in=valid_ids) | Q(categories__isnull=True)
            ).distinct().order_by('value')
    # ----------------------------------------

    context = {
        "page": page, "q": q, "slug": slug, "querystring": params.urlencode(), "suggested": suggested,
        "current_category": current,
        "category_root": (current.parent or current) if current else None,
        "subcategories": (current.parent or current).children.all() if current else [],
        "brands": brands,
        "list_banner": MediaAsset.objects.filter(is_active=True, placement=MediaAsset.Placement.LISTINGS).first(),
    }
    context.update(filters.toolbar(request, current, specs))
    context["landing"] = bool(current and not q and not context["chips"] and page.number == 1)
    return render(request, "market/listing_list.html", context)