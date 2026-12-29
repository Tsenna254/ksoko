from django.contrib import admin
from django.db.models import Count, F, Sum
from django.db.models.functions import Coalesce
from django.utils.html import format_html
from django.utils import timezone
from django.shortcuts import render
import csv
from django.http import HttpResponse

from . import audit
from . import emailer
from .models import FilterOption, FilterParameter, ListingAttribute

from .models import (Bid, Campaign, CampaignEntry, CartItem, Category, Dispute, Listing, ListingImage, MediaAsset, Order,
                     PageView, Payment, Refund, Review, SearchEvent, SiteSettings, Watch, )
from .models import IPActivityLog, KnownIP, BlockedIP 


def export_as_csv(modeladmin, request, queryset):
    """Admin action: export the selected rows to a csv file."""
    model = modeladmin.model
    fields = getattr(modeladmin, "export_fields", None) or [f.name for f in model._meta.fields]

    def get_value(obj, path):
        val = obj
        for part in path.split("__"):
            val = getattr(val, part, None)
            if val is None:
                break
        return "" if val is None else str(val)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{model._meta.model_name}.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow([f.split("__")[-1].replace("_"," ").title() for f in fields])
    for obj in queryset:
        writer.writerow([get_value(obj, f) for f in fields])
    return response

export_as_csv.short_description = "Export selected to CSV"

        


class ListingAttributeInline(admin.TabularInline):
    model = ListingAttribute
    extra = 0
    fields = ("parameter", "option", "number", "yes")


class ListingImageInline(admin.TabularInline):
    model = ListingImage
    extra = 0


class SubcategoryInline(admin.TabularInline):
    model = Category
    fk_name = "parent"
    fields = ("name",)
    extra = 3
    verbose_name = "sub category"
    verbose_name_plural = "sub categories"


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name_in_tree", "parent", "slug", "listing_count")
    list_filter = (("parent", admin.RelatedOnlyFieldListFilter),)
    search_fields = ("name", "parent__name")
    fields = ("name", "parent", "image", "slug")
    inlines = [SubcategoryInline]
    ordering = (Coalesce("parent__name", "name"), F("parent").asc(nulls_first=True), "name")

    def get_queryset(self, request):
        return Category.objects.select_related("parent").annotate(n_listings=Count("listings"))

    def get_inline_instances(self, request, obj=None):
        if obj is not None and obj.parent_id:
            return []
        return super().get_inline_instances(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "parent":
            kwargs["queryset"] = Category.objects.top()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description="Category", ordering="name")
    def name_in_tree(self, obj):
        return f"\u2003\u21b3 {obj.name}" if obj.parent_id else obj.name

    @admin.display(description="Listings")
    def listing_count(self, obj):
        return obj.n_listings


@admin.register(Listing)
class ListingAdmin(admin.ModelAdmin):
    list_display = ("title", "seller", "category", "listing_type", "price", "status", "created_at")
    list_filter = ("status", "listing_type", "category")
    search_fields = ("title", "seller__username")
    inlines = [ListingImageInline, ListingAttributeInline]
    actions = [export_as_csv]
    export_fields = (
        "id", "title","seller__username", "category__name",
        "listing_type", "condition", "price", "original_price",
        "quantity", "status", "created_at", "ends_at",
    )


admin.site.register(Bid)
admin.site.register(Watch)


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("id", "tracking_number", "title", "buyer", "seller", "status", "total", "created_at")
    list_filter = ("status", "source", "created_at")
    search_fields = ("title", "tracking_number", "waybill_number", "buyer__username", "seller__username")
    readonly_fields = ("tracking_number",)
    actions = [export_as_csv]
    export_fields = (
        "id", "tracking_number", "title", "buyer__username", "seller__username",
        "status", "amount", "delivery_fee", "total", "created_at", "completed_at",
        "shipped_at", "waybill_number", "payment__reference", "payment__method",
        "payment__status",
    )


@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = ("listing", "reviewer", "seller", "product_rating", "seller_rating", "created_at")
    list_filter = ("product_rating", "seller_rating")


@admin.register(PageView)
class PageViewAdmin(admin.ModelAdmin):
    list_display = ("path", "user", "listing", "created_at")
    date_hierarchy = "created_at"


@admin.action(description="Confirm selected payments (complete the orders)")
def confirm_payments(modeladmin, request, queryset):
    done = 0
    for p in queryset:
        if p.confirm(request.user):
            audit.log(request, "payment.confirm", p.reference, "via Django admin")
            done += 1
    modeladmin.message_user(request, f"{done} payment(s) confirmed.")


@admin.action(description="Reject selected payments (return stock)")
def reject_payments(modeladmin, request, queryset):
    done = sum(1 for p in queryset if p.release(Payment.Status.REJECTED, f"Rejected by {request.user.username}"))
    modeladmin.message_user(request, f"{done} payment(s) rejected.")

