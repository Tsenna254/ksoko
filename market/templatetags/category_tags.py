"""Hide sub categories that have no live listing yet, wherever shoppers browse.

Save as market/templatetags/category_tags.py. In a template: {% load category_tags %}, then
{% for sub in category.children.all|with_listings %}. The sell form is not affected: sellers can still pick any
category, because it lists them straight from the database.
"""
from django import template
from django.core.cache import cache

from ..models import Listing

register = template.Library()

CACHE_KEY = "categories-with-live-listings"
CACHE_SECONDS = 15        # short, so a category appears within seconds of its first listing going live


def _categories_with_listings():
    ids = cache.get(CACHE_KEY)
    if ids is None:
        # "Live" means what the rest of the site means: active, and not an auction that has already ended.
        ids = set(Listing.objects.active().order_by().values_list("category_id", flat=True).distinct())
        cache.set(CACHE_KEY, ids, CACHE_SECONDS)
    return ids


@register.filter
def with_listings(categories, keep=None):
    """Keeps the categories that have at least one live listing, plus `keep` (the category the shopper is on)."""
    ids = _categories_with_listings()
    keep_id = getattr(keep, "pk", None)
    return [c for c in (categories or []) if c.pk in ids or c.pk == keep_id]
