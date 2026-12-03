"""JSON API. Every rule that matters (roles, validation, audit) is enforced here."""
import base64
import binascii
import datetime as dt
from datetime import timedelta
import contextlib
import json
import math
import re
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.conf import settings as django_settings
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import F, ProtectedError, Q, TextField
from django.db.models.functions import Cast
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from . import backup as backups
from . import logsize
from . import maintenance as maint
from . import photos
from . import models as m
from .catalog import load_catalog
from .models import Assignment, AuditEvent, Device, Employee, Incident, User, clean_username, suggest_username
from .registry import LISTS
from .tags import SCOPES
from .tags import conflict as tag_conflict
from .state import (assignment_json, device_json, employee_json, full_state, incident_json, list_item_json, log_json, sid,
                    me_json, password_policy_json, settings_json)

LOGIN_MAX_ATTEMPTS = 10
LOGIN_WINDOW_SECONDS = 15 * 60
PASSWORD_MAX_LENGTH = 128
MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")
TRI_VALUES = {"", "yes", "no"}
OS_NUMBER = re.compile(r"\d+(\.\d+){0,3}")  # an exact system version: "26.2.1"
UNIT_VALUES = {"GHz", "MHz", "GB", "MB", "TB", "MT/s", "Mbps", "Gbps"}
INCIDENT_TYPES = {"fault", "repair", "part", "maint", "loss"}
PREP_TASKS = ("wipe", "os", "update", "setup", "clean")  # the usual jobs before a device is handed out again
PREP_MAX = 30
CONDITIONS = {"good", "worn", "damaged"}
DISPOSALS = {"recycle", "sale", "donation", "lease"}
RETIRED = {Device.State.RETIRED, Device.State.LOST}


class ApiError(Exception):
    """`code` is an i18n key the interface shows in the viewer's language."""

    def __init__(self, code, status=400):
        super().__init__(code)
        self.code = code
        self.status = status


