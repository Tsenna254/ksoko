import os
import uuid
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.core.exceptions import ValidationError
from django.db.models import Avg, Count, F, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from .security import safe_ext

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
MEDIA_EXTS = {".mp4", ".webm"}


class CategoryQuerySet(models.QuerySet):
    def top(self):
        return self.filter(parent__isnull=True)

    def tree(self):
        return self.select_related("parent").order_by(Coalesce("parent__name", "name"), F("parent").asc(nulls_first=True), "name")


def category_image_path(instance, filename):
    return f"categories/{uuid.uuid4().hex}{safe_ext(filename, IMAGE_EXTS, '.jpg')}"


class Category(models.Model):
    name = models.CharField(max_length=60)
    slug = models.SlugField(max_length=140, unique=True, blank=True)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="children",
        help_text="Leave empty for a main category. Choose a main category here to make this a sub category.",
    )
    image = models.ImageField(
        upload_to=category_image_path, blank=True,
        help_text="Optional picture shown on the home page and category pages. A square picture works best. Leave empty to use the built-in artwork.",
    )

    objects = CategoryQuerySet.as_manager()

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"
        constraints = [
            models.UniqueConstraint(fields=["parent", "name"], name="unique_category_name_per_parent"),
            models.UniqueConstraint(fields=["name"], condition=Q(parent__isnull=True), name="unique_main_category_name"),
        ]

    def clean(self):
        if self.parent_id:
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({"parent": "A category can't be its own parent."})
            if self.parent.parent_id:
                raise ValidationError({"parent": "Sub categories can only go under a main category, not under another sub category."})
            if self.pk and self.children.exists():
                raise ValidationError({"parent": "This category has sub categories of its own, so it can't become a sub category."})
        twin = Category.objects.filter(parent_id=self.parent_id, name__iexact=self.name.strip()).exclude(pk=self.pk)
        if self.name and twin.exists():
            raise ValidationError({"name": "A category with this name already exists here."})

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(f"{self.parent.name} {self.name}" if self.parent_id else self.name)[:120] or "category"
            slug, n = base, 2
            while Category.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug, n = f"{base}-{n}", n + 1
            self.slug = slug
        super().save(*args, **kwargs)

    @property
    def full_name(self):
        return f"{self.parent.name} \u203a {self.name}" if self.parent_id else self.name

    def family_ids(self):
        return [self.pk, *self.children.values_list("pk", flat=True)]

    def __str__(self):
        return self.full_name


class ListingQuerySet(models.QuerySet):
    def active(self):
        return self.filter(status="active").filter(
            Q(listing_type="buy") | Q(ends_at__gt=timezone.now())
        )

    def with_counts(self):
        seller_reviews = Review.objects.filter(seller=OuterRef("seller")).order_by().values("seller")
        return self.annotate(
            num_bids=Count("bids", distinct=True),
            num_reviews=Count("reviews", distinct=True),
            product_avg=Avg("reviews__product_rating"),
            seller_avg=Subquery(seller_reviews.annotate(a=Avg("seller_rating")).values("a")),
            seller_n=Subquery(seller_reviews.annotate(n=Count("id")).values("n")),
        )


class Listing(models.Model):
    class Type(models.TextChoices):
        BUY = "buy", "Buy it now"
        AUCTION = "auction", "Auction"

    class Condition(models.TextChoices):
        NEW = "new", "Brand new"
        REFURBISHED = "refurbished", "Refurbished"
        USED = "used", "Pre-owned"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        SOLD = "sold", "Sold"
        ENDED = "ended", "Ended"

    seller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="listings")
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="purchases"
    )
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="listings")
    title = models.CharField(max_length=120)
    description = models.TextField(max_length=4000)
    condition = models.CharField(max_length=20, choices=Condition.choices, default=Condition.NEW)
    listing_type = models.CharField(max_length=10, choices=Type.choices, default=Type.BUY)
    price = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("1"))])
    original_price = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal("1"))]
    )
    delivery_fee = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, validators=[MinValueValidator(Decimal("0"))],
        help_text="Enter 0 for free delivery.",
    )
    quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)], help_text="How many are available.")
    allow_cod = models.BooleanField("Offer Pay on Delivery", default=False)
    ends_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ListingQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "listing_type", "-created_at"])]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("listing_detail", args=[self.pk])

    @property
    def is_auction(self):
        return self.listing_type == self.Type.AUCTION

    @property
    def is_open(self):
        if self.status != self.Status.ACTIVE:
            return False
        return not (self.is_auction and self.ends_at and self.ends_at <= timezone.now())

    @property
    def cover(self):
        images = list(self.images.all())
        return images[0] if images else None

    @property
    def discount_percent(self):
        if self.original_price and self.original_price > self.price:
            return int((1 - self.price / self.original_price) * 100)
        return 0

    @property
    def cod_covered(self):
        return sum((f.covers_value for f in self.fees.all() if f.status == "paid"), Decimal("0"))

    @property
    def cod_active(self):
        return bool(self.allow_cod and self.listing_type == self.Type.BUY and self.quantity > 0
                    and self.cod_covered >= self.price * self.quantity)

    @property
    def open_fee(self):
        return next((f for f in self.fees.all() if f.status == "unpaid"), None)

    @property
    def active_campaign(self):
        for entry in self.campaign_entries.all():
            if entry.applied:
                return entry.campaign
        return None

    @property
    def min_next_bid(self):
        if not self.bids.exists():
            return self.price
        step = max(Decimal("50"), (self.price * Decimal("0.02") / 50).to_integral_value() * 50)
        return self.price + step


