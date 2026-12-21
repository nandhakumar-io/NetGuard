from app.models.device import Device, DeviceStatus


def status_for_reachability(device: Device, *, reachable: bool) -> DeviceStatus:
    if not reachable:
        return DeviceStatus.OFFLINE
    return DeviceStatus.DEGRADED if device.manual_degraded else DeviceStatus.ONLINE
