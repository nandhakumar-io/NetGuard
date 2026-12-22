from types import SimpleNamespace

import asyncssh
import pytest

from app.device_gateway import terminal_executor


@pytest.mark.parametrize(
    ("vendor", "platform", "error", "retries_with_legacy_algorithms", "retries_with_legacy_encryption"),
    [
        ("cisco", "IOS-XE", "No matching key exchange algorithm found", True, False),
        (
            "cisco",
            "IOS-XE",
            "No matching encryption algorithm found, sent chacha20-poly1305@openssh.com,"
            "aes256-gcm@openssh.com,aes128-gcm@openssh.com,aes256-ctr,aes192-ctr,aes128-ctr, received "
            "aes128-cbc,3des-cbc,arcfour,aes192-cbc,aes256-cbc",
            True,
            True,
        ),
        ("cisco", "IOS-XE", "Permission denied", False, False),
        ("juniper", "Junos", "No matching key exchange algorithm found", False, False),
        ("juniper", "Junos", "Permission denied", False, False),
    ],
)
@pytest.mark.asyncio
async def test_ssh_legacy_algorithm_retry_is_cisco_only_and_negotiation_only(
    monkeypatch, vendor, platform, error, retries_with_legacy_algorithms, retries_with_legacy_encryption
):
    calls = []

    async def fake_connect(**options):
        calls.append(options)
        if len(calls) == 1:
            raise asyncssh.Error(2, error)
        return object()

    monkeypatch.setattr(terminal_executor.asyncssh, "connect", fake_connect)
    device = SimpleNamespace(
        hostname="test-device",
        ip_address="192.0.2.10",
        vendor=SimpleNamespace(value=vendor),
        platform=platform,
    )

    if retries_with_legacy_algorithms:
        await terminal_executor._connect_ssh(
            device, "operator", object(), password="secret", client_keys=None
        )
        assert calls[1]["kex_algs"] == (
            "+diffie-hellman-group-exchange-sha1,diffie-hellman-group1-sha1"
        )
        assert calls[1]["server_host_key_algs"] == "+ssh-rsa"
        assert calls[1]["signature_algs"] == "+ssh-rsa"
        if retries_with_legacy_encryption:
            assert calls[1]["encryption_algs"] == ("aes256-cbc", "aes192-cbc", "aes128-cbc")
        else:
            assert "encryption_algs" not in calls[1]
        assert calls[1]["password"] == "secret"
    else:
        with pytest.raises(asyncssh.Error, match=error):
            await terminal_executor._connect_ssh(
                device, "operator", object(), password="secret", client_keys=None
            )

    expected_calls = 2 if retries_with_legacy_algorithms else 1
    assert calls[0]["password"] == "secret"
    assert len(calls) == expected_calls


@pytest.mark.asyncio
async def test_cipher_negotiation_retries_with_only_legacy_aes_cbc(monkeypatch):
    calls = []

    async def fake_connect(**options):
        calls.append(options)
        if len(calls) == 1:
            raise asyncssh.Error(2, "No matching encryption algorithm found")
        return object()

    monkeypatch.setattr(terminal_executor.asyncssh, "connect", fake_connect)
    device = SimpleNamespace(
        hostname="old-switch",
        ip_address="192.0.2.11",
        vendor=SimpleNamespace(value="other"),
        platform="legacy-switch",
    )

    await terminal_executor._connect_ssh(device, "operator", object(), password="secret", client_keys=None)

    assert len(calls) == 2
    assert "kex_algs" not in calls[1]
    assert "server_host_key_algs" not in calls[1]
    assert calls[1]["encryption_algs"] == ("aes256-cbc", "aes192-cbc", "aes128-cbc")
    assert calls[1]["password"] == "secret"