def endpoint(*methods, role="any", auth=True, allow_pending=False, form=False, during_maintenance=False, atomic=True):
    """Wraps a view: method check, maintenance, sign-in, role, JSON body, one transaction, errors."""

    def decorate(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if request.method not in methods:
                return JsonResponse({"error": "err_invalid"}, status=405)
            user = request.user
            if not during_maintenance:
                state = maint.current()
                if state is not None:  # a restore is replacing the data: nobody else may read or change it
                    return JsonResponse({"error": "maintenance", "maintenance": maint.info(state, user)}, status=503)
            if auth and not user.is_authenticated:
                return JsonResponse({"error": "err_auth"}, status=401)
            if auth and user.must_change_password and not allow_pending:
                return JsonResponse({"error": "err_must_change"}, status=403)
            if role == "edit" and user.rol == User.Role.READ or role == "admin" and user.rol != User.Role.ADMIN:
                return JsonResponse({"error": "err_forbidden"}, status=403)
            try:
                body = request.POST if form else json.loads(request.body or b"{}")  # form: file uploads
                if not form and not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return JsonResponse({"error": "err_invalid"}, status=400)
            try:
                with transaction.atomic() if atomic else contextlib.nullcontext():
                    result = view(request, body, *args, **kwargs)
            except ApiError as e:
                return JsonResponse({"error": e.code}, status=e.status)
            except ProtectedError:
                return JsonResponse({"error": "in_use_cant"}, status=409)
            except (IntegrityError, ValidationError):
                return JsonResponse({"error": "err_invalid"}, status=400)
            if isinstance(result, HttpResponse):  # files, such as backups
                return result
            return JsonResponse(result if result is not None else {})

        return wrapper

    return decorate


# ---- input helpers -----------------------------------------------------------


def text(body, key, max_len=300, required=False, error="err_invalid"):
    value = body.get(key)
    value = "" if value is None else str(value).strip()
    if required and not value:
        raise ApiError(error)
    if len(value) > max_len:
        raise ApiError("err_invalid")
    return value


def choice(body, key, allowed):
    value = body.get(key) or ""
    if not isinstance(value, str) or value not in allowed:  # a list or object is not one of the choices
        raise ApiError("err_invalid")
    return value


def date(body, key, default=None):
    value = body.get(key)
    if not value:
        return default
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        raise ApiError("err_invalid")


def number(body, key, minimum=0, maximum=None):
    value = body.get(key)
    if value in (None, ""):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ApiError("err_invalid")
    if not math.isfinite(value) or value < minimum or (maximum is not None and value > maximum):  # NaN, Infinity
        raise ApiError("err_invalid")
    return value


def money(body, key):
    try:
        value = Decimal(str(body.get(key) or 0))
    except InvalidOperation:
        raise ApiError("err_invalid")
    if not value.is_finite() or value < 0 or value >= Decimal("10000000000"):
        raise ApiError("err_invalid")
    return value


def fks(body, key, model):
    """Resolves a list of ids from the JSON (missing means none); every id must exist."""
    values = body.get(key) or []
    if not isinstance(values, list):
        raise ApiError("err_invalid")
    try:
        ids = {int(v) for v in values if v not in (None, "")}
    except (TypeError, ValueError):
        raise ApiError("err_invalid")
    found = list(model.objects.filter(pk__in=ids))
    if len(found) != len(ids):
        raise ApiError("err_invalid")
    return found


def fk(body, key, model):
    """Resolves an id from the JSON; '' or missing means no value."""
    value = body.get(key)
    if value in (None, ""):
        return None
    try:
        return model.objects.get(pk=int(value))
    except (TypeError, ValueError, model.DoesNotExist):
        raise ApiError("err_invalid")


def get_or_404(model, pk):
    try:
        return model.objects.select_for_update().get(pk=pk)
    except model.DoesNotExist:
        raise ApiError("err_not_found", 404)


def _diff(before, after):
    """[[field, before, after], ...] for each field whose value changed: shown in the activity log."""
    return [[k, before.get(k), v] for k, v in after.items() if before.get(k) != v]


# what each part of a device is called in the log; values that change on every report are left out
DEVICE_PARTS = {
    "tag": "tag", "nombre": "name", "serial": "serial", "typeId": "model", "modelId": "model", "customName": "model",
    "estado": "status", "loc": "loc", "compra": "purchase", "precio": "purchase", "proveedor": "purchase", "factura": "purchase",
    "garantia": "warranty", "garantiaExt": "warranty", "garantiaEnded": "warranty", "destino": "disposal", "wipeCert": "disposal",
    "notas": "notes", "cpuId": "cpu", "cpuRep": "cpu", "ramSize": "ram", "ramUnit": "ram", "ramGen": "ram", "ramSpeed": "ram",
    "ramSpeedUnit": "ram", "ramRep": "ram", "ramModules": "ram", "ramModSize": "ram", "ramModUnit": "ram", "ramForm": "ram",
    "gpuId": "gpu", "screen": "screen", "touch": "screen", "batHealth": "battery", "batCycles": "battery",
    "osFamily": "os", "osVerId": "os", "osEditionId": "os", "osDistroId": "os", "osNumber": "os", "oclp": "os",
    "oclpVersion": "os", "hackintosh": "os", "enc": "enc", "ad": "ad", "disks": "disks", "nics": "nics",
}


def _same_disks(disks):
    return [{k: v for k, v in d.items() if k != "checked"} for d in disks or []]  # the date drives were last read


def device_parts_changed(before, after):
    """The parts of a device that changed between two device_json(): ["status", "ram", ...], in form order."""
    out = []
    for key, part in DEVICE_PARTS.items():
        old, new = before.get(key), after.get(key)
        if key == "disks":
            old, new = _same_disks(old), _same_disks(new)
        if old != new and part not in out:
            out.append(part)
    return out


def audit(request, key, args=None, device=None):
    AuditEvent.objects.create(key=key, args=args or {}, device=device, user=request.user)
    logsize.enforce()  # within the size limit, if one is set (checked every few minutes)


def open_assignment(device):
    return device.assignments.filter(hasta__isnull=True).first()


def append_note(existing, note, sep):
    return existing + sep + note if existing else note


# ---- session -----------------------------------------------------------------


def _client_ip(request):
    return request.META.get("HTTP_X_FORWARDED_FOR", request.META.get("REMOTE_ADDR", "")).split(",")[0].strip()[:45]


def _throttle_key(request, email):
    return f"login:{_client_ip(request)}:{email}"


def login_email(identifier):
    """Sign-in takes an email address or a username: the email address it stands for ("" when unknown)."""
    identifier = str(identifier or "").strip().lower()[:254]
    if "@" in identifier or not identifier:
        return identifier
    return User.objects.filter(username=identifier).values_list("email", flat=True).first() or ""


# not in one transaction: a failed sign-in is recorded, although the request then answers with an error
@endpoint("POST", auth=False, atomic=False)
def session_login(request, body):
    email = login_email(body.get("email"))
    password = body.get("password") or ""
    typed = str(body.get("email") or "").strip().lower()[:254]
    key = _throttle_key(request, email or typed)
    if cache.get(key, 0) >= LOGIN_MAX_ATTEMPTS:
        raise ApiError("login_locked", 429)
    user = authenticate(request, username=email, password=str(password))  # also for unknown names: same timing
    if user is None:
        inactive = User.objects.filter(email=email, is_active=False).first() if email else None
        # who it was for: the account, when the name or address is one; what was typed, otherwise
        known = inactive or (User.objects.filter(email=email).first() if email else None)
        AuditEvent.objects.create(key="log_login_failed", user=known,
                                  args={"who": known.nombre if known else typed[:80], "ip": _client_ip(request)})
        if inactive and inactive.check_password(str(password)):
            raise ApiError("login_off", 403)
        cache.set(key, cache.get(key, 0) + 1, LOGIN_WINDOW_SECONDS)
        raise ApiError("login_err", 401)
    cache.delete(key)
    login(request, user)
    record_session(request, user)
    AuditEvent.objects.create(key="log_login", user=user, args={"name": user.nombre, "ip": _client_ip(request)})
    logsize.enforce()
    if user.must_change_password:  # nothing else until a new password is chosen
        return {"me": me_json(user), "settings": settings_json()}
    return {"me": me_json(user), "state": full_state(user)}


@endpoint("POST", allow_pending=True, during_maintenance=True)
def session_logout(request, body):
    if request.user.is_authenticated:
        audit(request, "log_logout", {"name": request.user.nombre})
        m.UserSession.objects.filter(session_key=request.session.session_key or "").delete()
    logout(request)


@endpoint("GET", auth=False, during_maintenance=True)
def bootstrap(request, body):
    """What the page needs at start-up, signed in or not."""
    state = maint.current()
    if state is not None:
        me = me_json(request.user) if request.user.is_authenticated else None
        return {"me": me, "settings": settings_json(), "maintenance": maint.info(state, request.user)}
    if request.user.is_authenticated:
        if request.user.must_change_password:
            return {"me": me_json(request.user), "settings": settings_json()}
        return {"me": me_json(request.user), "state": full_state(request.user)}
    out = {"me": None, "settings": settings_json()}
    if not User.objects.exists():
        required = _setup_token_required()
        out["setup"] = {"tokenRequired": required, "blocked": required and not django_settings.SETUP_TOKEN}
    return out


@endpoint("GET")
def state(request, body):
    return {"me": me_json(request.user), "state": full_state(request.user)}


# ---- devices -----------------------------------------------------------------


def ethernet_speed(speed, unit):
    """An Ethernet speed as it is shown: "1000 Gbps" (megabits typed with the unit left on Gbps; no Ethernet port is
    that fast) becomes 1 Gbps, and 1000 Mbps or more is written in Gbps (2500 Mbps -> 2.5 Gbps)."""
    if speed and ((unit == "Gbps" and speed > 100) or (unit == "Mbps" and speed >= 1000)):
        return round(speed / 1000, 1), "Gbps"
    return speed, unit


def _apply_device(device, b):
    old_tag = device.tag
    device.tag = text(b, "tag", 50, required=True, error="err_required")
    device.serial = text(b, "serial", 100, required=True, error="err_required")
    device.nombre = text(b, "nombre", 100)
    device.type = fk(b, "typeId", m.DeviceType)
    device.loc = fk(b, "loc", m.Location)
    if device.type is None or device.loc is None:
        raise ApiError("err_required")
    if device.type.uses_name:
        device.model, device.custom_name = None, text(b, "customName", 200)
    else:
        device.model, device.custom_name = fk(b, "modelId", m.DeviceModel), ""
        if device.model is None:
            raise ApiError("err_model_req")
        if device.model.type_id != device.type.pk:  # a model of another kind of device
            raise ApiError("err_invalid")

    device.cpu, device.cpu_rep = fk(b, "cpuId", m.Cpu), choice(b, "cpuRep", TRI_VALUES)
    device.ram_size, device.ram_unit = number(b, "ramSize"), choice(b, "ramUnit", UNIT_VALUES | {""}) or "GB"
    device.ram_gen = fk(b, "ramGen", m.RamGeneration)
    device.ram_speed, device.ram_speed_unit = number(b, "ramSpeed"), choice(b, "ramSpeedUnit", UNIT_VALUES | {""}) or "MT/s"
    device.ram_rep = choice(b, "ramRep", TRI_VALUES)
    replaceable = device.ram_rep == "yes"
    device.ram_modules = int(number(b, "ramModules", 1, 64) or 0) or None if replaceable else None
    device.ram_mod_size = number(b, "ramModSize") if replaceable else None
    device.ram_mod_unit = choice(b, "ramModUnit", UNIT_VALUES | {""}) or "GB"
    device.ram_form = fk(b, "ramForm", m.RamFormFactor) if replaceable else None
    device.gpu = fk(b, "gpuId", m.Gpu)

    new_health = number(b, "batHealth", 0, 100) if device.type.has_battery else None
    new_date = date(b, "batDate") if device.type.has_battery else None
    keep_reading = (
        device.pk and device.bat_health and new_health and (device.bat_health != new_health or device.bat_date != new_date)
    )
    previous = (device.bat_date, device.bat_health, device.bat_cycles) if keep_reading else None
    device.bat_health, device.bat_date = new_health, new_date
    device.screen = number(b, "screen") if device.type.has_screen else None
    device.touch = choice(b, "touch", TRI_VALUES) if device.type.has_screen else ""

    family = choice(b, "osFamily", {"", "mac", "win", "linux"})
    device.os_family = family
    device.mac_version = fk(b, "osVerId", m.MacVersion) if family == "mac" else None
    device.win_version = fk(b, "osVerId", m.WinVersion) if family == "win" else None
    device.win_edition = fk(b, "osEditionId", m.WinEdition) if family == "win" else None
    device.linux_distro = fk(b, "osDistroId", m.LinuxDistro) if family == "linux" else None
    device.linux_version = fk(b, "osVerId", m.LinuxVersion) if family == "linux" else None
    if device.linux_version and device.linux_version.distro_id != getattr(device.linux_distro, "pk", None):
        raise ApiError("err_invalid")
    device.oclp = choice(b, "oclp", TRI_VALUES) if family == "mac" else ""
    device.oclp_version = text(b, "oclpVersion", 20) if device.oclp == "yes" else ""
    device.hackintosh = choice(b, "hackintosh", TRI_VALUES) if family == "mac" else ""
    device.os_number = text(b, "osNumber", 20) if family == "mac" else ""
    if device.os_number and not OS_NUMBER.fullmatch(device.os_number):
        raise ApiError("err_os_number")
    device.enc, device.ad = choice(b, "enc", TRI_VALUES), choice(b, "ad", TRI_VALUES)

    device.compra, device.precio = date(b, "compra"), money(b, "precio")
    device.proveedor, device.factura = text(b, "proveedor", 200), text(b, "factura", 100)
    device.garantia_ended = bool(b.get("garantiaEnded"))
    device.garantia = None if device.garantia_ended else date(b, "garantia")
    device.garantia_ext = choice(b, "garantiaExt", TRI_VALUES)
    device.notas = text(b, "notas", 10000)

    # the device app finds computers by serial number, so two devices cannot share one (ignoring case)
    if Device.objects.filter(serial__iexact=device.serial).exclude(pk=device.pk).exists():
        raise ApiError("err_serial_dup", 409)
    # the same tag, or (for a new or changed tag) the same identifier, as another device
    if (Device.objects.filter(tag=device.tag).exclude(pk=device.pk).exists()
            or (device.tag.lower() != (old_tag or "").lower() and tag_conflict(device.tag, device.pk))):
        raise ApiError("err_dup", 409)
    device.save()
    if previous:
        m.BatteryReading.objects.create(device=device, fecha=previous[0], salud=previous[1], ciclos=previous[2])
    _replace_children(device, b)


def _replace_children(device, b):
    disks, nics = [], []
    for k in b.get("disks") or []:
        replaceable = choice(k, "rep", TRI_VALUES)
        disks.append(m.Disk(
            device=device, size=number(k, "size"), unit=choice(k, "unit", UNIT_VALUES | {""}) or "GB",
            type=fk(k, "type", m.DiskType), rep=replaceable,
            form=fk(k, "form", m.DiskFormFactor) if replaceable == "yes" else None,
            conn=fk(k, "conn", m.DiskConnector),  # soldered drives have a connection too (NVMe)
        ))
    for n in b.get("nics") or []:
        kind = choice(n, "type", {"wifi", "eth"})
        mac = text(n, "mac", 17).upper().replace("-", ":")
        if mac and not MAC_RE.match(mac):
            raise ApiError("err_mac")
        wifi = kind == "wifi"
        nics.append(m.NetworkCard(
            device=device, type=kind, model=fk(n, "modelId", m.NicModel), mac=mac,
            wifi_gen=fk(n, "wifiGen", m.WifiGeneration) if wifi else None,
            bt_ver=fk(n, "btVer", m.BluetoothVersion) if wifi else None,
            **dict(zip(("speed", "speed_unit"), ethernet_speed(None if wifi else number(n, "speed"), choice(n, "speedUnit", UNIT_VALUES | {""}) or "Gbps"))),
        ))
    device.nics.all().delete()
    # the drives' health data comes from the device app, not the form: carry it over to the same drive
    unused = list(device.disks.all()) if device.pk else []
    for i, disk in enumerate(disks):
        before = (next((o for o in unused if o.size == disk.size and o.unit == disk.unit), None)
                  or (unused[0] if len(unused) == len(disks) - i and unused else None))
        if before is not None:
            unused.remove(before)
            disk.health, disk.wear, disk.hours, disk.checked = before.health, before.wear, before.hours, before.checked
    device.disks.all().delete()
    m.Disk.objects.bulk_create(disks)
    m.NetworkCard.objects.bulk_create(nics)


@endpoint("POST", role="edit")
def device_create(request, body):
    device = Device(estado=Device.State.AVAILABLE)
    _apply_device(device, body)
    audit(request, "log_created", {"tag": device.tag}, device)
    return {"device": device_json(device)}


@endpoint("PUT", role="edit")
def device_update(request, body, pk):
    device = get_or_404(Device, pk)
    before = device_json(device)
    _apply_device(device, body)
    parts = device_parts_changed(before, device_json(device))
    if parts:
        audit(request, "log_edited", {"tag": device.tag, "parts": parts}, device)
    return {"device": device_json(device)}


@endpoint("POST", role="edit")
def device_assign(request, body, pk):
    device = get_or_404(Device, pk)
    # to a person (employeeId) or to a whole department (deptId)
    employee, dept = fk(body, "employeeId", Employee), fk(body, "deptId", m.Department)
    if (employee is None) == (dept is None) or (employee is not None and employee.estado != Employee.State.ACTIVE):
        raise ApiError("err_invalid")
    if device.estado in RETIRED or device.estado in (Device.State.FAULTY, Device.State.PREPARE) or open_assignment(device):
        raise ApiError("err_conflict", 409)  # retired, lost, unusable or not yet prepared devices are not handed out
    location = fk(body, "loc", m.Location)
    if location is None:
        raise ApiError("err_required")
    desde = date(body, "desde", timezone.localdate())
    last = device.assignments.exclude(hasta=None).order_by("-hasta").first()
    if last and desde < last.hasta:  # it cannot start before the previous holder gave it back
        raise ApiError("err_asg_dates")
    assignment = Assignment.objects.create(device=device, employee=employee, dept=dept, desde=desde, notas=text(body, "notas", 1000))
    if device.estado != Device.State.REPAIR:
        device.estado = Device.State.IN_USE
    device.loc = location
    device.save()
    audit(request, "log_assigned", {"tag": device.tag, "name": assignment.holder_name}, device)
    return {"assignment": assignment_json(assignment)}


@endpoint("POST", role="edit")
def device_return(request, body, pk):
    device = get_or_404(Device, pk)
    assignment = open_assignment(device)
    if assignment is None:
        raise ApiError("err_conflict", 409)
    next_state = choice(body, "next", {Device.State.AVAILABLE, Device.State.PREPARE, Device.State.REPAIR, Device.State.FAULTY, Device.State.RETIRED})
    if not next_state:
        raise ApiError("err_invalid")
    assignment.hasta = date(body, "hasta", timezone.localdate())
    if assignment.hasta < assignment.desde:
        raise ApiError("err_dates")
    assignment.condicion = choice(body, "condicion", CONDITIONS)
    note = text(body, "notas", 1000)
    if note:
        assignment.notas = append_note(assignment.notas, note, ". ")
    _set_prep(device, next_state, body)
    assignment.save()
    device.estado = next_state
    storage = m.Location.objects.filter(tipo="storage").first()
    if storage:
        device.loc = storage
    device.save()
    audit(request, "log_returned",
          {"name": assignment.holder_name, "tag": device.tag, "cond": assignment.condicion}, device)


@endpoint("POST", role="edit")
def device_incident(request, body, pk):
    device = get_or_404(Device, pk)
    description = text(body, "descripcion", 5000, required=True, error="err_desc")
    tipo = choice(body, "tipo", INCIDENT_TYPES)
    if not tipo:
        raise ApiError("err_invalid")
    incident = Incident.objects.create(
        device=device, fecha=date(body, "fecha", timezone.localdate()), tipo=tipo, descripcion=description,
        piezas=text(body, "piezas"), coste=money(body, "coste"), proveedor=text(body, "proveedor", 200),
    )
    to_repair = bool(body.get("rep"))
    if to_repair and device.estado in RETIRED:  # a retired or lost device does not go back to repair this way
        raise ApiError("err_conflict", 409)
    if to_repair:
        device.estado = Device.State.REPAIR
        device.save()
    audit(request, "log_repair" if to_repair else "log_incident", {"tag": device.tag, "desc": description}, device)
    return {"incident": incident_json(incident)}


@endpoint("POST", role="edit")
def incident_resolve(request, body, pk):
    incident = get_or_404(Incident, pk)
    if incident.estado != "abierta":
        raise ApiError("err_conflict", 409)
    incident.estado = "resuelta"
    incident.resuelta = date(body, "resuelta", timezone.localdate())
    if incident.resuelta < incident.fecha:
        raise ApiError("err_fix_dates")
    incident.coste = money(body, "coste")
    incident.piezas = text(body, "piezas")
    incident.save()
    device = Device.objects.select_for_update().get(pk=incident.device_id)
    still_open = device.incidents.filter(estado="abierta").exists()
    if device.estado in (Device.State.REPAIR, Device.State.FAULTY) and not still_open:  # fixed: usable again
        device.estado = Device.State.IN_USE if open_assignment(device) else Device.State.AVAILABLE
        device.save()
    audit(request, "log_resolved", {"tag": device.tag}, device)


def _settle_after_fault(device):
    """Once no fault is open any more, a device in repair or marked faulty is usable again (as when one is resolved)."""
    if device.estado in (Device.State.REPAIR, Device.State.FAULTY) and not device.incidents.filter(estado="abierta").exists():
        device.estado = Device.State.IN_USE if open_assignment(device) else Device.State.AVAILABLE
        device.save()


def _ch_value(v):
    """A value as the activity log keeps it in a list of changes: dates as text, amounts as numbers, long text cut short."""
    if v is None or v == "":
        return ""
    if isinstance(v, dict):  # a department's name in each language
        return v
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return str(v)[:200]


@endpoint("PUT", "DELETE", role="admin")
def assignment_detail(request, body, pk):
    """Corrects a past or current hand-over: PUT {employeeId or deptId, desde, hasta and condicion (only once it was
    given back), notas}; DELETE removes it from the device's history. Administrators only; both are kept in the activity log."""
    assignment = get_or_404(Assignment, pk)
    device = Device.objects.select_for_update().get(pk=assignment.device_id)
    name = assignment.holder_name
    if request.method == "DELETE":
        was_open = assignment.hasta is None
        args = {"tag": device.tag, "name": name, "from": assignment.desde.isoformat(),
                "to": assignment.hasta.isoformat() if assignment.hasta else ""}
        assignment.delete()
        if was_open and device.estado == Device.State.IN_USE:  # nobody has it now
            device.estado = Device.State.AVAILABLE
            device.save()
        audit(request, "log_asg_deleted", args, device)
        return {}
    # who had it: a person (any, also someone who has since left) or a department; exactly one of the two
    employee, dept = fk(body, "employeeId", Employee), fk(body, "deptId", m.Department)
    if (employee is None) == (dept is None):
        raise ApiError("err_invalid")
    desde = date(body, "desde")
    if desde is None:
        raise ApiError("err_required")
    returned = assignment.hasta is not None
    hasta = date(body, "hasta") if returned else None  # a current one stays open: Return ends it
    if returned and hasta is None:
        raise ApiError("err_required")
    if hasta is not None and hasta < desde:
        raise ApiError("err_dates")
    condicion = (body.get("condicion") or "") if returned else assignment.condicion
    if not isinstance(condicion, str) or condicion not in CONDITIONS | {""}:  # older returns may have none
        raise ApiError("err_invalid")
    notas = text(body, "notas", 2000)
    # the periods of a device's holders may touch (given back and handed out the same day) but not overlap
    end = hasta or dt.date.max
    for other in device.assignments.exclude(pk=assignment.pk):
        if other.desde < end and desde < (other.hasta or dt.date.max):
            raise ApiError("err_asg_overlap")
    holder_before = (assignment.employee_id, assignment.dept_id)
    before = {"holder": assignment.holder_name, "desde": assignment.desde, "hasta": assignment.hasta,
              "notas": assignment.notas, "condicion": assignment.condicion}
    assignment.employee, assignment.dept = employee, dept
    assignment.desde, assignment.hasta, assignment.condicion, assignment.notas = desde, hasta, condicion, notas
    assignment.save()
    after = {"holder": assignment.holder_name, "desde": desde, "hasta": hasta, "notas": notas, "condicion": condicion}
    changed = lambda k: (holder_before != (assignment.employee_id, assignment.dept_id)) if k == "holder" else before[k] != after[k]
    changes = [[k, _ch_value(before[k]), _ch_value(after[k])] for k in before if changed(k)]
    if changes:
        audit(request, "log_asg_edited", {"tag": device.tag, "name": assignment.holder_name, "ch": changes}, device)
    return {"assignment": assignment_json(assignment)}


@endpoint("PUT", "DELETE", role="admin")
def incident_detail(request, body, pk):
    """Corrects a fault: PUT {fecha, resuelta (only once resolved), tipo, descripcion, piezas, coste, proveedor}; DELETE
    removes it. Administrators
    only; both are kept in the activity log."""
    incident = get_or_404(Incident, pk)
    device = Device.objects.select_for_update().get(pk=incident.device_id)
    if request.method == "DELETE":
        args = {"tag": device.tag, "desc": incident.descripcion[:200], "date": incident.fecha.isoformat()}
        incident.delete()
        _settle_after_fault(device)
        audit(request, "log_inc_deleted", args, device)
        return {}
    fecha = date(body, "fecha")
    if fecha is None:
        raise ApiError("err_required")
    resolved = incident.resuelta is not None
    resuelta = date(body, "resuelta") if resolved else None
    if resolved and resuelta is None:
        raise ApiError("err_required")
    if resuelta is not None and resuelta < fecha:
        raise ApiError("err_fix_dates")
    tipo = choice(body, "tipo", INCIDENT_TYPES)
    after = {"fecha": fecha, "resuelta": resuelta, "incTipo": tipo,
             "descripcion": text(body, "descripcion", 5000, required=True, error="err_desc"),
             "piezas": text(body, "piezas"), "coste": money(body, "coste"), "proveedor": text(body, "proveedor", 200)}
    before = {"fecha": incident.fecha, "resuelta": incident.resuelta, "incTipo": incident.tipo, "descripcion": incident.descripcion,
              "piezas": incident.piezas, "coste": incident.coste, "proveedor": incident.proveedor}
    incident.fecha, incident.resuelta, incident.tipo, incident.descripcion = fecha, resuelta, tipo, after["descripcion"]
    incident.piezas, incident.coste, incident.proveedor = after["piezas"], after["coste"], after["proveedor"]
    incident.save()
    changes = [[k, _ch_value(before[k]), _ch_value(after[k])] for k in before if before[k] != after[k]]
    if changes:
        audit(request, "log_inc_edited", {"tag": device.tag, "desc": incident.descripcion[:200], "ch": changes}, device)
    return {"incident": incident_json(incident)}


@endpoint("POST", role="edit")
def device_status(request, body, pk):
    _set_status(request, get_or_404(Device, pk), body)


def _prep_tasks(body):
    """The checklist chosen when a device is set to "needs preparing": {"prep": {"tasks": [standard keys], "extra": [own texts]}}.
    Nothing given is an empty list: a device can need preparing without one."""
    prep = body.get("prep")
    if prep is None:
        return []
    if not isinstance(prep, dict):
        raise ApiError("err_invalid")
    keys, extra = prep.get("tasks") or [], prep.get("extra") or []
    if not isinstance(keys, list) or not isinstance(extra, list) or not all(k in PREP_TASKS for k in keys if isinstance(k, str)) \
            or not all(isinstance(x, str) for x in [*keys, *extra]):
        raise ApiError("err_invalid")
    items = [{"k": k, "t": ""} for k in PREP_TASKS if k in keys]  # in the usual order, once each
    seen = set()
    for x in extra:
        x = " ".join(x.split())[:200]
        if x and x.lower() not in seen:
            seen.add(x.lower())
            items.append({"k": "", "t": x})
    if len(items) > PREP_MAX:
        raise ApiError("err_invalid")
    return [{"id": i + 1, **it, "done": None} for i, it in enumerate(items)]


def _set_prep(device, new_state, body):
    """Starting to prepare a device sets its checklist; leaving that status clears it."""
    if new_state == Device.State.PREPARE:
        device.prep_tasks = _prep_tasks(body)
    elif device.prep_tasks:
        device.prep_tasks = []


def _set_status(request, device, body):
    """A device's new status, with what goes with it (ends the assignment, disposal details, a note). Shared by one
    device's Change status and the device list's bulk change, so both follow the same rules."""
    new_state = body.get("estado")
    if new_state not in Device.State.values or new_state == device.estado:
        raise ApiError("err_invalid")
    assignment = open_assignment(device)
    if new_state == Device.State.IN_USE and assignment is None:
        raise ApiError("err_conflict", 409)
    if assignment and new_state in {Device.State.AVAILABLE, Device.State.RETIRED, Device.State.LOST}:
        assignment.hasta = max(timezone.localdate(), assignment.desde)  # never before it started
        assignment.save()
    _set_prep(device, new_state, body)
    device.estado = new_state
    if new_state == Device.State.RETIRED:
        device.destino = choice(body, "metodo", DISPOSALS)
        device.wipe_cert = text(body, "cert", 100)
    reason = text(body, "motivo", 2000)
    note = " ".join(x for x in (text(body, "note", 500), reason) if x)
    if note:
        device.notas = append_note(device.notas, note, "\n")
    device.save()
    audit(request, "log_status", {"tag": device.tag, "st": new_state, "reason": reason}, device)


BULK_MAX = 500


@endpoint("POST", role="edit")
def devices_bulk(request, body):
    """The device list's bulk actions: {ids, action: "status" (estado, motivo, metodo, cert) or "location" (loc)}.
    Each device is changed as on its own page; those that cannot be are left as they were and reported with why."""
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > BULK_MAX or not all(isinstance(i, (str, int)) and str(i).isdigit() for i in ids):
        raise ApiError("err_invalid")
    action = body.get("action")
    if action not in ("status", "location"):
        raise ApiError("err_invalid")
    loc = fk(body, "loc", m.Location) if action == "location" else None
    if action == "location" and loc is None:
        raise ApiError("err_invalid")
    devices = {str(d.pk): d for d in Device.objects.select_for_update().filter(pk__in={int(i) for i in ids})}
    done, skipped = [], []
    for key in dict.fromkeys(str(i) for i in ids):  # in the order given, once each
        device = devices.get(key)
        if device is None:
            skipped.append({"id": key, "tag": "", "error": "err_not_found"})
            continue
        try:
            with transaction.atomic():  # one device's failure leaves the others' changes in place
                if action == "status":
                    if body.get("estado") == device.estado:
                        raise ApiError("err_bulk_same")
                    _set_status(request, device, body)
                else:
                    if device.loc_id == loc.pk:
                        raise ApiError("err_bulk_same")
                    device.loc = loc
                    device.save(update_fields=["loc"])
                    audit(request, "log_edited", {"tag": device.tag, "parts": ["loc"]}, device)
        except ApiError as e:
            skipped.append({"id": key, "tag": device.tag, "error": e.code})
        else:
            done.append(key)
    return {"done": done, "skipped": skipped}


CHECK_KEY = re.compile(r"[a-z_]{2,40}")


@endpoint("POST", role="edit")
def device_checks(request, body, pk):
    """Ignores one of the web app's data checks for this device (after someone confirmed), or shows them all again."""
    device = get_or_404(Device, pk)
    if body.get("reset"):
        device.checks_ignored = []
    else:
        key = text(body, "key", 40)
        if not CHECK_KEY.fullmatch(key):
            raise ApiError("err_invalid")
        if key not in device.checks_ignored:
            device.checks_ignored = [*device.checks_ignored, key]
    device.save(update_fields=["checks_ignored"])
    args = {"tag": device.tag} if body.get("reset") else {"tag": device.tag, "chk": str(body.get("key") or "")[:40]}
    audit(request, "log_check_reset" if body.get("reset") else "log_check_ignored", args, device)
    return {"device": device_json(device)}


# ---- employees ---------------------------------------------------------------


def _apply_employee(employee, b):
    employee.nombre = text(b, "nombre", 200, required=True, error="err_person")
    employee.email = text(b, "email", 254, required=True, error="err_person")
    try:
        validate_email(employee.email)
    except ValidationError:
        raise ApiError("err_person")
    depts, locs = fks(b, "depts", m.Department), fks(b, "locs", m.Location)
    employee.alta = date(b, "alta", timezone.localdate())
    employee.contrato = b.get("contrato") or ""
    if employee.contrato not in Employee.Contract.values:
        raise ApiError("err_invalid")
    employee.save()
    employee.depts.set(depts)
    employee.locs.set(locs)


@endpoint("POST", role="edit")
def employee_create(request, body):
    employee = Employee()
    _apply_employee(employee, body)
    audit(request, "log_emp_created", {"name": employee.nombre})
    return {"employee": employee_json(employee)}


@endpoint("PUT", role="edit")
def employee_update(request, body, pk):
    employee = get_or_404(Employee, pk)
    before = employee_json(employee)
    _apply_employee(employee, body)
    after = employee_json(employee)
    parts = [k for k in ("nombre", "email", "depts", "locs", "alta", "estado", "contrato") if before.get(k) != after.get(k)]
    if parts:
        audit(request, "log_emp_edited", {"name": employee.nombre, "parts": parts})
    return {"employee": employee_json(employee)}


LEAVER_TASKS = ("accounts", "mail", "licences", "access", "files")


@endpoint("POST", role="edit")
def device_prep(request, body, pk):
    """The checklist of a device that needs preparing: {op: "tick", id, done} | {op: "add", text or k} | {op: "remove", id}."""
    device = Device.objects.select_for_update().filter(pk=pk).first()
    if device is None:
        raise ApiError("err_not_found", 404)
    if device.estado != Device.State.PREPARE:
        raise ApiError("err_conflict", 409)
    items = [dict(x) for x in device.prep_tasks or []]
    op = body.get("op")
    found = lambda: next((x for x in items if type(body.get("id")) is int and body["id"] == x.get("id")), None)  # not True for 1
    if op == "tick":
        item = found()
        if item is None or not isinstance(body.get("done"), bool):
            raise ApiError("err_invalid")
        if body["done"] == bool(item["done"]):
            return {"device": device_json(device)}
        item["done"] = timezone.localdate().isoformat() if body["done"] else None
        key = "log_prep_done" if body["done"] else "log_prep_undone"
    elif op == "add":
        k = body.get("k") or ""
        t = " ".join(body["text"].split())[:200] if isinstance(body.get("text"), str) else ""
        if (k and k not in PREP_TASKS) or bool(k) == bool(t) or len(items) >= PREP_MAX \
                or (k and any(x["k"] == k for x in items)) or (t and any(x["t"].lower() == t.lower() for x in items)):
            raise ApiError("err_invalid")
        item = {"id": max((x["id"] for x in items), default=0) + 1, "k": k, "t": t, "done": None}
        items.append(item)
        key = "log_prep_added"
    elif op == "remove":
        item = found()
        if item is None:
            raise ApiError("err_invalid")
        items.remove(item)
        key = "log_prep_removed"
    else:
        raise ApiError("err_invalid")
    device.prep_tasks = items
    device.save(update_fields=["prep_tasks"])
    audit(request, key, {"tag": device.tag, "prepK": item["k"], "prepT": item["t"]}, device)
    return {"device": device_json(device)}


@endpoint("POST", role="edit")
def employee_leaver(request, body, pk):
    """Ticks (or unticks) one task of a leaver's checklist: {task, done}."""
    employee = get_or_404(Employee, pk)
    task = body.get("task")
    if task not in LEAVER_TASKS or not isinstance(body.get("done"), bool):
        raise ApiError("err_invalid")
    if employee.estado != Employee.State.LEFT:
        raise ApiError("err_not_left", 409)
    checks = dict(employee.leaver_checks or {})
    if body["done"] == (task in checks):
        return {"employee": employee_json(employee)}
    if body["done"]:
        checks[task] = timezone.localdate().isoformat()
    else:
        checks.pop(task)
    employee.leaver_checks = checks
    employee.save(update_fields=["leaver_checks"])
    audit(request, "log_leaver_done" if body["done"] else "log_leaver_undone", {"name": employee.nombre, "task": task})
    return {"employee": employee_json(employee)}


@endpoint("POST", role="edit")
def employee_status(request, body, pk):
    employee = get_or_404(Employee, pk)
    new_state = body.get("estado")
    if new_state not in Employee.State.values:
        raise ApiError("err_invalid")
    before = employee.estado
    employee.estado = new_state
    active = new_state == Employee.State.ACTIVE
    employee.estado_fecha = None if active else date(body, "fecha", timezone.localdate())
    employee.save()
    if before != new_state:
        held = list(employee.assignments.filter(hasta__isnull=True).select_related("device"))
        left = new_state == Employee.State.LEFT
        key = "log_left" if left else "log_onleave" if new_state == Employee.State.LEAVE else "log_back"
        args = {"name": employee.nombre, "tags": ", ".join(a.device.tag for a in held) if left else ""}
        audit(request, key, args, held[0].device if held else None)


# ---- settings (administrators) -------------------------------------------------


def _apply_settings(s, body):
    s.org_name = text(body, "orgName", 200) or s.org_name
    s.tag_prefix = text(body, "tagPrefix", 20)
    s.tag_numbering = body.get("tagNumbering") or s.tag_numbering or "type"
    if s.tag_numbering not in SCOPES:
        raise ApiError("err_invalid")
    s.date_fmt = choice(body, "dateFmt", {"dmy", "mdy", "ymd", "dmydot"})
    s.currency = choice(body, "currency", {"EUR", "USD", "GBP", "CHF", "MXN", "COP", "ARS", "CLP"})
    s.warranty_days = int(number(body, "warrantyDays", 0, 3650) or 0)
    s.hostname_is_tag = bool(body.get("hostnameIsTag"))
    s.save()


@endpoint("PUT", role="admin")
def settings_update(request, body):
    s = m.AppSettings.load()
    before = settings_json(s)
    _apply_settings(s, body)
    changes = _diff(before, {k: v for k, v in settings_json(s).items() if k != "logo"})
    if changes:
        audit(request, "log_setting", {"xKey": "set_region", "ch": changes})
    return {"settings": settings_json(s)}


def _apply_password_policy(s, p):
    if not isinstance(p, dict):
        raise ApiError("err_invalid")
    s.pw_enforce, s.pw_min_enabled = bool(p.get("enforce")), bool(p.get("minOn"))
    s.pw_upper, s.pw_number, s.pw_symbol = bool(p.get("upper")), bool(p.get("number")), bool(p.get("symbol"))
    if s.pw_min_enabled:
        length = number(p, "minLen", 1, PASSWORD_MAX_LENGTH)
        if length is None or length != int(length):
            raise ApiError("err_pw_minlen")
        s.pw_min_length = int(length)
    s.save()


def _password_allowed(password, s):
    if not password or len(password) > PASSWORD_MAX_LENGTH:
        return False
    if not s.pw_enforce:
        return True
    return not (
        (s.pw_min_enabled and len(password) < s.pw_min_length)
        or (s.pw_upper and not any(c.isupper() for c in password))
        or (s.pw_number and not any(c.isdecimal() for c in password))
        or (s.pw_symbol and not any(not c.isalnum() and not c.isspace() for c in password))
    )


@endpoint("PUT", role="admin")
def password_policy_update(request, body):
    s = m.AppSettings.load()
    before = password_policy_json(s)
    _apply_password_policy(s, body)
    changes = _diff(before, password_policy_json(s))
    if changes:
        audit(request, "log_setting", {"xKey": "set_pwpolicy", "ch": changes})
    return {"pwPolicy": password_policy_json(s)}


def _spec(coll):
    if coll not in LISTS:
        raise ApiError("err_not_found", 404)
    return LISTS[coll]


def _apply_item(spec, item, b):
    if spec.translated:
        name = b.get("nombre")
        if not isinstance(name, dict) or not str(name.get("es") or "").strip():
            raise ApiError("err_name")
        item.nombre = {lang: str(name.get(lang) or "").strip()[:200] for lang in ("es", "en", "ca")}
    else:
        item.nombre = text(b, "nombre", 200, required=True, error="err_name")
    for key, attr in spec.fields.items():
        field = spec.model._meta.get_field(attr)
        if field.get_internal_type() == "BooleanField":
            setattr(item, attr, bool(b.get(key)))
        elif field.get_internal_type() in ("FloatField", "PositiveIntegerField"):
            value = number(b, key)
            setattr(item, attr, int(value) if value is not None and field.get_internal_type() != "FloatField" else value)
        else:
            value = text(b, key, field.max_length)
            setattr(item, attr, value or field.get_default())
    for key, (attr, target) in spec.fks.items():
        related = fk(b, key, target)
        if related is None:
            raise ApiError("err_name")
        setattr(item, attr, related)
    item.save()


@endpoint("POST", role="edit")  # technicians add entries from the + buttons in forms
def list_create(request, body, coll):
    spec = _spec(coll)
    item = spec.model()
    _apply_item(spec, item, body)
    audit(request, "log_item_added", {"xKey": spec.title, "name": item.nombre})
    return {"item": list_item_json(spec, item)}


@endpoint("PUT", "DELETE", role="admin")
def list_item(request, body, coll, pk):
    spec = _spec(coll)
    item = get_or_404(spec.model, pk)
    if request.method == "DELETE":
        if hasattr(item, "employees") and item.employees.exists():
            raise ApiError("in_use_cant", 409)  # a department or office people still belong to (not protected by the database)
        name = item.nombre
        item.delete()
        audit(request, "log_item_deleted", {"xKey": spec.title, "name": name})
        return None
    before = list_item_json(spec, item)
    _apply_item(spec, item, body)
    changes = [c for c in _diff(before, list_item_json(spec, item)) if c[0] != "id"]
    if changes:
        audit(request, "log_item_edited", {"xKey": spec.title, "name": item.nombre, "ch": changes})
    return {"item": list_item_json(spec, item)}


def _active_admins():
    return User.objects.filter(is_active=True, rol=User.Role.ADMIN).count()


def _apply_user(request, user, b):
    created = not user.pk
    before = {} if created else {"nombre": user.nombre, "email": user.email, "username": user.username or "", "rol": user.rol,
                                 "mustChange": user.must_change_password}
    was_active_admin = bool(user.pk) and user.is_active and user.rol == User.Role.ADMIN
    user.nombre = text(b, "nombre", 200, required=True, error="err_user")
    user.email = text(b, "email", 254, required=True, error="err_user").lower()
    try:
        validate_email(user.email)
    except ValidationError:
        raise ApiError("err_user")
    if User.objects.filter(email=user.email).exclude(pk=user.pk).exists():
        raise ApiError("err_email_dup", 409)
    raw = str(b.get("username") or "").strip()
    user.username = clean_username(raw) or None
    if raw and not user.username:
        raise ApiError("err_username")
    if not user.pk and not raw:
        user.username = suggest_username(user.email)
    if user.username and User.objects.filter(username=user.username).exclude(pk=user.pk).exists():
        raise ApiError("err_username_dup", 409)
    if b.get("rol") not in User.Role.values:
        raise ApiError("err_invalid")
    if was_active_admin and b["rol"] != User.Role.ADMIN and _active_admins() == 1:
        raise ApiError("err_last_admin", 409)
    user.rol = b["rol"]
    if user.pk != request.user.pk:  # you cannot lock yourself into a password change
        user.must_change_password = bool(b.get("mustChange"))
    password = str(b.get("pass") or "")
    if not user.pk and not password:
        raise ApiError("err_pass")
    if password:
        if not _password_allowed(password, m.AppSettings.load()):
            raise ApiError("err_pass_weak")
        user.set_password(password)
    user.save()
    if password and user.pk == request.user.pk:
        update_session_auth_hash(request, user)  # changing your own password keeps you signed in
    if created:
        audit(request, "log_user_created", {"name": user.nombre, "rol": user.rol})
        return
    changes = _diff(before, {"nombre": user.nombre, "email": user.email, "username": user.username or "", "rol": user.rol,
                             "mustChange": user.must_change_password})
    if password:
        changes.append(["password", None, None])  # never the password itself
    if changes:
        audit(request, "log_user_edited", {"name": user.nombre, "ch": changes})


@endpoint("POST", role="admin")
def user_create(request, body):
    _apply_user(request, User(), body)


@endpoint("PUT", role="admin")
def user_update(request, body, pk):
    _apply_user(request, get_or_404(User, pk), body)


@endpoint("POST", role="admin")
def user_toggle(request, body, pk):
    user = get_or_404(User, pk)
    if user.pk == request.user.pk:
        raise ApiError("err_self", 409)
    if user.is_active and user.rol == User.Role.ADMIN and _active_admins() == 1:
        raise ApiError("err_last_admin", 409)
    user.is_active = not user.is_active
    user.save()
    audit(request, "log_user_on" if user.is_active else "log_user_off", {"name": user.nombre})
    return {"activo": user.is_active}


# ---- first-run setup ----------------------------------------------------------


def _setup_token_required():
    return not django_settings.DEBUG or bool(django_settings.SETUP_TOKEN)


def _translated_name(value, error):
    """Accepts one name for every language, or {es, en, ca}."""
    if isinstance(value, dict):
        spanish = str(value.get("es") or "").strip()
        names = {lang: str(value.get(lang) or spanish).strip()[:200] for lang in ("es", "en", "ca")}
    else:
        spanish = str(value or "").strip()
        names = {lang: spanish[:200] for lang in ("es", "en", "ca")}
    if not spanish:
        raise ApiError(error)
    return names


@endpoint("POST", auth=False)
def setup(request, body):
    """Creates the organisation and first administrator. Works once, on an empty install."""
    m.AppSettings.load()
    settings_row = m.AppSettings.objects.select_for_update().get(pk=1)  # two people cannot finish at once
    if User.objects.exists():
        raise ApiError("err_setup_done", 409)

    if _setup_token_required():
        key = _throttle_key(request, "setup")
        if cache.get(key, 0) >= LOGIN_MAX_ATTEMPTS:
            raise ApiError("login_locked", 429)
        expected = django_settings.SETUP_TOKEN
        if not expected or not constant_time_compare(str(body.get("token") or ""), expected):
            cache.set(key, cache.get(key, 0) + 1, LOGIN_WINDOW_SECONDS)
            raise ApiError("err_setup_token", 403)

    if not text(body, "orgName", 200):
        raise ApiError("err_su_org")
    _apply_settings(settings_row, body)
    if "pwPolicy" in body:
        _apply_password_policy(settings_row, body["pwPolicy"])

    locations = body.get("locations") or []
    if not isinstance(locations, list) or not locations:
        raise ApiError("err_su_loc")
    for row in locations:
        tipo = row.get("tipo") if isinstance(row, dict) else None
        if tipo not in {"office", "remote", "storage"}:
            raise ApiError("err_invalid")
        m.Location.objects.create(nombre=_translated_name(row.get("nombre"), "err_su_loc"), tipo=tipo)
    for name in body.get("depts") or []:
        m.Department.objects.create(nombre=_translated_name(name, "err_name"))
    load_catalog()

    admin = body.get("admin")
    if not isinstance(admin, dict):
        raise ApiError("err_su_admin")
    nombre = text(admin, "nombre", 200, required=True, error="err_su_admin")
    email = text(admin, "email", 254, required=True, error="err_su_admin").lower()
    password = str(admin.get("pass") or "")
    try:
        validate_email(email)
    except ValidationError:
        raise ApiError("err_su_admin")
    if not password:
        raise ApiError("err_pass")
    if not _password_allowed(password, settings_row):
        raise ApiError("err_pass_weak")
    user = User.objects.create_user(email, password, nombre=nombre, rol=User.Role.ADMIN)
    AuditEvent.objects.create(key="log_setup", args={}, user=user)
    login(request, user)
    return {"me": me_json(user), "state": full_state(user)}


# ---- own account ---------------------------------------------------------------


@endpoint("PUT", "DELETE")
def account_photo(request, body):
    """Your own profile picture: PUT {data: a data: URL of the image}, or DELETE to remove it."""
    user = request.user
    if request.method == "DELETE":
        m.ProfilePhoto.objects.filter(user=user).delete()
    else:
        try:
            data = photos.from_data_url(body.get("data"))
        except photos.PhotoError as e:
            raise ApiError(e.code)
        m.ProfilePhoto.objects.update_or_create(user=user, defaults={"data": data})
        # counts every upload, never back to an earlier number: each picture gets an address of its own
        User.objects.filter(pk=user.pk).update(photo_version=F("photo_version") + 1)
        user.refresh_from_db(fields=["photo_version"])
    return {"me": me_json(user)}


@endpoint("DELETE", role="admin")
def user_photo_delete(request, body, pk):
    """An administrator removes someone's picture (one that should not be there); logged."""
    user = get_or_404(User, pk)
    deleted, _ = m.ProfilePhoto.objects.filter(user=user).delete()
    if deleted:
        audit(request, "log_photo_removed", {"name": user.nombre})
    return {"ok": True}


@endpoint("POST", allow_pending=True)
def account_password(request, body):
    """Changes your own password; also how a required change is completed."""
    user = request.user
    key = _throttle_key(request, "pw:" + user.email)
    if cache.get(key, 0) >= LOGIN_MAX_ATTEMPTS:
        raise ApiError("login_locked", 429)
    current, new = str(body.get("current") or ""), str(body.get("new") or "")
    if not user.check_password(current):
        cache.set(key, cache.get(key, 0) + 1, LOGIN_WINDOW_SECONDS)
        raise ApiError("err_pw_current", 403)
    if not new:
        raise ApiError("err_pass")
    if new == current:
        raise ApiError("err_pw_same")
    if not _password_allowed(new, m.AppSettings.load()):
        raise ApiError("err_pass_weak")
    user.set_password(new)
    user.must_change_password = False
    user.save()
    update_session_auth_hash(request, user)
    cache.delete(key)
    audit(request, "log_pwchanged", {"name": user.nombre})
    return {"me": me_json(user), "state": full_state(user)}


# ---- a device's history (its page) -------------------------------------------------------

HISTORY_PAGE = 100


@endpoint("GET")
def device_history(request, body, pk):
    """Everything recorded about one device, newest first, a page at a time (?before=<id>). For everyone who can see
    the device: these entries hold no sign-in details."""
    device = Device.objects.filter(pk=pk).first()
    if device is None:
        raise ApiError("err_not_found", 404)
    events = AuditEvent.objects.filter(device=device).order_by("-at", "-id")
    before = request.GET.get("before", "")
    if before:
        last = AuditEvent.objects.filter(pk=int(before), device=device).values_list("at", flat=True).first() if before.isdigit() else None
        if last is None:
            raise ApiError("err_invalid")
        events = events.filter(Q(at__lt=last) | Q(at=last, id__lt=int(before)))
    rows = list(events[:HISTORY_PAGE + 1])
    return {"events": [{**log_json(e), "id": str(e.id), "at": e.at.isoformat()} for e in rows[:HISTORY_PAGE]], "more": len(rows) > HISTORY_PAGE}


# ---- read-only share links for one device ---------------------------------------------------

SHARE_DAYS = (1, 7, 30, 90)


def _share_json(link):
    now = timezone.now()
    return {"id": str(link.pk), "note": link.note, "createdAt": link.created_at.isoformat(), "expiresAt": link.expires_at.isoformat(),
            "by": sid(link.created_by_id), "views": link.views, "lastView": link.last_view_at.isoformat() if link.last_view_at else None,
            "active": link.revoked_at is None and link.expires_at > now, "revoked": link.revoked_at is not None}


@endpoint("GET", "POST", role="edit")
def device_share(request, body, pk):
    """GET: the device's links. POST {days, note}: a new link, whose address is only shown now."""
    import hashlib
    import secrets

    device = Device.objects.filter(pk=pk).first()
    if device is None:
        raise ApiError("err_not_found", 404)
    if request.method == "GET":
        return {"links": [_share_json(x) for x in device.share_links.all()[:50]]}
    days = body.get("days")
    if days not in SHARE_DAYS:
        raise ApiError("err_invalid")
    token = secrets.token_urlsafe(24)
    link = m.ShareLink.objects.create(device=device, token_hash=hashlib.sha256(token.encode()).hexdigest(), note=text(body, "note", 100),
                                      created_by=request.user, expires_at=timezone.now() + dt.timedelta(days=days))
    audit(request, "log_share_created", {"tag": device.tag, "days": days, "note": link.note}, device)
    return {"link": _share_json(link), "url": request.build_absolute_uri(f"/s/{token}")}


@endpoint("DELETE", role="edit")
def share_revoke(request, body, pk):
    link = get_or_404(m.ShareLink, pk)
    if link.revoked_at is None:
        link.revoked_at = timezone.now()
        link.save(update_fields=["revoked_at"])
        audit(request, "log_share_revoked", {"tag": link.device.tag, "note": link.note}, link.device)
    return {"link": _share_json(link)}


# ---- where your account is signed in ----------------------------------------------------------


def record_session(request, user):
    """Notes this browser's session after a sign-in (address and browser), for Signed-in devices."""
    key = request.session.session_key
    if not key:
        request.session.save()
        key = request.session.session_key
    m.UserSession.objects.update_or_create(session_key=key, defaults={
        "user": user, "ip": _client_ip(request), "agent": str(request.META.get("HTTP_USER_AGENT", ""))[:300],
        "created_at": timezone.now(), "last_seen": timezone.now()})


def _live_sessions(user):
    """The account's sessions that are still valid; the records of ended ones are tidied away."""
    from django.contrib.sessions.models import Session

    rows = list(m.UserSession.objects.filter(user=user))
    live = set(Session.objects.filter(session_key__in=[r.session_key for r in rows], expire_date__gt=timezone.now()).values_list("session_key", flat=True))
    m.UserSession.objects.filter(pk__in=[r.pk for r in rows if r.session_key not in live]).delete()
    return [r for r in rows if r.session_key in live]


@endpoint("GET", "DELETE", allow_pending=True)
def account_sessions(request, body):
    """GET: where you are signed in. DELETE: signs out everywhere except here."""
    from django.contrib.sessions.models import Session

    mine = request.session.session_key
    if not m.UserSession.objects.filter(session_key=mine or "").exists():
        record_session(request, request.user)  # signed in before sessions were recorded
        mine = request.session.session_key
    sessions = _live_sessions(request.user)
    if request.method == "DELETE":
        others = [s.session_key for s in sessions if s.session_key != mine]
        Session.objects.filter(session_key__in=others).delete()
        m.UserSession.objects.filter(session_key__in=others).delete()
        if others:
            audit(request, "log_sessions_ended", {"name": request.user.nombre, "n": len(others)})
        sessions = [s for s in sessions if s.session_key == mine]
    return {"sessions": [{"id": str(s.pk), "current": s.session_key == mine, "ip": s.ip, "agent": s.agent,
                          "createdAt": s.created_at.isoformat(), "lastSeen": s.last_seen.isoformat()} for s in sessions]}


@endpoint("DELETE", allow_pending=True)
def account_session_end(request, body, pk):
    """Signs out one of your other sessions."""
    from django.contrib.sessions.models import Session

    session = m.UserSession.objects.filter(pk=pk, user=request.user).first()
    if session is None:
        raise ApiError("err_not_found", 404)
    if session.session_key == request.session.session_key:
        raise ApiError("err_this_session", 409)  # Sign out is for this one
    Session.objects.filter(session_key=session.session_key).delete()
    session.delete()
    audit(request, "log_sessions_ended", {"name": request.user.nombre, "n": 1})
    return {"ok": True}


# ---- automatic backups (made by the updater) -------------------------------------------------


@endpoint("GET", "PUT", role="admin")
def backups_auto(request, body):
    """Automatic backups: on/off, the hour and how many to keep (PUT); and what the updater made (GET)."""
    s = m.AppSettings.load()
    if request.method == "PUT":
        hour, keep = number(body, "hour", 0, 23), number(body, "keep", 1, 90)
        if hour is None or hour != int(hour) or keep is None or keep != int(keep) or not isinstance(body.get("enabled"), bool):
            raise ApiError("err_invalid")
        before = {"autoBackup": s.auto_backup, "autoBackupHour": s.auto_backup_hour, "autoBackupKeep": s.auto_backup_keep}
        s.auto_backup, s.auto_backup_hour, s.auto_backup_keep = body["enabled"], int(hour), int(keep)
        s.save(update_fields=["auto_backup", "auto_backup_hour", "auto_backup_keep"])
        changes = _diff(before, {"autoBackup": s.auto_backup, "autoBackupHour": s.auto_backup_hour, "autoBackupKeep": s.auto_backup_keep})
        if changes:
            audit(request, "log_setting", {"xKey": "bk_auto_h", "ch": changes})
    state = _updater()
    files = []
    if state is not None and state.backup_files:
        try:
            files = [f for f in json.loads(state.backup_files) if isinstance(f, dict)][:90]
        except ValueError:
            files = []
    return {"enabled": s.auto_backup, "hour": s.auto_backup_hour, "keep": s.auto_backup_keep, "updater": state is not None,
            "last": {"at": state.backup_at.isoformat() if state and state.backup_at else None, "status": state.backup_status if state else "",
                     "message": state.backup_message if state else ""}, "files": files}


# ---- activity log (Settings > Logs) ---------------------------------------------------

LOG_KINDS = {
    "devices": ("log_created", "log_edited", "log_assigned", "log_returned", "log_incident", "log_repair", "log_resolved",
                "log_status", "log_asg_edited", "log_asg_deleted", "log_inc_edited", "log_inc_deleted", "log_prep_done", "log_prep_undone", "log_prep_added", "log_prep_removed", "log_check_ignored", "log_check_reset", "log_agent_created", "log_agent_updated"),
    "people": ("log_emp_created", "log_emp_edited", "log_left", "log_back", "log_onleave"),
    "access": ("log_login", "log_login_failed", "log_logout", "log_user_created", "log_user_edited", "log_user_on",
               "log_user_off", "log_pwchanged", "log_photo_removed"),
    "system": ("log_setting", "log_pruned", "log_setup", "log_backup_export", "log_backup_restore", "log_update_requested",
               "log_update_done", "log_update_failed", "log_update_rolled_back", "log_logo_set", "log_logo_removed",
               "log_item_added", "log_item_edited", "log_item_deleted"),
}
LOG_PAGE = 100


def _log_date(value):
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ApiError("err_invalid")


@endpoint("GET", role="admin")
def logs(request, body):
    """The whole history, newest first, a page at a time (`before`: the last id already shown), with filters:
    kind (LOG_KINDS), user (an account id, or "none" for what no account did), from/to (dates), q (text)."""
    from .updates import record_results
    record_results()
    q = request.GET
    events = AuditEvent.objects.order_by("-at", "-id")
    kind = q.get("kind", "")
    if kind:
        if kind not in LOG_KINDS:
            raise ApiError("err_invalid")
        events = events.filter(key__in=LOG_KINDS[kind])
    who = q.get("user", "")
    if who == "none":
        events = events.filter(user__isnull=True)
    elif who:
        if not who.isdigit():
            raise ApiError("err_invalid")
        events = events.filter(user_id=int(who))
    start, end = _log_date(q.get("from")), _log_date(q.get("to"))
    if start:
        events = events.filter(at__date__gte=start)
    if end:
        events = events.filter(at__date__lte=end)
    search = q.get("q", "").strip()[:100]
    if search:  # names, tags and the other details each entry keeps, the device's tag and who did it
        events = events.annotate(details=Cast("args", TextField())).filter(
            Q(details__icontains=search) | Q(device__tag__icontains=search) | Q(user__nombre__icontains=search) | Q(user__email__icontains=search))
    before = q.get("before", "")
    if before:  # the last entry already shown: the next page continues after it, in the same order
        if not before.isdigit():
            raise ApiError("err_invalid")
        last = AuditEvent.objects.filter(pk=int(before)).values_list("at", flat=True).first()
        if last is None:
            raise ApiError("err_invalid")  # deleted meanwhile (the size limit): start again from the top
        events = events.filter(Q(at__lt=last) | Q(at=last, id__lt=int(before)))
    rows = list(events[:LOG_PAGE + 1])
    out = {"events": [{**log_json(e), "id": str(e.id), "at": e.at.isoformat()} for e in rows[:LOG_PAGE]], "more": len(rows) > LOG_PAGE}
    return out


@endpoint("GET", "PUT", role="admin")
def log_limit_update(request, body):
    """The activity log's size limit in MB: 0 for none, else 10 MB to 1 TB. Applied at once.
    GET: the limit and how big the log is now (Settings > Activity log)."""
    if request.method == "GET":
        size, count = logsize.usage()
        return {"maxMb": m.AppSettings.load().log_max_mb, "size": size, "count": count}
    value = body.get("maxMb")
    if isinstance(value, bool) or not isinstance(value, int) or not (value == 0 or logsize.MIN_MB <= value <= logsize.MAX_MB):
        raise ApiError("err_log_limit")
    s = m.AppSettings.load()
    old = s.log_max_mb
    s.log_max_mb = value
    s.save(update_fields=["log_max_mb"])
    deleted = logsize.enforce(force=True)  # before the entry below, which would check it first and keep the count
    if old != value:
        audit(request, "log_setting", {"xKey": "set_logs", "ch": [["logMax", old, value]]})
    size, count = logsize.usage()
    return {"maxMb": value, "deleted": deleted, "size": size, "count": count}


# ---- company logo ----------------------------------------------------------------

LOGO_MAX_BYTES = 512 * 1024
LOGO_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|webp|gif|svg\+xml));base64,([A-Za-z0-9+/=\s]+)$")