def listing_image_path(instance, filename):
    ext = safe_ext(filename, IMAGE_EXTS, ".jpg")
    return f"listings/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{ext}"


class ListingImage(models.Model):
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="images")
    image = models.ImageField(upload_to=listing_image_path)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return os.path.basename(self.image.name)


@receiver(post_delete, sender=ListingImage)
def delete_image_file(sender, instance, **kwargs):
    if instance.image:
        instance.image.delete(save=False)


class Bid(models.Model):
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="bids")
    bidder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bids")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    placed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-amount", "-placed_at"]

    def __str__(self):
        return f"{self.bidder} bid {self.amount} on {self.listing_id}"


class Watch(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="watching")
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="watchers")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "listing"], name="unique_watch")]
        ordering = ["-created_at"]


class Order(models.Model):
    class Source(models.TextChoices):
        BUY = "buy", "Buy it now"
        AUCTION = "auction", "Auction win"

    class Status(models.TextChoices):
        UNPAID = "unpaid", "Awaiting payment"
        PENDING = "pending", "Payment pending confirmation"
        PROCESSING = "processing", "Processing / To Ship"
        SHIPPED = "shipped", "Shipped"
        AWAITING_BUYER = "awaiting_buyer", "Delivered - Awaiting Buyer Confirmation"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    listing = models.ForeignKey(Listing, on_delete=models.PROTECT, related_name="orders")
    buyer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="orders")
    seller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sales")
    title = models.CharField(max_length=120)
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.BUY)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.UNPAID, db_index=True)
    payment = models.ForeignKey("Payment", null=True, blank=True, on_delete=models.PROTECT, related_name="orders")
    quantity = models.PositiveIntegerField(default=1)
    completed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    # Shipping Tracking Fields
    shipped_at = models.DateTimeField(null=True, blank=True)
    buyer_confirmed_delivery = models.BooleanField(default=False)
    buyer_confirmed_at = models.DateTimeField(null=True, blank=True)
    seller_confirmed_delivery = models.BooleanField(default=False)
    seller_confirmed_at = models.DateTimeField(null=True, blank=True)

    # Tracking number system
    tracking_number = models.CharField(
        max_length=20, unique=True, null=True, blank=True, db_index=True,
        help_text="Auto-generated tracking code shown to both buyer and seller.",
    )
    waybill_number = models.CharField(
        max_length=50, blank=True,
        help_text="Courier waybill (G4S, Wells Fargo, Fargo, etc.) — entered by seller when shipping.",
    )

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        self.total = self.amount + self.delivery_fee
        if not self.title:
            self.title = self.listing.title
        if not self.tracking_number:
            self.tracking_number = self._generate_tracking_number()
        super().save(*args, **kwargs)

    @staticmethod
    def _generate_tracking_number():
        """KSK-YYMMDD-XXXXXX with unambiguous chars (no 0/O, 1/I/L)."""
        from django.utils.crypto import get_random_string

        alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
        date_part = timezone.now().strftime("%y%m%d")
        for _ in range(5):
            candidate = f"KSK-{date_part}-{get_random_string(6, alphabet)}"
            if not Order.objects.filter(tracking_number=candidate).exists():
                return candidate
        return f"KSK-{date_part}-{uuid.uuid4().hex[:6].upper()}"

    def __str__(self):
        return f"Order #{self.pk}: {self.title}"

    def mark_shipped(self, waybill=""):
        """Mark the order as shipped. Optionally store a courier waybill number."""
        if self.status in [self.Status.PROCESSING, self.Status.PENDING, self.Status.UNPAID]:
            self.status = self.Status.SHIPPED
            self.shipped_at = timezone.now()
            fields = ["status", "shipped_at"]
            if waybill and waybill.strip():
                self.waybill_number = waybill.strip()[:50]
                fields.append("waybill_number")
            self.save(update_fields=fields)
            return True
        return False

    @transaction.atomic
    def confirm_delivery(self, role):
        """Role can be 'seller' or 'buyer'."""
        now = timezone.now()
        if role == "seller":
            self.seller_confirmed_delivery = True
            self.seller_confirmed_at = now
        elif role == "buyer":
            self.buyer_confirmed_delivery = True
            self.buyer_confirmed_at = now

        if self.buyer_confirmed_delivery and self.seller_confirmed_delivery:
            self.status = self.Status.COMPLETED
            self.completed_at = now
            if hasattr(self.seller, "security"):
                self.seller.security.evaluate_business_status()
        else:
            self.status = self.Status.AWAITING_BUYER

        self.save(update_fields=[
            "status", "completed_at",
            "buyer_confirmed_delivery", "buyer_confirmed_at",
            "seller_confirmed_delivery", "seller_confirmed_at",
        ])
        return self.status == self.Status.COMPLETED

    @property
    def chat_available(self):
        pay = self.payment
        if pay is None or self.status == self.Status.CANCELLED:
            return False
        return pay.status in (Payment.Status.PAID, Payment.Status.CONFIRMED, Payment.Status.COD_PENDING)


