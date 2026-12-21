from app.models.device import DeviceStatus
from app.services.device_status_service import status_for_reachability


class DeviceStatusOverride:
    def __init__(self, manual_degraded: bool):
        self.manual_degraded = manual_degraded


def test_reachable_device_is_not_degraded_without_operator_override():
    device = DeviceStatusOverride(manual_degraded=False)

    assert status_for_reachability(device, reachable=True) == DeviceStatus.ONLINE


def test_operator_override_marks_reachable_device_degraded_but_not_offline():
    device = DeviceStatusOverride(manual_degraded=True)

    assert status_for_reachability(device, reachable=True) == DeviceStatus.DEGRADED
    assert status_for_reachability(device, reachable=False) == DeviceStatus.OFFLINE