def _logo_matches(kind, data):
    """Checks the file really is the image type it claims to be."""
    if kind == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if kind == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if kind == "image/gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    if kind == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    try:
        return "<svg" in data.decode("utf-8")
    except UnicodeDecodeError:
        return False


@endpoint("PUT", role="admin")
def security_update(request, body):
    """Settings > Device security: whether devices without disk encryption are shown as a problem."""
    value = body.get("requireEncryption")
    if not isinstance(value, bool):
        raise ApiError("err_invalid")
    s = m.AppSettings.load()
    if value != s.require_encryption:
        old, s.require_encryption = s.require_encryption, value
        s.save(update_fields=["require_encryption"])
        audit(request, "log_setting", {"xKey": "set_security", "ch": [["requireEncryption", old, value]]})
    return {"settings": settings_json(s)}


LOGO_SHAPES = ("", "app", "circle")


@endpoint("PUT", role="admin")
def logo_shape_update(request, body):
    """How the logo is shown: as uploaded, cropped to the app icon's rounded square, or to a circle."""
    shape = choice(body, "shape", set(LOGO_SHAPES))
    s = m.AppSettings.load()
    old = s.logo_shape
    if shape != old:
        s.logo_shape = shape
        s.save(update_fields=["logo_shape"])
        audit(request, "log_setting", {"xKey": "set_brand", "ch": [["logoShape", old, shape]]})
    return {"settings": settings_json(s)}