class ChatMessage(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="chat_messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    body = models.CharField(max_length=1000)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["order", "id"])]

    def __str__(self):
        return f"Order #{self.order_id}: {self.body[:40]}"


class SupportThread(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    name = models.CharField(max_length=80)
    email = models.EmailField(blank=True)
    is_open = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    last_message_at = models.DateTimeField(default=timezone.now, db_index=True)
    visitor_seen_at = models.DateTimeField(null=True, blank=True)
    staff_notified_at = models.DateTimeField(null=True, blank=True)
    visitor_emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-last_message_at"]

    def __str__(self):
        return f"{self.name} ({self.email or 'no email'})"


class SupportMessage(models.Model):
    class Sender(models.TextChoices):
        VISITOR = "visitor", "Visitor"
        STAFF = "staff", "Staff"

    thread = models.ForeignKey(SupportThread, on_delete=models.CASCADE, related_name="messages")
    sender = models.CharField(max_length=8, choices=Sender.choices)
    staff = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    body = models.CharField(max_length=1000)
    created_at = models.DateTimeField(default=timezone.now)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["thread", "id"])]

    def __str__(self):
        return f"{self.get_sender_display()}: {self.body[:40]}"


class SupportStaffSeen(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    seen_at = models.DateTimeField(default=timezone.now)


RATING = [MinValueValidator(1), MaxValueValidator(5)]


class Review(models.Model):
    order = models.OneToOneField(Order, on_delete=models.CASCADE, related_name="review")
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="reviews")
    seller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="reviews_received")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="reviews_written")
    product_rating = models.PositiveSmallIntegerField(validators=RATING)
    seller_rating = models.PositiveSmallIntegerField(validators=RATING)
    comment = models.TextField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class PageView(models.Model):
    path = models.CharField(max_length=300)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    session_key = models.CharField(max_length=40, blank=True, db_index=True)
    visitor_id = models.CharField(max_length=40, blank=True, db_index=True)
    listing = models.ForeignKey(Listing, null=True, blank=True, on_delete=models.SET_NULL, related_name="views")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class CartItem(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="cart_items")
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="in_carts")
    quantity = models.PositiveIntegerField(default=1)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-added_at"]
        constraints = [models.UniqueConstraint(fields=["user", "listing"], name="unique_cart_item")]


class Payment(models.Model):
    class Method(models.TextChoices):
        MPESA = "mpesa", "M-Pesa"
        CARD = "card", "Card"
        COD = "cod", "Pay on delivery"

    class Status(models.TextChoices):
        AWAITING = "awaiting", "Awaiting payment"
        COD_PENDING = "cod_pending", "Pay on delivery"
        PAID = "paid", "Paid, awaiting confirmation"
        CONFIRMED = "confirmed", "Confirmed"
        FAILED = "failed", "Failed"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"
        REFUNDED = "refunded", "Refunded"

    class Purpose(models.TextChoices):
        ORDER = "order", "Order"
        LISTING_FEE = "listing_fee", "Listing fee"

    reference = models.CharField(max_length=20, unique=True, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="payments")
    method = models.CharField(max_length=10, choices=Method.choices)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.AWAITING, db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    purpose = models.CharField(max_length=12, choices=Purpose.choices, default=Purpose.ORDER)
    delivery_phone = models.CharField(max_length=15, blank=True)
    delivery_address = models.CharField(max_length=300, blank=True)
    phone = models.CharField(max_length=15, blank=True)
    mpesa_checkout_id = models.CharField(max_length=100, blank=True, db_index=True)
    provider_ref = models.CharField("M-Pesa code / card transaction ID", max_length=60, blank=True)
    note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    paid_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["provider_ref"], condition=~Q(provider_ref=""), name="unique_provider_ref")
        ]

    def __str__(self):
        return f"{self.reference} ({self.get_method_display()}, KES {self.amount})"

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = "KS" + uuid.uuid4().hex[:8].upper()
        super().save(*args, **kwargs)

    @property
    def is_open(self):
        return self.status in (self.Status.AWAITING, self.Status.PAID, self.Status.COD_PENDING)

    def mark_paid(self, provider_ref, note=""):
        if self.status != self.Status.AWAITING:
            return False
        self.status = self.Status.PAID
        self.provider_ref = provider_ref
        self.paid_at = timezone.now()
        if note:
            self.note = note[:255]
        self.save(update_fields=["status", "provider_ref", "paid_at", "note"])
        return True

    @transaction.atomic
    def mark_cod_delivered(self):
        if self.status != self.Status.COD_PENDING:
            return False
        self.status = self.Status.PAID
        self.paid_at = timezone.now()
        self.note = "Seller marked delivered and cash collected"
        self.save(update_fields=["status", "paid_at", "note"])
        return True

    @transaction.atomic
    def confirm(self, staff=None, manual_reason=""):
        if self.status == self.Status.PAID:
            pass
        elif self.status in (self.Status.AWAITING, self.Status.COD_PENDING) and manual_reason.strip():
            self.note = f"Confirmed by hand: {manual_reason.strip()}"[:255]
        else:
            return False
        now = timezone.now()
        self.status = self.Status.CONFIRMED
        self.confirmed_at, self.confirmed_by = now, staff
        self.save(update_fields=["status", "confirmed_at", "confirmed_by", "note"])

        # Orders move to PROCESSING (not COMPLETED) until delivery is confirmed by both parties
        self.orders.update(status=Order.Status.PROCESSING)
        self.listing_fees.update(status="paid", paid_at=now)
        return True

    @transaction.atomic
    def release(self, status, note=""):
        if not self.is_open:
            return False
        for order in list(self.orders.all()):
            if order.source == Order.Source.AUCTION:
                order.status, order.payment = Order.Status.UNPAID, None
                order.save(update_fields=["status", "payment"])
            else:
                order.status = Order.Status.CANCELLED
                order.save(update_fields=["status"])

                if hasattr(order.seller, "security"):
                    order.seller.security.evaluate_business_status()

                listing = Listing.objects.select_for_update().get(pk=order.listing_id)
                listing.quantity += order.quantity
                if listing.status == Listing.Status.SOLD:
                    listing.status = Listing.Status.ACTIVE
                listing.save(update_fields=["quantity", "status", "updated_at"])
        self.listing_fees.update(payment=None)
        self.status = status
        if note:
            self.note = note[:255]
        self.save(update_fields=["status", "note"])
        return True

    def refund(self, amount, reason, detail, staff, mpesa_refund_ref="", refund_phone="", restocked=False):
        """Refund a confirmed payment to the buyer. Returns (Refund | None,error | None)."""
        if self.status != self.Status.CONFIRMED:
            return None, "Only confirmed payment can be refunded."
        if amount <= 0 or amount > self.amount:
            return None, f"Refund amount must be between 0 and {self.amount}."
        if self.refunds.filter(amount__gte=self.amount).exists():
            return None, "This payment has already been fully refunded."
        already = self.refunds.aggregate(t=Sum("amount"))["t"] or Decimal("0")
        if already + amount > self.amount:
            return None, f"Refund would exceed the payment total (already refunded {already})."

        refund = Refund.objects.create(
            payment=self,
            amount=amount,
            reason=reason,
            detail=detail,
            refunded_by=staff,
            mpesa_refund_ref=mpesa_refund_ref,
            refund_phone=refund_phone or self.phone,
            restocked=restocked,
        )
        #if fully refunded, mark payment Refunded
        if already + amount >= self.amount:
            self.status = self.Status.REFUNDED
            self.save(update_fields=["status"])


        #optionally restore stock (buyer returned the item)
        if restocked:
            for order in self.orders.all():
                listing = Listing.objects.select_for_update().get(pk=order.listing_id)
                listing.quantity += order.quantity
                if listing.status == Listing.Status.SOLD:
                    listing.status = Listing.Status.ACTIVE

                listing.save(update_fields=["quantity", "status", "updated_at"])

        return refund, None
        