@admin.action(description="Refund selected payments (opens refund form)")
def refund_payments(modeladmin, request, queryset):
    from django.http import HttpResponseRedirect
    from django.urls import reverse

    #only CONFIRMED payments are refundable
    eligible = queryset.filter(status=Payment.Status.CONFIRMED)
    if not eligible.exists():
        modeladmin.message_user(request, "No confirmed payments in the selection.", level="warning" )
        return None

    pk_list = ",".join(str(pk) for pk in eligible.values_list("pk", flat=True)) 
    
    return HttpResponseRedirect(reverse("admin:payment_refund_form") + f"?ids={pk_list}")




@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "purpose", "method", "amount", "status", "provider_ref", "created_at")
    list_filter = ("status", "method", "purpose")
    search_fields = ("reference", "provider_ref", "user__username", "phone")
    readonly_fields = ("reference", "created_at", "paid_at", "confirmed_at", "confirmed_by")
    actions = [confirm_payments, reject_payments, refund_payments, export_as_csv]
    export_fields = (
        "reference", "user__username", "user__email", "purpose", "method",
        "amount", "status", "provider_ref", "phone", "created_at",
        "paid_at", "confirmed_at", "confimed_by__usename",
    )

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        custom = [
            path(
                "refund/",
                self.admin_site.admin_view(self._refund_form_view),
                name="payment_refund_form",
            ),
        ]
        return custom + urls
    def _refund_form_view(self, request):
        from django.shortcuts import render, redirect
        from django.contrib import messages
        from django.utils import timezone
        from .forms import RefundForm
        from .models import Dispute

        ids = request.GET.get("ids", "")
        pk_list = [int(x) for x in ids.split(",") if x.isdigit()]
        payments = list(Payment.objects.filter(pk__in=pk_list, status=Payment.Status.CONFIRMED))
        if not payments:
            messages.warning(request, "No confirmed payments found.")
            return redirect("admin:market_payment_changelist")

        if request.method == "POST":
            form = RefundForm(request.POST)
            if form.is_valid():
                data = form.cleaned_data
                assert isinstance(data, dict), f"cleaned_data is {type(data).__name__}:{data!r}"
                for p in payments:
                    already = p.refunds.aggregate(t=Sum("amount"))["t"] or 0
                    amount = min(p.amount, p.amount - already)
                    refund, err = p.refund(
                        amount=amount,
                        reason=data["reason"],
                        detail=data["detail"],
                        staff=request.user,
                        mpesa_refund_ref=data["mpesa_refund_ref"],
                        refund_phone=data["refund_phone"],
                        restocked=data["restocked"],
                    )
                    if err:
                        messages.error(request, f"{p.reference}: {err}")
                    else:
                        audit.log(request, "payment.refund", p.reference, f"KES {amount}")

                # Mark the selected disputes as resolved
                dispute_ids = request.session.pop("refund_dispute_ids", [])
                if dispute_ids:
                    resolved_disputes = list(
                        Dispute.objects.filter(
                            pk__in=dispute_ids,
                            status__in=[Dispute.Status.OPEN, Dispute.Status.UNDER_REVIEW],
                        ).select_related("buyer", "order", "order__seller")
                    )
                    now = timezone.now()
                    for d in resolved_disputes:
                        d.status = Dispute.Status.RESOLVED_REFUND
                        d.resolution_note = data["detail"]
                        d.resolution_amount = d.order.amount if d.order else None
                        d.resolved_by = request.user
                        d.resolved_at = now
                        d.save(update_fields=[
                            "status", "resolution_note", "resolution_amount",
                            "resolved_by", "resolved_at",
                        ])
                        emailer.notify_dispute_resolved(d, request.build_absolute_uri("/"))

                messages.success(request, f"{len(payments)} payment(s) refunded.")

                return redirect("admin:market_payment_changelist")

        else:
                form = RefundForm()

        return render(request, "admin/market/payment/refund_form.html",{
                **self.admin_site.each_context(request),
                "title": "Refund payments",
                "payments": payments,
                "form": form,
                "opts": Payment._meta,
            })
            



admin.site.register(CartItem)

@admin.register(Refund)
class RefundAdmin(admin.ModelAdmin):
    list_display = ("refunded_at", "payment", "amount", "reason", "refunded_by", "mpesa_refund_ref", "restocked")
    list_filter = ("reason", "restocked", "refunded_at")
    search_fields = ("payment_reference", "mpesa_refund_ref", "detail")
    readonly_fields = [f.name for f in Refund._meta.fields]
    date_hierarchy = "refunded_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj = None):
        return False

    def has_delete_permission(self, request, obj = None):
        return False