@endpoint("PUT", "DELETE", role="admin")
def logo_update(request, body):
    s = m.AppSettings.load()
    if request.method == "DELETE":
        s.logo, s.logo_type = None, ""
    else:
        match = LOGO_DATA_URL.match(str(body.get("data") or ""))
        if not match:
            raise ApiError("err_logo_type")
        try:
            data = base64.b64decode("".join(match.group(2).split()), validate=True)
        except (binascii.Error, ValueError):
            raise ApiError("err_logo_type")
        if len(data) > LOGO_MAX_BYTES:
            raise ApiError("err_logo_size")
        if not _logo_matches(match.group(1), data):
            raise ApiError("err_logo_type")
        s.logo, s.logo_type = data, match.group(1)
    s.logo_version += 1
    s.save()
    audit(request, "log_logo_removed" if request.method == "DELETE" else "log_logo_set")
    return {"logo": s.logo_version if s.logo_type else 0}


# ---- backups ----------------------------------------------------------------------


@endpoint("POST", role="admin")
def backup_export(request, body):
    password = str(body.get("password") or "")
    if password and len(password) < backups.MIN_PASSWORD:
        raise ApiError("err_bk_pw_short")
    audit(request, "log_backup_export", {"enc": bool(password)})
    content = backups.build(request.user, password or None)
    response = HttpResponse(content, content_type="application/octet-stream")
    name = f"inventario-copia-{timezone.localdate().isoformat()}{backups.EXTENSION}"
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