class Refund(models.Model):
    
    """A refund issued to a buyer for a confirmed payment."""

    class Reason(models.TextChoices):
       NOT_AS_DESCRIBED = "not_described", "Item not as described"
       NEVER_ARRIVED = "never_arrived", "Item never arrived"
       DAMAGED = "damaged", "Arrived damaged"
       COUNTERFIET = "counterfeit", "Counterfeit item"
       WRONG_ITEM = "wrong_item", "Wrong item delivered"
       SELLER_ERROR = "seller_error", "Seller error"
       PLATFORM_ERROR = "platform_error", "Platform error"
       DUPLICATE_CHANGE = "duplicate", "Duplicate charge"
       OTHER = "other", "Other" 

    payment = models.ForeignKey(Payment, on_delete=models.PROTECT, related_name="refunds")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.CharField(max_length=20, choices=Reason.choices, default=Reason.OTHER)
    detail = models.TextField(blank=True, max_length=2000)
    refunded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+",
    ) 
    refunded_at = models.DateTimeField(default=timezone.now, db_index=True)
    mpesa_refund_ref = models.CharField(
        max_length=60, blank=True,
        help_text="M-Pesa B2C refund transaction ID (enter affer issuing via Safaricom).",
    )
    refund_phone = models.CharField(max_length=15, blank=True)
    restocked = models.BooleanField(
        default=False, help_text="Whether the seller confirmed the item came back.",
    )  

    class Meta:
        ordering = ["-refunded_at"]

    def __str__(self):
        return f"Refund KES {self.amount} on {self.payment.reference}"

def dispute_evidence_path(instance, filename):
    return f"disputes/{timezone.now():%Y/%m/{uuid.uuid4().hex}{safe_ext(filename,IMAGE_EXTS, '.jpg')}}"


class Dispute(models.Model):

    class Status(models.TextChoices):
        OPEN = "open", "Open - awaiting review"
        UNDER_REVIEW = "under_review", "Under review"
        RESOLVED_REFUND = "resolved_refund", "Resolved - refunded"
        RESOLVED_DISMISSED = "resolved_dismissed", "Resolved - dismissed"
        WITHDRAWN = "withdrawn", "Withdrawn by buyer"


    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="disputes")
    buyer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="disputes_opened")
    reason = models.CharField(max_length=20, choices=Refund.Reason.choices, default=Refund.Reason.OTHER)
    detail = models.TextField(max_length=2000)
    evidence = models.ImageField(upload_to=dispute_evidence_path, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN, db_index=True)
    resolution_note = models.TextField(blank=True, max_length=2000)
    
    seller_response = models.TextField(
        blank=True, max_length=2000,
        help_text="Seller's explanation submitted via /disputes/.",
    )
    seller_responded_at = models.DateTimeField(null=True, blank=True)
    
    resolution_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Dispute #{self.pk} - order #{self.order_id} ({self.status})"



def site_image_path(instance, filename):
    return f"site/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{safe_ext(filename, IMAGE_EXTS, '.jpg')}"


