from django.conf import settings
from django.core.cache import cache
from django.db.models import Q

from .models import CartItem, Category, ChatMessage, SiteSettings


def categories(request):
    """Top-level categories for the navigation bar. Cached 24h — changes rarely."""
    cats = cache.get("nav_categories_v1")
    if cats is None:
        cats = list(Category.objects.top())
        cache.set("nav_categories_v1", cats, 86400)
    return {"nav_categories": cats}


def site(request):
    return {"site": SiteSettings.load()}


def cart(request):
    if not request.user.is_authenticated:
        return {"cart_count": 0}
    count = CartItem.objects.filter(user=request.user).count()
    return {"cart_count": count}


def notifications(request):
    """Unread chat messages across all of the user's orders."""
    if not request.user.is_authenticated:
        return {"unread_messages_count": 0}

    unread_count = ChatMessage.objects.filter(
        Q(order__buyer=request.user) | Q(order__seller=request.user),
        read_at__isnull=True,
    ).exclude(sender=request.user).count()

    return {"unread_messages_count": unread_count}


def whatsapp(request):
    """Makes the WhatsApp number available globally in templates."""
    return {"whatsapp_number": settings.WHATSAPP_NUMBER}