def _uploaded_backup(request):
    upload = request.FILES.get("file")
    if upload is None:
        raise ApiError("err_backup_invalid")
    if upload.size > backups.MAX_BYTES:
        raise ApiError("err_backup_size", 413)
    return upload.read(), str(request.POST.get("password") or "") or None


@endpoint("POST", role="admin", form=True)
def backup_inspect(request, body):
    """Opens a backup without changing anything, so the person can see what it holds first."""
    raw, password = _uploaded_backup(request)
    try:
        summary, _, _ = backups.read(raw, password)
    except backups.BackupError as e:
        raise ApiError(e.code)
    return {"summary": summary}


@endpoint("POST", role="admin", form=True, atomic=False)
def backup_restore(request, body):
    """Replaces all data with the backup's and signs everyone out, including you.

    While it runs the app is in maintenance: other administrators follow the progress, everyone else waits.
    """
    raw, password = _uploaded_backup(request)
    email = request.user.email
    if not maint.claim("restore", request.user):
        raise ApiError("err_maintenance_busy", 409)
    try:
        with transaction.atomic():
            summary = backups.restore(raw, password, report=maint.Reporter())
            made = str(summary.get("created") or "")[:10]  # the date the backup was made
            AuditEvent.objects.create(key="log_backup_restore", args={"made": made, "by": str(summary.get("createdBy") or "")[:254]},
                                      user=User.objects.filter(email=email).first())
    except backups.BackupError as e:
        raise ApiError(e.code)
    finally:
        maint.release()  # only after the new data is committed, so nobody sees it half-done
    logout(request)