def promo_media_path(instance, filename):
    return f"promo/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{safe_ext(filename, IMAGE_EXTS | MEDIA_EXTS, '.bin')}"


class SiteSettings(models.Model):
    site_name = models.CharField(max_length=60, default="Ksoko")
    logo = models.ImageField(upload_to=site_image_path, blank=True)
    hero_background = models.ImageField(upload_to=site_image_path, blank=True)
    site_background = models.ImageField(upload_to=site_image_path, blank=True)
    background_overlay = models.PositiveSmallIntegerField(
        default=65, validators=[MaxValueValidator(100)],
        help_text="How strongly the page colour covers the background image, from 0 (image only) to 100 (hidden). Try 50 to 70.",
    )
    hero_overlay = models.PositiveSmallIntegerField(
        default=55, validators=[MaxValueValidator(100)],
        help_text="Green tint over the banner photo, from 0 (photo only) to 100 (solid green). Lower it to show more of your photo.",
    )
    hero_headline = models.CharField(max_length=80, default="Your market, open all day.")
    hero_subtext = models.CharField(
        max_length=200,
        default="Buy, sell and bid on phones, fashion, furniture, cars and more from sellers you can rate and trust.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "site settings"

    @classmethod
    def load(cls):
        return cls.objects.order_by("pk").first() or cls.objects.create()

    def __str__(self):
        return self.site_name


class MediaAsset(models.Model):
    class Placement(models.TextChoices):
        HOME = "home", "Homepage banner"
        LISTINGS = "listings", "Top of listing pages"

    class Kind(models.TextChoices):
        IMAGE = "image", "Image"
        VIDEO = "video", "Video"

    title = models.CharField(max_length=100)
    file = models.FileField(upload_to=promo_media_path)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.IMAGE)
    placement = models.CharField(max_length=10, choices=Placement.choices, default=Placement.HOME)
    link_url = models.CharField("Link (optional)", max_length=300, blank=True)
    sort_order = models.PositiveIntegerField(default=0, help_text="Lower numbers show first.")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "-created_at"]

    def __str__(self):
        return self.title


@receiver(post_delete, sender=MediaAsset)
def delete_media_file(sender, instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)


class Campaign(models.Model):
    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=90, unique=True, blank=True)
    description = models.TextField(blank=True, max_length=1000)
    banner = models.ImageField(upload_to=promo_media_path, blank=True)
    badge_text = models.CharField(max_length=30, blank=True, help_text="Short label shown on discounted items, e.g. Black Friday.")
    discount_percent = models.PositiveSmallIntegerField(
        default=10, validators=[MinValueValidator(1), MaxValueValidator(90)],
        help_text="Percentage taken off each joined listing while the campaign runs.",
    )
    categories = models.ManyToManyField(Category, blank=True, related_name="campaigns", help_text="Leave empty to allow every category.")
    max_listings_per_seller = models.PositiveIntegerField(default=3, validators=[MinValueValidator(1)])
    min_seller_rating = models.DecimalField(
        max_digits=2, decimal_places=1, default=0, validators=[MinValueValidator(0), MaxValueValidator(5)],
        help_text="Sellers need at least this average rating to join. 0 means no minimum.",
    )
    requires_approval = models.BooleanField(default=True, help_text="If on, staff approve each entry before the discount starts.")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    join_deadline = models.DateTimeField(null=True, blank=True, help_text="Last moment sellers can join. Empty means until the campaign ends.")
    is_published = models.BooleanField(default=False, help_text="Draft campaigns are hidden from sellers and shoppers.")
    featured = models.BooleanField(default=True, help_text="Show on the homepage.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-starts_at"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name) or "campaign"
            slug, n = base, 2
            while Campaign.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug, n = f"{base}-{n}", n + 1
            self.slug = slug
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("campaign_detail", args=[self.slug])

    @property
    def phase(self):
        now = timezone.now()
        if not self.is_published:
            return "draft"
        if now < self.starts_at:
            return "upcoming"
        return "live" if now < self.ends_at else "ended"

    @property
    def is_joinable(self):
        now = timezone.now()
        return self.is_published and now < self.ends_at and (self.join_deadline is None or now <= self.join_deadline)

    @property
    def badge(self):
        return self.badge_text or self.name

    def discounted(self, price):
        new = (price * Decimal(100 - self.discount_percent) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return max(new, Decimal("1"))


class CampaignEntry(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Waiting for approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        WITHDRAWN = "withdrawn", "Withdrawn"

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="entries")
    seller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="campaign_entries")
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="campaign_entries")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    applied = models.BooleanField(default=False, help_text="True while the discount is on the listing.")
    price_before = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    original_before = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["campaign", "listing"], name="unique_campaign_listing")]

    @transaction.atomic
    def apply(self):
        if self.applied or self.status != self.Status.APPROVED or self.campaign.phase != "live":
            return False
        listing = Listing.objects.select_for_update().get(pk=self.listing_id)
        if listing.listing_type != Listing.Type.BUY or not listing.is_open:
            return False
        self.price_before, self.original_before = listing.price, listing.original_price
        listing.original_price = listing.price
        listing.price = self.campaign.discounted(listing.price)
        listing.save(update_fields=["price", "original_price", "updated_at"])
        self.applied = True
        self.save(update_fields=["price_before", "original_before", "applied"])
        return True

    @transaction.atomic
    def restore(self):
        if not self.applied:
            return False
        listing = Listing.objects.select_for_update().get(pk=self.listing_id)
        listing.price, listing.original_price = self.price_before, self.original_before
        listing.save(update_fields=["price", "original_price", "updated_at"])
        self.applied = False
        self.save(update_fields=["applied"])
        from .cod import sync_cod_fee
        sync_cod_fee(listing)
        return True


