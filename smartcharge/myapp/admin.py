from django import forms
from django.contrib import admin, messages

from .station_payment import request_session_cancel
from django.db.models import Q
from django.utils import timezone

from .device_identity import device_is_online
from .models import ChargerDevice, ChargingSession, ChargingStation, StationTransfer

admin.site.site_header = "Quản trị SmartCharge"
admin.site.site_title = "SmartCharge Administration"
admin.site.index_title = "Quản trị hệ thống SmartCharge"
admin.site.site_url = "/dashboard/devices/"


@admin.register(ChargerDevice)
class ChargerDeviceAdmin(admin.ModelAdmin):
    list_display = ("device_id", "station", "running_version", "last_seen_at")
    fields = list_display
    readonly_fields = list_display
    list_select_related = ("station",)
    search_fields = ("device_id", "station__name")
    ordering = ("device_id",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ConnectedDeviceChoice(forms.ModelChoiceField):
    def label_from_instance(self, device):
        status = "Online" if device_is_online(device, self.now) else "Offline"
        return f"{device.device_id} ({status})"


class ChargingStationForm(forms.ModelForm):
    device = ConnectedDeviceChoice(
        label="Mã thiết bị", queryset=ChargerDevice.objects.none(), to_field_name="device_id",
        help_text="Chọn mã MQTT chính xác từ thiết bị đã gửi bản tin về web.",
    )

    class Meta:
        model = ChargingStation
        fields = ("device", "name")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        available = Q(station__isnull=True)
        if self.instance.pk:
            available |= Q(station=self.instance)
            if self.instance.device_id:
                self.initial["device"] = self.instance.device.device_id
        self.fields["device"].queryset = ChargerDevice.objects.filter(
            available, Q(last_seen_at__isnull=False) | Q(last_heartbeat_at__isnull=False),
        ).order_by("device_id")
        self.fields["device"].now = timezone.now()


@admin.register(ChargingStation)
class ChargingStationAdmin(admin.ModelAdmin):
    form = ChargingStationForm
    list_display = ("name", "mqtt_device_id")
    list_select_related = ("device",)
    search_fields = ("name", "device__device_id")

    @admin.display(description="Mã thiết bị", ordering="device__device_id")
    def mqtt_device_id(self, obj):
        return obj.device.device_id if obj.device_id else None

    def save_model(self, request, obj, form, change):
        obj.charging_enabled = True
        super().save_model(request, obj, form, change)


@admin.register(ChargingSession)
class ChargingSessionAdmin(admin.ModelAdmin):
    list_display = ("id", "device_id_str", "port_no", "amount_vnd", "status", "energy_wh", "last_report_reason", "created_at")
    list_filter = ("status", "device", "port_no")
    ordering = ("-created_at",)

    actions = ("cancel_esp_sessions",)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and hasattr(obj, "paymentorder"):
            return False
        return super().has_delete_permission(request, obj)

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    @admin.action(description="Hủy phiên trên ESP và giải phóng trụ", permissions=["delete"])
    def cancel_esp_sessions(self, request, queryset):
        count = sum(request_session_cancel(session_id) for session_id in queryset.values_list("pk", flat=True))
        if count:
            self.message_user(request, f"Đã gửi yêu cầu hủy {count} phiên. Web chờ xác nhận từ ESP.")
        else:
            self.message_user(request, "Không có phiên đang giữ trụ để hủy.", level=messages.WARNING)





@admin.register(StationTransfer)
class StationTransferAdmin(admin.ModelAdmin):
    list_display = ("transaction_id", "order", "amount_vnd", "result", "received_at")
    list_filter = ("result",)
    search_fields = ("=transaction_id", "order__code")
    readonly_fields = ("transaction_id", "order", "amount_vnd", "result", "received_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