@admin.register(SiteSettings)
class SiteSettingsAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return not SiteSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False
admin.site.register(MediaAsset)
admin.site.register(CampaignEntry)


@admin.register(Campaign)
class CampaignAdmin(admin.ModelAdmin):
    list_display = ("name", "discount_percent", "starts_at", "ends_at", "is_published")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(SearchEvent)
class SearchEventAdmin(admin.ModelAdmin):
    list_display = ("query", "user", "results", "created_at")
    search_fields = ("query", "user__username")
    date_hierarchy = "created_at"

    def changelist_view(self, request, extra_context = None):
        if not request.GET:
            return self._dashboard_view(request)
        return super().changelist_view(request, extra_context)
    def _dashboard_view(self, request,):
        from datetime import timedelta
        from django.db.models import Avg, Count, Max, Q
        from django.db.models.functions import Lower,TruncDate
        from django.utils import timezone
        from .models import SearchEvent, Order

        now = timezone.now()
        day30 = now - timedelta(days=30)
        base = SearchEvent.objects.filter(created_at__gte=day30)

        zero_results = list(
            base.filter(results=0)
            .annotate(q=Lower("query"))
            .values("q")
            .annotate(n=Count("id"), last=Max("created_at"))
            .order_by("-n")[:30]
        )

        top_queries =list(
            base.annotate(q=Lower("query"))
            .values("q")
            .annotate(n=Count("id"), avg_results=Avg("results"))
            .order_by("-n")[:30]
        )
        repeated = list(
            base.exclude(visitor_id="")
            .annotate(q=Lower("query"))
            .values("visitor_id", "q")
            .annotate(n=Count("id"), last=Max("created_at"))
            .filter(n__gte=3)
            .order_by("-n")[:20]
        )
        volume = list(
            base.annotate(day=TruncDate("created_at"))
            .values("day")
            .annotate(n=Count("id"))
            .order_by("-n")[:20]
        )
        logged_events = list(base.exclude(user=None).order_by("-created_at")[:200])
        converted = 0
        for s in logged_events:
            if Order.objects.filter(
                buyer=s.user,
                created_at__gte=s.created_at,
                created_at__lte=s.created_at + timedelta(minutes=30),
                ).exists():
                converted += 1

        conv_rate = round(converted / len(logged_events) * 100, 1) if logged_events else 0.0

        context = {
            **self.admin_site.each_context(request),
            "title": "Search analytics",
            "zero_results": zero_results,
            "top_queries": top_queries,
            "repeated": repeated,
            "volume": volume,
            # "by_category": by_category,
            # "mix": mix,
            "conv_rate": conv_rate,
            "conv_n": len(logged_events),  
            "opts": SearchEvent._meta,
            "app_label": SearchEvent._meta.app_label,}
        return render(request, "admin/market/search_analytics_dashboard.html", context)
    

from .models import AccountSecurity, AuditLog  # noqa: E402