class SearchEvent(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="searches")
    visitor_id = models.CharField(max_length=40, blank=True, db_index=True)
    ip_hash = models.CharField(max_length=40, blank=True, db_index=True)
    query = models.CharField(max_length=100)
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    results = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    def __str__(self):
        return self.query


class AccountSecurity(models.Model):
    class BusinessStatus(models.TextChoices):
        INDIVIDUAL = "individual", "Individual"
        REQUIRES_BUSINESS = "requires_business", "Limit Reached - Must Upgrade"
        PENDING = "pending", "Business Details Submitted"
        VERIFIED = "verified", "Verified Business"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="security")
    email_verified = models.BooleanField(default=False)
    verified_at = models.DateTimeField(null=True, blank=True)

    is_super_vendor = models.BooleanField(
        default=False,
        help_text="Allow this vendor to add new brands and models while uploading listings.",
    )
    super_vendor_since = models.DateTimeField(null=True, blank=True)

    total_sales_volume = models.DecimalField(max_digits=12, decimal_places=2, default=0.00, help_text="Volume of items under 60k")
    business_status = models.CharField(max_length=20, choices=BusinessStatus.choices, default=BusinessStatus.INDIVIDUAL)
    business_name = models.CharField(max_length=100, blank=True)
    business_reg_number = models.CharField(max_length=50, blank=True, help_text="Company Reg No or KRA PIN")

    is_potential_fraud = models.BooleanField(
        default=False,
        help_text="Flagged if multiple accounts hit business limits from the same IP."
    )
    is_banned = models.BooleanField(default=False, db_index=True)
    banned_at = models.DurationField(null=True, blank=True)
    banned_reason = models.CharField(max_length=200, blank=True)
    banned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+",
    )

    def evaluate_business_status(self):
        """Checks if the seller has exceeded limits and needs to upgrade."""
        completed_orders = Order.objects.filter(seller=self.user, status=Order.Status.COMPLETED)

        eligible_orders = completed_orders.filter(amount__lte=60000)
        eligible_volume = eligible_orders.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
        self.total_sales_volume = eligible_volume

        category_counts = completed_orders.values("listing__category").annotate(
            total_sold=Sum("quantity")
        )
        has_exceeded_category_limit = any(item["total_sold"] > 4 for item in category_counts)

        if self.business_status == self.BusinessStatus.INDIVIDUAL:
            if eligible_volume >= Decimal("200000.00") or has_exceeded_category_limit:
                self.business_status = self.BusinessStatus.REQUIRES_BUSINESS
                self.check_for_fraud_ring()

        self.save(update_fields=["total_sales_volume", "business_status", "is_potential_fraud"])

    def check_for_fraud_ring(self):
        """Checks if 3+ accounts hit the limit from the same IP and flags them."""
        recent_ip = self.user.known_ips.order_by("-last_seen").first()
        if not recent_ip:
            return

        other_flagged_users = AccountSecurity.objects.filter(
            business_status=self.BusinessStatus.REQUIRES_BUSINESS,
            user__known_ips__ip_hash=recent_ip.ip_hash,
        ).exclude(user=self.user)

        if other_flagged_users.count() >= 2:
            self.is_potential_fraud = True
            for sec in other_flagged_users:
                sec.is_potential_fraud = True
                sec.save(update_fields=["is_potential_fraud"])

    def ban(self, staff=None, reason=""):
        """Ban the account. staff can stil log in."""
        self.is_banned = True
        self.banned_at = timezone.now()
        self.banned_reason = (reason or "")[:200]
        self.banned_by = staff
        self.save(update_fields=["is_banned", "banned_at", "banned_reason", "banned_by"])

        Listing.objects.filter(seller=self.user, status=Listing.Status.ACTIVE).update(status=Listing.Status.ENDED)

        Order.objects.filter(
            seller=self.user,
            status__in=[Order.Status.UNPAID, Order.Status.PENDING],
        ).update(status=Order.Status.CANCELLED)

    def unban(self):
        """Restore the account.Existing ended listings stay ended."""
        self.is_banned = False
        self.banned_at = None
        self.banned_reason = ""
        self.banned_by = None
        self.save(update_fields=["is_banned", "banned_at", "banned_reason", "banned_by"])
    
    def grant_super_vendor(self):
        self.is_super_vendor = True
        self.super_vendor_since = timezone.now()
        self.save(update_fields=["is_super_vendor", "super_vendor_since"])

    def revoke_super_vendor(self):
        self.is_super_vendor = False
        self.super_vendor_since = None
        self.save(update_fields=["is_super_vendor", "super_vendor_since"])

    @classmethod
    def user_is_super_vendor(cls, user):
        if not user or not user.is_authenticated:
            return False
        sec = getattr(user, "security", None)
        return bool(sec and sec.is_super_vendor)

    def __str__(self):
        return f"{self.user} ({'verified' if self.email_verified else 'unverified'})"


class KnownIP(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="known_ips")
    ip_hash = models.CharField(max_length=40)
    first_seen = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "ip_hash"], name="unique_known_ip")]


