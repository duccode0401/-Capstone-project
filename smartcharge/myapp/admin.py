from django import forms
from django.contrib import admin
from django.db import transaction

from .device_identity import ESP_DEVICE_ID
from .models import ChargerDevice, ChargingSession, ChargingStation, StationTransfer

admin.site.site_header = "Quản trị SmartCharge"
admin.site.site_title = "SmartCharge Administration"
admin.site.index_title = "Quản trị hệ thống SmartCharge"
admin.site.site_url = "/dashboard/devices/"


class ChargerDeviceForm(forms.ModelForm):
    station = forms.ModelChoiceField(label="Gán trụ", queryset=ChargingStation.objects.none(), required=False)

    class Meta:
        model = ChargerDevice
        fields = ("name", "device_id", "station")
        labels = {"name": "Tên thiết bị", "device_id": "Mã thiết bị"}
        help_texts = {"device_id": "Ví dụ ESP_0001"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        stations = ChargingStation.objects.filter(device__isnull=True)
        if self.instance.pk:
            stations = stations | ChargingStation.objects.filter(device=self.instance)
            self.initial["station"] = stations.filter(device=self.instance).first()
        self.fields["station"].queryset = stations.order_by("name")

    def clean_device_id(self):
        device_id = self.cleaned_data["device_id"]
        if not ESP_DEVICE_ID.fullmatch(device_id):
            raise forms.ValidationError("Nhập mã theo định dạng ESP_0001.")
        return device_id


@admin.register(ChargerDevice)
class ChargerDeviceAdmin(admin.ModelAdmin):
    form = ChargerDeviceForm
    fields = ("name", "device_id", "station")
    list_display = ("device_id", "name", "station", "running_version", "last_seen_at")
    search_fields = ("device_id", "name")
    ordering = ("device_id",)

    def get_readonly_fields(self, request, obj=None):
        return ("device_id",) if obj else ()

    @transaction.atomic
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        previous = ChargingStation.objects.filter(device=obj)
        station = form.cleaned_data["station"]
        if station:
            previous = previous.exclude(pk=station.pk)
        previous.update(device=None, charging_enabled=False)
        if station:
            ChargingStation.objects.filter(pk=station.pk, device__isnull=True).update(device=obj)


class ChargingStationForm(forms.ModelForm):
    class Meta:
        model = ChargingStation
        fields = ("name", "device", "charging_enabled")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("charging_enabled") and not cleaned.get("device"):
            self.add_error("device", "Chọn thiết bị trước khi tích hợp sạc.")
        return cleaned


@admin.register(ChargingStation)
class ChargingStationAdmin(admin.ModelAdmin):
    form = ChargingStationForm
    list_display = ("name", "device", "charging_enabled")
    search_fields = ("name", "device__device_id")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "device":
            station_id = request.resolver_match.kwargs.get("object_id")
            devices = ChargerDevice.objects.filter(station__isnull=True)
            if station_id and station_id.isdecimal():
                devices = devices | ChargerDevice.objects.filter(station__pk=station_id)
            kwargs["queryset"] = devices.order_by("device_id")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(ChargingSession)
class ChargingSessionAdmin(admin.ModelAdmin):
    list_display = ("id", "device_id_str", "port_no", "amount_vnd", "status", "created_at")
    list_filter = ("status", "device", "port_no")
    ordering = ("-created_at",)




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