@admin.register(AccountSecurity)
class AccountSecurityAdmin(admin.ModelAdmin):
    list_display = ("user", "business_status", "total_sales_volume", "fraud_alert", "ban_status", "is_super_vendor")
    list_filter = ("is_potential_fraud", "business_status", "is_banned", "is_super_vendor")
    search_fields = ("user__username", "user__email", "business_name")
    list_editable = ("is_super_vendor",)
    readonly_fields = ("total_sales_volume", "super_vendor_since")
    actions = ["grant_super_vendor", "revoke_super_vendor", "approve_business", "clear_fraud_flag", "ban_users", "unban_users", export_as_csv]
    export_fields = (
        "user__username", "user__email", "email_verified", "business_status",
        "business_name", "business_reg_number", "total_sales_volume",
        "is_super_vendor", "is_potential_fraud", "is_banned",
        "banned_reason", 'banned_at', "super_vendor_since",
    )

    @admin.display(description="Fraud Alert")
    def fraud_alert(self, obj):
        if obj.is_potential_fraud:
            return format_html(
                '<span style="background: #F8D9D6; color: #7A1912; padding: 4px 8px; border-radius: 4px; font-weight: bold; font-size: 12px;">⚠️ Network Fraud</span>'
            )
        return format_html('<span style="color: #888;">-</span>')

    @admin.display(description="Ban state")
    def ban_status(self,obj):
        if obj.is_banned:
            return format_html(
                '<span style="background: #F8D9D6; color: #7A1912; padding: 4px 8px; '
                'border-radius: 4px; font-weight: bold; font-size: 12px;">🚫 Banned</span>'
            )
        return format_html('<span style="color: #888;">active</span>')

    @admin.action(description="Grant super vendor privilege")
    def grant_super_vendor(self, request, queryset):
        n = 0
        for sec in queryset:
            if not sec.is_super_vendor:
                sec.grant_super_vendor()
                audit.log(request, "vendor.grant_super", sec.user.username)
                n += 1
        self.message_user(request, f"{n} vendor(s) granted super vendor privilege.")

    @admin.action(description="Revoke super vendor privilege")
    def revoke_super_vendor(self, request, queryset):
        n = 0
        for sec in queryset:
            if sec.is_super_vendor:
                sec.revoke_super_vendor()
                audit.log(request, "vendor.revoke_super", sec.user.username)
                n += 1
        self.message_user(request, f"{n} vendor(s) revoked.")

    @admin.action(description="Approve selected business registrations")
    def approve_business(self, request, queryset):
        n = 0
        for sec in queryset:
            if sec.business_status == AccountSecurity.BusinessStatus.PENDING:
                sec.business_status = AccountSecurity.BusinessStatus.VERIFIED
                sec.save(update_fields=["business_status"])
                audit.log(request, "vendor.business_approved", sec.user.username)
                n += 1
        self.message_user(request, f"{n} business account(s) approved.")

    @admin.action(description="Clear 'Potential Fraud' flag")
    def clear_fraud_flag(self, request, queryset):
        updated = queryset.update(is_potential_fraud=False)
        self.message_user(request, f"{updated} account(s) marked as safe.")


    @admin.action(description="🚫 Ban selected users")
    def ban_users(self, request, queryset):
        n=0
        for sec in queryset.exclude(is_banned=True):
            sec.ban(staff=request.user, reason="Banned via Django admin")
            audit.log(request, "vendor.ban", sec.user.username)
            n += 1

        self.message_user(
            request,
            f"{n} user(s) banned. Active listings ended, unpaid orders cancelled.",
        )

    @admin.action(description="✅ Unban selected users")
    def unban_users(self, request, queryset):
        n = 0
        for sec in queryset.filter(is_banned=True):
            sec.unban()
            audit.log(request, "vendor.unban", sec.user.username)
            n += 1
        self.message_user(request, f"{n} user(s) unbanned.")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor", "action", "target", "detail")
    list_filter = ("action",)
    readonly_fields = [f.name for f in AuditLog._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


from .models import OutboundEmail  # noqa: E402


@admin.register(OutboundEmail)
class OutboundEmailAdmin(admin.ModelAdmin):
    list_display = ("created_at", "kind", "to_email", "status", "attempts", "sent_at", "last_error")
    list_filter = ("status", "kind")
    search_fields = ("to_email",)
    exclude = ("body_text", "body_html")
    readonly_fields = [f.name for f in OutboundEmail._meta.fields if f.name not in ("body_text", "body_html")]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


from .models import ListingFee  # noqa: E402


@admin.register(ListingFee)
class ListingFeeAdmin(admin.ModelAdmin):
    list_display = ("listing", "seller", "covers_value", "percent", "amount", "status", "paid_at")
    list_filter = ("status",)
    readonly_fields = [f.name for f in ListingFee._meta.fields]
    actions = [export_as_csv]

    def has_add_permission(self, request):
        return False


from django import forms as djforms  # noqa: E402


class FilterOptionInline(admin.TabularInline):
    model = FilterOption
    extra = 3
    fields = ("value", "sort_order", "logo", "categories")
    filter_horizontal = ("categories",)


class FilterParameterAdminForm(djforms.ModelForm):
    quick_options = djforms.CharField(
        label="Quick add options", required=False,
        widget=djforms.Textarea(attrs={"rows": 5, "placeholder": "Samsung\nApple\nTecno\nInfinix"}),
        help_text="For 'Pick one from a list'. Type one option per line to add many at once. They're added when you save.",
    )

    class Meta:
        model = FilterParameter
        fields = "__all__"

    def clean_name(self):
        return (self.cleaned_data.get("name") or "").strip()


@admin.register(FilterParameter)
class FilterParameterAdmin(admin.ModelAdmin):
    form = FilterParameterAdminForm
    list_display = ("name", "kind", "unit", "where", "required", "show_in_filter", "is_active", "sort_order")
    list_editable = ("is_active", "show_in_filter", "sort_order")
    list_filter = ("kind", "is_active", "categories")
    search_fields = ("name",)
    filter_horizontal = ("categories",)
    inlines = [FilterOptionInline]
    fieldsets = (
        (None, {"fields": ("name", "kind", "unit", "quick_options")}),
        ("Where it applies", {"fields": ("categories",)}),
        ("Behaviour", {"fields": ("required", "show_in_filter", "is_active", "sort_order")}),
    )

    @admin.display(description="Applies to")
    def where(self, obj):
        names = [c.full_name for c in obj.categories.all()]
        return ", ".join(names) if names else "Every category"

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("categories__parent")

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        lines = [ln.strip()[:60] for ln in form.cleaned_data.get("quick_options", "").splitlines() if ln.strip()]
        if obj.kind == FilterParameter.Kind.CHOICE and lines:
            have = {o.value.lower() for o in obj.options.all()}
            order = obj.options.count()
            for value in dict.fromkeys(lines):
                if value.lower() not in have:
                    order += 1
                    FilterOption.objects.create(parameter=obj, value=value, sort_order=order)
                    have.add(value.lower())


@admin.register(FilterOption)
class FilterOptionAdmin(admin.ModelAdmin):
    list_display = ("value", "parameter", "sort_order", "logo_preview")
    list_filter = ("parameter", "categories")
    search_fields = ("value",)
    list_editable = ("sort_order",)
    filter_horizontal = ("categories",)

    @admin.display(description="Logo")
    def logo_preview(self, obj):
        if obj.logo:
            return format_html('<img src="{}" style="height: 40px; border-radius: 4px; object-fit: contain; background: #fff; padding: 2px;" />', obj.logo.url)
        return "No logo"


from .models import ChatMessage  # noqa: E402


@admin.register(ChatMessage)
class ChatMessageAdmin(admin.ModelAdmin):
    list_display = ("created_at", "order", "sender", "short_body", "read_at")
    search_fields = ("order__id", "sender__username", "body")
    readonly_fields = [f.name for f in ChatMessage._meta.fields]

    @admin.display(description="Message")
    def short_body(self, obj):
        return obj.body[:80]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    # --- Dashboard on clean entry ---
    def changelist_view(self, request, extra_context=None):
        if not request.GET:
            return self._dashboard_view(request)
        return super().changelist_view(request, extra_context)

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        custom = [
            path(
                "chat/<int:order_id>/",
                self.admin_site.admin_view(self._conversation_drilldown_view),
                name="market_chatmessage_drilldown",
            ),
        ]
        return custom + urls

    def _dashboard_view(self, request):
        from datetime import timedelta
        from django.db.models import Count, Q
        from django.db.models.functions import ExtractHour, TruncDate
        from django.shortcuts import render
        from django.utils import timezone
        from .models import ChatMessage, Order

        now = timezone.now()
        day, week, month = now - timedelta(days=1), now - timedelta(days=7), now - timedelta(days=30)
        qs = ChatMessage.objects.all()

        stats = {
            "total": qs.count(),
            "last_24h": qs.filter(created_at__gte=day).count(),
            "last_7d": qs.filter(created_at__gte=week).count(),
            "last_30d": qs.filter(created_at__gte=month).count(),
            "unread": qs.filter(read_at__isnull=True).count(),
            "active_conversations_7d": Order.objects.filter(
                chat_messages__created_at__gte=week
            ).distinct().count(),
        }

        top_conversations = list(
            Order.objects.filter(chat_messages__created_at__gte=month)
            .annotate(msg_count=Count("chat_messages"))
            .select_related("buyer", "seller", "listing")
            .order_by("-msg_count")[:20]
        )

        daily_volume = list(
            qs.filter(created_at__gte=month)
            .annotate(day=TruncDate("created_at"))
            .values("day")
            .annotate(n=Count("id"))
            .order_by("-day")
        )

        peak_hours = list(
            qs.filter(created_at__gte=month)
            .annotate(hour=ExtractHour("created_at"))
            .values("hour")
            .annotate(n=Count("id"))
            .order_by("-n")[:24]
        )

        # Response-time medians from message pairs inside the top conversations.
        buyer_to_seller, seller_to_buyer = [], []
        for order in top_conversations[:50]:
            messages = list(order.chat_messages.select_related("sender").order_by("id"))
            for i in range(1, len(messages)):
                prev, cur = messages[i - 1], messages[i]
                if prev.sender_id == cur.sender_id:
                    continue
                delta_min = (cur.created_at - prev.created_at).total_seconds() / 60
                if cur.sender_id == order.seller_id:
                    buyer_to_seller.append(delta_min)
                elif cur.sender_id == order.buyer_id:
                    seller_to_buyer.append(delta_min)

        def _median(vals):
            if not vals:
                return None
            vals = sorted(vals)
            n = len(vals)
            return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

        stats["response_buyer_to_seller_min"] = _median(buyer_to_seller)
        stats["response_seller_to_buyer_min"] = _median(seller_to_buyer)
        stats["response_sample_b2s"] = len(buyer_to_seller)
        stats["response_sample_s2b"] = len(seller_to_buyer)

        suspicious = list(
            qs.filter(created_at__gte=month).filter(
                Q(body__iregex=r"\b0\d{9,10}\b") |          # Kenyan phone
                Q(body__iregex=r"\S+@\S+") |                # email
                Q(body__iregex=r"whatsapp|telegram|wa\.me|t\.me|call me")
            ).order_by("-created_at")[:20]
        )

        context = {
            **self.admin_site.each_context(request),
            "title": "Chat analytics",
            "stats": stats,
            "top_conversations": top_conversations,
            "daily_volume": daily_volume,
            "peak_hours": peak_hours,
            "suspicious": suspicious,
            "opts": ChatMessage._meta,
            "app_label": ChatMessage._meta.app_label,
        }
        return render(request, "admin/market/chat_analytics_dashboard.html", context)

    def _conversation_drilldown_view(self, request, order_id):
        from django.shortcuts import render, get_object_or_404
        from .models import Order

        order = get_object_or_404(
            Order.objects.select_related("buyer", "seller", "listing"),
            pk=order_id,
        )
        messages = list(order.chat_messages.select_related("sender").order_by("id"))

        timeline = []
        prev = None
        for m in messages:
            delta_min = None
            if prev is not None:
                delta_min = round((m.created_at - prev.created_at).total_seconds() / 60, 1)
            timeline.append({
                "msg": m,
                "delta_min": delta_min,
                "is_buyer": m.sender_id == order.buyer_id,
            })
            prev = m

        context = {
            **self.admin_site.each_context(request),
            "title": f"Chat — order #{order.pk}",
            "order": order,
            "timeline": timeline,
            "opts": ChatMessage._meta,
            "app_label": ChatMessage._meta.app_label,
        }
        return render(request, "admin/market/chat_analytics_drilldown.html", context)


from .models import SupportTicket  # noqa: E402


@admin.register(SupportTicket)
class SupportTicketAdmin(admin.ModelAdmin):
    list_display = ("id", "category", "email", "phone_number", "status", "created_at")
    list_filter = ("status", "category")
    search_fields = ("email", "phone_number", "order_number", "mpesa_receipt", "description")
    readonly_fields = ("user", "category", "order_number", "mpesa_receipt", "phone_number",
                       "email", "description", "created_at", "updated_at")
    list_editable = ("status",)

    fieldsets = (
        ("Ticket details", {"fields": ("category", "order_number", "mpesa_receipt",
                                        "phone_number", "email", "description")}),
        ("Status", {"fields": ("status", "staff_notes")}),
        ("Metadata", {"fields": ("user", "created_at", "updated_at")}),
    )

    def has_add_permission(self, request):
        return False
    
from .models import IPActivityLog  # noqa: E402


@admin.register(IPActivityLog)
class IPActivityLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "event", "ip_short", "user", "username_attempted", "path")
    list_filter = ("event", "created_at")
    search_fields = ("ip_hash", "username_attempted", "user__username", "path")
    date_hierarchy = "created_at"
    readonly_fields = [f.name for f in IPActivityLog._meta.fields]
    list_per_page = 100

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description="IP (hashed)")
    def ip_short(self, obj):
        return (obj.ip_hash[:12] + "…") if obj.ip_hash else "-"

    # --- Dashboard replaces the default changelist on clean entry ---
    def changelist_view(self, request, extra_context=None):
        if not request.GET:
            return self._dashboard_view(request)
        return super().changelist_view(request, extra_context)

    def _dashboard_view(self, request):
        from datetime import timedelta
        from django.db.models import Count, Q
        from django.shortcuts import render
        from django.utils import timezone

        now = timezone.now()
        day, week, month = now - timedelta(days=1), now - timedelta(days=7), now - timedelta(days=30)
        qs = IPActivityLog.objects.all()
        today_qs = qs.filter(created_at__gte=day)
        week_qs = qs.filter(created_at__gte=week)

        stats = {
            "unique_ips_24h": today_qs.exclude(ip_hash="").values("ip_hash").distinct().count(),
            "unique_ips_7d": week_qs.exclude(ip_hash="").values("ip_hash").distinct().count(),
            "unique_ips_30d": qs.filter(created_at__gte=month).exclude(ip_hash="").values("ip_hash").distinct().count(),
            "logins_24h": today_qs.filter(event=IPActivityLog.Event.LOGIN_SUCCESS).count(),
            "fails_24h": today_qs.filter(event=IPActivityLog.Event.LOGIN_FAIL).count(),
            "total_events_7d": week_qs.count(),
        }

        top_ips = list(
            week_qs.exclude(ip_hash="")
            .values("ip_hash")
            .annotate(
                total=Count("id"),
                fails=Count("id", filter=Q(event=IPActivityLog.Event.LOGIN_FAIL)),
                logins=Count("id", filter=Q(event=IPActivityLog.Event.LOGIN_SUCCESS)),
                users=Count("user", distinct=True),
            )
            .order_by("-total")[:25]
        )

        suspicious = list(
            today_qs.filter(event=IPActivityLog.Event.LOGIN_FAIL).exclude(ip_hash="")
            .values("ip_hash")
            .annotate(fails=Count("id"), attempts=Count("username_attempted", distinct=True))
            .filter(fails__gte=3)
            .order_by("-fails")[:20]
        )

        recent_fails = list(
            today_qs.filter(event=IPActivityLog.Event.LOGIN_FAIL)
            .exclude(ip_hash="").order_by("-created_at")[:30]
        )

        context = {
            **self.admin_site.each_context(request),
            "title": "IP Activity Monitoring",
            "stats": stats,
            "top_ips": top_ips,
            "suspicious": suspicious,
            "recent_fails": recent_fails,
            "active_blocks": BlockedIP.objects.filter(is_active=True).order_by("-blocked_at")[:20],
            "active_blocks_count": BlockedIP.objects.filter(is_active=True).count(),
            "opts": IPActivityLog._meta,
            "app_label": IPActivityLog._meta.app_label,
        }
        return render(request, "admin/market/ip_activity_dashboard.html", context)

    def get_urls(self):
        from django.urls import path
        urls = super().get_urls()
        custom = [
            path(
                "ip/<str:ip_hash>/",
                self.admin_site.admin_view(self._drilldown_view),
                name="market_ipactivitylog_drilldown",
            ),
            path(
                "block/<str:ip_hash>/",
                self.admin_site.admin_view(self._block_ip_view),
                name="market_ipactivitylog_block",

            ),
            path(
                "block/<str:ip_hash>/",
                self.admin_site.admin_view(self._unblock_ip_view),
                name="market_ipactivitylog_unblock",
            ),
            path(
                "blocked/",
                self.admin_site.admin_view(self._blocked_list_view),
                name="market_ipactivitylog_blocked_list",
            ),

        ]
        return custom + urls

    def _drilldown_view(self, request, ip_hash):
        from datetime import timedelta
        from django.shortcuts import render
        from django.utils import timezone

        events = list(
            IPActivityLog.objects
            .filter(ip_hash=ip_hash)
            .select_related("user")
            .order_by("-created_at")[:200]
        )

        now = timezone.now()
        day, week = now - timedelta(days=1), now - timedelta(days=7)
        base_qs = IPActivityLog.objects.filter(ip_hash=ip_hash)

        summary = {
            "total": base_qs.count(),
            "last_24h": base_qs.filter(created_at__gte=day).count(),
            "last_7d": base_qs.filter(created_at__gte=week).count(),
            "unique_users": base_qs.exclude(user=None).values("user").distinct().count(),
            "failures": base_qs.filter(event=IPActivityLog.Event.LOGIN_FAIL).count(),
        }

        known_ips = list(
            KnownIP.objects.filter(ip_hash=ip_hash)
            .select_related("user").order_by("-last_seen")[:50]
        )

        context = {
            **self.admin_site.each_context(request),
            "title": f"IP activity — {ip_hash[:12]}…",
            "ip_hash": ip_hash,
            "events": events,
            "summary": summary,
            "known_ips": known_ips,
            "opts": IPActivityLog._meta,
            "app_label": IPActivityLog._meta.app_label,
        }
        return render(request, "admin/market/ip_activity_drilldown.html", context)
    
    def _block_ip_view(self, request, ip_hash):
        from django.http import HttpResponseRedirect
        from django.contrib import messages
        from django.urls import reverse
        from django.core.cache import cache
        from datetime import timedelta
        from django.utils import timezone

        if request.method != "POST":
            return HttpResponseRedirect(reverse("admin:market_ipactivitylog_changelist"))

        reason = request.POST.get("reason", "").strip()[:200]
        hours = request.POST.get ("hours", "")
        expires_at = None
        if hours and hours.isdigit():
            expires_at = timezone.now() + timedelta(hours=int(hours))

        BlockedIP.objects.update_or_create(
            ip_hash=ip_hash,
            defaults={
                "reason": reason,
                "blocked_by": request.user,
                "expires_at": expires_at,
                "is_active": True,
            },
        )

        cache.delete("blocked_ips")
        messages.success(request, f"IP {ip_hash[:12]}… blocked.")
        return HttpResponseRedirect(
            request.META.get("HTTP_REFERER") or reverse("admin:market_ipactivitylog_changelist")
        )

    def _unblock_ip_view(self, request, ip_hash):
        from django.http import HttpResponseRedirect
        from django.contrib import messages
        from django.urls import reverse
        from django.core.cache import cache

        if request.method !="POST":
            return HttpResponseRedirect(reverse("admin:market_ipactivitylog_changelist"))

        updated = BlockedIP.objects.filter(ip_hash=ip_hash).update(is_active=False)
        cache.delete("blocked_ips")
        if updated:
            messages.success (request, f"IP {ip_hash[:12]}... unblocked.")
        else:
            messages.warning(request, "That IP was not blocked.")
        return HttpResponseRedirect(
            request.META.get("HTTP_REFERER") or reverse("admin:market_ipactivitylog_changelist")
        )

    def _blocked_list_view(self, request):
        from django.shortcuts import render
        from django.utils import timezone


        now =  timezone.now()
        blocked = list(BlockedIP.objects.order_by("-blocked_at")[:200])
        active = [b for b in blocked if b.is_active and (b.expires_at is None or b.expires_at > now)]
        expired = [b for b in blocked if b.is_active and b.expires_at and b.expires_at <= now]


        context = {
            **self.admin_site.each_context(request),
            "title": "Blocked IPs",
            "active_blocks": active,
            "expired_blocks": expired,
            "opts": BlockedIP._meta,
            "app_label": BlockedIP._meta.app_label,
        }
        return render(request, "admin/market/ip_blocked_list.html", context)