class VerificationCode(models.Model):
    class Purpose(models.TextChoices):
        REGISTER = "register", "Email verification"
        LOGIN = "login", "Sign-in from a new network"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="codes")
    purpose = models.CharField(max_length=10, choices=Purpose.choices)
    code_hash = models.CharField(max_length=40)
    ip_hash = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)


class AuditLog(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    action = models.CharField(max_length=60)
    target = models.CharField(max_length=200, blank=True)
    detail = models.CharField(max_length=300, blank=True)
    ip_hash = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]


class OutboundEmail(models.Model):
    class Kind(models.TextChoices):
        REGISTER_CODE = "register_code", "Email verification code"
        LOGIN_CODE = "login_code", "New-network sign-in code"
        PASSWORD_RESET = "password_reset", "Password reset link"
        DISPUTE_OPENED = "dispute_opened", "Dispute opened"
        DISPUTE_RESOLVED = "dispute_resolved", "Dispute resolved"

    class Status(models.TextChoices):
        QUEUED = "queued", "Waiting to send"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        EXPIRED = "expired", "Expired before sending"
        CANCELLED = "cancelled", "Replaced by a newer email"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    to_email = models.EmailField()
    subject = models.CharField(max_length=200)
    body_text = models.TextField(blank=True)
    body_html = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    last_error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True, help_text="Not sent after this moment (a code is useless once it expires).")

    class Meta:
        ordering = ["-created_at"]


class ListingFee(models.Model):
    class Status(models.TextChoices):
        UNPAID = "unpaid", "Unpaid"
        PAID = "paid", "Paid"

    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="fees")
    seller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    covers_value = models.DecimalField(max_digits=12, decimal_places=2, help_text="The part of the item's value this fee covers.")
    percent = models.DecimalField(max_digits=5, decimal_places=2)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment = models.ForeignKey(Payment, null=True, blank=True, on_delete=models.SET_NULL, related_name="listing_fees")
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.UNPAID, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    paid_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.listing} fee KES {self.amount} ({self.status})"


class FilterParameter(models.Model):
    class Kind(models.TextChoices):
        CHOICE = "choice", "Pick one from a list (brand, colour...)"
        NUMBER = "number", "A number (storage, screen size...)"
        YESNO = "yesno", "Yes or no (dual SIM, waterproof...)"

    name = models.CharField(max_length=60, unique=True)
    slug = models.SlugField(max_length=70, unique=True, blank=True)
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.CHOICE)
    unit = models.CharField(max_length=15, blank=True, help_text="Shown after numbers, e.g. GB, inch, kg.")
    categories = models.ManyToManyField(
        Category, blank=True, related_name="filter_parameters",
        help_text="Where this applies. Leave empty for every category. Choosing a main category covers its sub categories too.",
    )
    required = models.BooleanField(default=False, help_text="Sellers must fill this in when listing in a category it applies to.")
    show_in_filter = models.BooleanField("Show in the filter menu", default=True)
    is_active = models.BooleanField(default=True, help_text="Untick to hide it everywhere without deleting it.")
    sort_order = models.PositiveIntegerField(default=0, help_text="Lower numbers show first.")

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        self.name = (self.name or "").strip()
        if not self.name:
            raise ValidationError({"name": "Give the parameter a name."})
        twin = FilterParameter.objects.filter(name__iexact=self.name).exclude(pk=self.pk).first()
        if twin:
            raise ValidationError({"name": f'A parameter named "{twin.name}" already exists.'})

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip()
        if not self.slug:
            base = slugify(self.name)[:60] or "filter"
            slug, n = base, 2
            while FilterParameter.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug, n = f"{base}-{n}", n + 1
            self.slug = slug
        super().save(*args, **kwargs)

    def applies_to(self, category):
        ids = {c.pk for c in self.categories.all()}
        if not ids:
            return True
        return category is not None and (category.pk in ids or category.parent_id in ids)


def brand_logo_path(instance, filename):
    return f"brands/{uuid.uuid4().hex}{safe_ext(filename, IMAGE_EXTS, '.jpg')}"


class FilterOption(models.Model):
    parameter = models.ForeignKey(FilterParameter, on_delete=models.CASCADE, related_name="options")
    value = models.CharField(max_length=60)
    sort_order = models.PositiveIntegerField(default=0)
    logo = models.ImageField(
        upload_to=brand_logo_path, blank=True,
        help_text="Optional logo for this brand/option. Shown on the listing page carousel."
    )
    categories = models.ManyToManyField(
        Category, blank=True, related_name="filter_options",
        help_text="Limit this brand to specific categories. Leave empty to show it everywhere."
    )

    class Meta:
        ordering = ["sort_order", "value"]
        constraints = [models.UniqueConstraint(fields=["parameter", "value"], name="unique_filter_option")]

    def clean(self):
        self.value = self.value.strip()
        twin = FilterOption.objects.filter(parameter_id=self.parameter_id, value__iexact=self.value).exclude(pk=self.pk)
        if self.parameter_id and self.value and twin.exists():
            raise ValidationError({"value": "That option already exists."})

    def __str__(self):
        return self.value