@endpoint("GET", auth=False, during_maintenance=True)
def maintenance_status(request, body):
    state = maint.current()
    return {"active": False} if state is None else {"active": True, **maint.info(state, request.user)}


# ---- about and updates ---------------------------------------------------------------


@endpoint("GET", role="admin")
def about(request, body):
    import platform

    import django
    from django.conf import settings
    from django.db import connection

    from . import updates
    from .version import VERSION, commit

    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('server_version'), pg_database_size(current_database())")
        postgres, size = cursor.fetchone()
    first = AuditEvent.objects.order_by("at").values_list("at", flat=True).first()
    return {
        "version": VERSION, "commit": commit()[:12], "environment": "development" if settings.DEBUG else "production",
        "since": first.date().isoformat() if first else None, "timeZone": settings.TIME_ZONE,
        "counts": {"devices": m.Device.objects.count(), "employees": m.Employee.objects.count(),
                   "users": User.objects.count(), "log": AuditEvent.objects.count()},
        "dbSize": size,
        "tech": {"python": platform.python_version(), "django": django.get_version(), "postgres": postgres.split(" ")[0]},
        "updates": {"repo": settings.UPDATE_REPO, "access": updates.access(), "last": updates.cached()},
    }


@endpoint("POST", role="admin")
def check_updates(request, body):
    from . import updates

    return updates.check()