@admin.register(BlockedIP)
class BlockedIPAdmin(admin.ModelAdmin):
    list_display = ("ip_short", "reason", "blocked_by", "blocked_at", "expires_at", "is_active")
    list_filter = ("is_active",)
    search_fields = ("ip_hash", "reason")
    readonly_fields = ("ip_hash", "blocked_by", "blocked_at")
    list_editable = ("is_active",)

    @admin.display(description="IP (hashed)")
    def ip_short(self, obj):
        return (obj.ip_hash[:12] + "...") if obj.ip_hash else "-"



@admin.register(Dispute)
class DisputeAdmin(admin.ModelAdmin):
    list_display = ("id", "order", "buyer", "reason", "status", "created_at", "resolved_at")
    list_filter = ("status", "reason", "created_at")
    search_fields = ("order__title", "buyer__username", "detail")
    readonly_fields = (
        "order", "buyer", "created_at", "updated_at",
        "seller_response", "seller_responded_at",
        )
    actions =["mark_under_review", "resolve_refund", "resolve_dismiss", "withdraw_dispute"]

    fieldsets=(
        ("Dispute", {"fields": ("order", "buyer", "reason", "detail", "evidence", "status")}),
        ("seller's response", {"fields": ("seller_response", "seller_responded_at")}),
        ("Resolution", {"fields": ("resolution_note", "resolution_amount", "resolved_by","resolved_at")}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    @admin.action(description="Mark as under review")
    def mark_under_review(self, request, queryset):
        n = queryset.filter(status=Dispute.Status.OPEN).update(status=Dispute.Status.UNDER_REVIEW)
        self.message_user(request, f"{n} dispute(s) marked under review.")

    @admin.action(description="Dismiss selected disputes")
    def resolve_dismiss(self, request, queryset):
        to_resolve = list(
            queryset.exclude(
                status__in=[
                    Dispute.Status.RESOLVED_REFUND,
                    Dispute.Status.RESOLVED_DISMISSED,
                    Dispute.Status.WITHDRAWN,
                ],
            )
        )
        now = timezone.now()
        for d in to_resolve:
            d.status = Dispute.Status.RESOLVED_DISMISSED
            d.resolution_note = "Dismissed after review."
            d.resolved_by = request.user
            d.resolved_at = now
            d.save(update_fields=["status", "resolution_note", "resolved_by", "resolved_at"])

        for d in to_resolve:
            emailer.notify_dispute_resolved(d, request.build_absolute_uri("/"))

        self.message_user(request, f"{len(to_resolve)} dispute(s) dismissed.")

    @admin.action(description="Withdraw (buyer cancelled)")
    def withdraw_dispute(self, request,queryset):
        n = queryset.update(status=Dispute.Status.WITHDRAWN)
        self.message_user(request, f"{n} dispute(s) marked withdrawn.")

    @admin.action(description="Resolve with refund - opens refund form")
    def resolve_refund(self, request, queryset):
        from django.http import HttpResponseRedirect
        from django.urls import reverse

        open_disputes = queryset.filter(
            status__in=[Dispute.Status.OPEN, Dispute.Status.UNDER_REVIEW]
        )
        payments = Payment.objects.filter(
            orders__in=[d.order_id for d in open_disputes],
            status=Payment.Status.CONFIRMED,
        ).distinct()
        if not payments.exists():
            self.message_user(request, "No confirmed Payments in the selected disputes.", level="warning")
            return None

        request.session["refund_dispute_ids"] = list(open_disputes.values_list("pk", flat=True))
        pk_list = ",".join(str(pk) for pk in payments.values_list("pk", flat=True))

        return HttpResponseRedirect(reverse("admin:payment_refund_form") + f"?ids={pk_list}")