class ListingAttribute(models.Model):
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="attributes")
    parameter = models.ForeignKey(FilterParameter, on_delete=models.CASCADE, related_name="values")
    option = models.ForeignKey(FilterOption, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    number = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    yes = models.BooleanField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["listing", "parameter"], name="unique_listing_parameter")]

    @property
    def display_value(self):
        if self.option_id:
            return self.option.value
        if self.number is not None:
            text = f"{self.number.normalize():f}"
            return f"{text} {self.parameter.unit}".strip()
        return "Yes" if self.yes else ""

    def __str__(self):
        return f"{self.parameter.name}: {self.display_value}"


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_security(sender, instance, created, **kwargs):
    if created:
        AccountSecurity.objects.get_or_create(user=instance)


# ---- Support Tickets (from Help Centre form) -----------------------------------------------

class SupportTicket(models.Model):
    """A support ticket created from the Help Centre contact form."""

    class Category(models.TextChoices):
        MPESA = "M-Pesa Payments & Escrow", "M-Pesa Payments & Escrow"
        BUYING = "Buying & Orders", "Buying & Orders"
        AUCTIONS = "Auctions & Bidding", "Auctions & Bidding"
        SELLING = "Selling & Campaigns", "Selling & Campaigns"
        DELIVERY = "Delivery & Safe Meetups", "Delivery & Safe Meetups"
        ACCOUNT = "Account, Watchlist & Disputes", "Account, Watchlist & Disputes"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        IN_PROGRESS = "in_progress", "In Progress"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="support_tickets",
    )
    category = models.CharField(max_length=50, choices=Category.choices, default=Category.BUYING)
    order_number = models.CharField(max_length=50, blank=True)
    mpesa_receipt = models.CharField(max_length=50, blank=True)
    phone_number = models.CharField(max_length=20)
    email = models.EmailField()
    description = models.TextField(max_length=2000)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.OPEN, db_index=True)
    staff_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Ticket #{self.pk} — {self.category} ({self.get_status_display()})"


# ---- IP Activity Log (for the admin monitoring dashboard) ---------------------------------

class IPActivityLog(models.Model):
    """Every security-relevant IP event: login attempts, registration, admin access."""

    class Event(models.TextChoices):
        LOGIN_SUCCESS = "login_success", "Login success"
        LOGIN_FAIL = "login_fail", "Login failed"
        LOGOUT = "logout", "Logout"
        REGISTER = "register", "Registration"
        SUSPICIOUS = "suspicious", "Suspicious activity"

    ip_hash = models.CharField(max_length=40, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="ip_activity",
    )
    username_attempted = models.CharField(max_length=150, blank=True)
    event = models.CharField(max_length=20, choices=Event.choices, db_index=True)
    path = models.CharField(max_length=200, blank=True)
    detail = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["ip_hash", "-created_at"]),
            models.Index(fields=["event", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.get_event_display()} @ {self.ip_hash[:8]}…"


# ---- Login/registration IP activity signals -----------------------------------------------

from django.contrib.auth.signals import (
    user_logged_in, user_logged_out, user_login_failed,
)


def _ip_hash(request):
    """Lazy wrapper — avoids a top-level import of security.ip_hash."""
    from .security import ip_hash
    return ip_hash(request)


def _limited(request, name, limit, seconds):
    """Lazy wrapper — avoids a top-level import of throttle.limited."""
    from .throttle import limited
    return limited(request, name, limit, seconds)


@receiver(user_logged_in)
def _record_login_success(sender, request, user, **kwargs):
    if not request:
        return
    try:
        IPActivityLog.objects.create(
            ip_hash=_ip_hash(request),
            user=user,
            event=IPActivityLog.Event.LOGIN_SUCCESS,
            path=request.path[:200],
        )
    except Exception:
        pass  # never break login because of an activity-log write


@receiver(user_logged_out)
def _record_logout(sender, request, user, **kwargs):
    if not request or not user:
        return
    try:
        IPActivityLog.objects.create(
            ip_hash=_ip_hash(request),
            user=user,
            event=IPActivityLog.Event.LOGOUT,
            path=request.path[:200],
        )
    except Exception:
        pass


@receiver(user_login_failed)
def _record_login_fail(sender, credentials, request, **kwargs):
    if not request:
        return
    try:
        # Cap at 30 failed-login rows per minute per session — stops brute-force log flooding
        if _limited(request, "ipfail_log", 30, 60):
            return
        IPActivityLog.objects.create(
            ip_hash=_ip_hash(request),
            username_attempted=(credentials.get("username") or "")[:150],
            event=IPActivityLog.Event.LOGIN_FAIL,
            path=request.path[:200],
        )
    except Exception:
        pass

class BlockedIP (models.Model):
        """A hashed IP address that is blocked from accessing the site."""
        
        
        ip_hash = models.CharField(max_length=40, unique=True, db_index=True)
        reason = models.CharField(max_length=200, blank=True)
        blocked_by= models.ForeignKey(
            settings.AUTH_USER_MODEL, null=True, blank=True,
            on_delete=models.SET_NULL, related_name="+",
        )
        blocked_at = models.DateTimeField(default=timezone.now)
        expires_at = models.DateTimeField(
            null=True, blank=True,
            help_text="leave empty for a permanent block.",
        )
        is_active = models.BooleanField(default=True, db_index=True)

        class Meta:
            ordering = ["-blocked_at"]

        def __str__(self):
            return f"Blocked {self.ip_hash[:12]}..." + ("" if self.is_active else " (inactive)")

        @property
        def is_current(self):
            if not self.is_active:
                    return False
            return self.expires_at is None or self.expires_at > timezone.now()