# ---- installing updates (with the updater service, see deploy/updater) -------------------

UPDATER_ALIVE = timedelta(seconds=60)


def _updater():
    """The updater's state, if it has reported in the last minute; otherwise None (not installed or stopped)."""
    state = m.UpdaterState.objects.filter(pk=1).first()
    if state is None or state.last_seen is None or timezone.now() - state.last_seen > UPDATER_ALIVE:
        return None
    return state


def _job_json(job):
    return {"id": job.id, "createdAt": job.created_at.isoformat(), "by": job.requested_by, "automatic": job.automatic,
            "from": job.from_version, "target": job.target, "status": job.status, "phase": job.phase, "message": job.message,
            "finishedAt": job.finished_at.isoformat() if job.finished_at else None}


@endpoint("GET", role="admin")
def updates_status(request, body):
    from .version import VERSION, commit

    s = m.AppSettings.load()
    state = _updater()
    out = {"installed": VERSION, "commit": commit()[:12], "auto": {"enabled": s.auto_update, "hour": s.auto_update_hour},
           "jobs": [_job_json(j) for j in m.UpdateJob.objects.all()[:10]], "updater": None}
    if state is not None:
        from .updates import as_installed

        out["updater"] = as_installed({
            "status": state.check_status, "checkedAt": state.checked_at.isoformat() if state.checked_at else None,
            "checkRequested": state.check_requested, "latest": state.latest_tag, "name": state.latest_name,
            "notes": state.latest_notes, "url": state.latest_url,
            "published": state.latest_published.isoformat() if state.latest_published else None,
        })
    return out


