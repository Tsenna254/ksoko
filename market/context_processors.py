from .models import Category, SiteSettings, ChatMessage
from django.db.models import Q
from django.conf import settings


def categories(request):
    return {"nav_categories": Category.objects.top().prefetch_related("children")}


def cart(request):
    """Feeds the cart menu in the page header."""
    if not request.user.is_authenticated:
        return {"cart_count": 0}
    from .cart import cart_summary
    summary = cart_summary(request.user)
    return {"cart_count": summary["count"], "mini_cart": summary}


def site(request):
    """Logo, background images and hero text for every page."""
    return {"site": SiteSettings.load()}

def notifications(request):
    if not request.user.is_authenticated:
        return {"unread_messages_count": 0}

    unread_count = ChatMessage.objects.filter(
        Q(order__buyer=request.user) | Q(order__seller=request.user),
        read_at__isnull=True
    ).exclude(sender=request.user).count()

    return {"unread_messages_count": unread_count}
def whatsapp(request):
    return {"whatsapp_number": settings.WHATSAPP_NUMBER}