@endpoint("POST", role="admin")
def updates_check(request, body):
    """Asks the updater to check GitHub now; without an updater, the app checks by itself."""
    from . import updates

    if _updater() is None:
        return {"result": updates.check()}
    m.UpdaterState.objects.filter(pk=1).update(check_requested=True)
    return {"requested": True}


@endpoint("POST", role="admin")
def updates_install(request, body):
    """Queues the latest release for the updater. Only the release the updater found on GitHub can be chosen."""
    from .updates import parse
    from .version import VERSION

    state = _updater()
    if state is None:
        raise ApiError("err_no_updater", 409)
    tag = text(body, "tag", 40)
    if not tag or tag != state.latest_tag or parse(tag) <= parse(VERSION):
        raise ApiError("err_update_stale", 409)
    if m.UpdateJob.objects.filter(status__in=["queued", "running"]).exists() or maint.current() is not None:
        raise ApiError("err_update_busy", 409)
    job = m.UpdateJob.objects.create(requested_by=request.user.nombre, from_version=VERSION, target=tag)
    audit(request, "log_update_requested", {"v": tag})
    return {"job": _job_json(job)}


@endpoint("PUT", role="admin")
def updates_auto(request, body):
    s = m.AppSettings.load()
    hour = number(body, "hour", 0, 23)
    if hour is None or hour != int(hour):
        raise ApiError("err_invalid")
    before = {"autoUpdate": s.auto_update, "autoHour": s.auto_update_hour}
    s.auto_update, s.auto_update_hour = bool(body.get("enabled")), int(hour)
    s.save()
    changes = _diff(before, {"autoUpdate": s.auto_update, "autoHour": s.auto_update_hour})
    if changes:
        audit(request, "log_setting", {"xKey": "set_updates", "ch": changes})
    return {"auto": {"enabled": s.auto_update, "hour": s.auto_update_hour}}
