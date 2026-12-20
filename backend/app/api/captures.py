"""Packet capture and Wireshark integration API.

Lets operators inspect packets for a Topology link or device interface:
  - `GET /captures/status` reports companion Wireshark container health and URL.
  - `GET /captures/filters` builds Wireshark display filter, BPF filter, and
    vendor-specific CLI capture commands for the selected link/interface.
  - `POST /captures/start` captures live packets from a GNS3 virtual link (when
    GNS3 is enabled and the endpoint(s) are GNS3-backed) and persists the PCAP
    into the shared `netguard_captures` volume.
  - `POST /captures/upload` stores a `.pcap`/`.pcapng` captured from a switch
    CLI or SPAN/mirror port into that same shared volume for instant inline
    packet inspection and full analysis in the Wireshark container.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope, require_roles
from app.models.device import Device
from app.models.user import User, UserRole
from app.services import audit_service, capture_service, gns3_service

router = APIRouter(prefix="/captures", tags=["captures"])

CAPTURE_RUN_ROLES = require_roles(UserRole.NETWORK_ADMIN, UserRole.NETWORK_ENGINEER, UserRole.NOC_ENGINEER)
CAPTURE_DELETE_ROLES = require_roles(UserRole.NETWORK_ADMIN, UserRole.NETWORK_ENGINEER)


class CaptureStartRequest(BaseModel):
    device_id: uuid.UUID
    peer_device_id: uuid.UUID | None = None
    interface_name: str | None = None
    peer_interface: str | None = None
    vlan: str | None = None
    subnet: str | None = None
    duration_seconds: int = Field(default=10, ge=1, le=30)
    packet_count: int = Field(default=200, ge=1, le=5000)


def _get_scoped_device(db: Session, device_id: uuid.UUID, tenant_id: uuid.UUID | None) -> Device:
    device = db.get(Device, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if tenant_id is not None and device.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


@router.get("/status")
def get_capture_status(
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    """Check whether the companion Wireshark container is running and reachable."""
    return capture_service.check_wireshark_status(
        tenant_id=str(tenant_id) if tenant_id is not None else None,
    )


@router.get("/filters")
def get_capture_filters(
    device_id: uuid.UUID | None = None,
    peer_device_id: uuid.UUID | None = None,
    interface_name: str | None = None,
    peer_interface: str | None = None,
    source_ip: str | None = None,
    target_ip: str | None = None,
    subnet: str | None = None,
    vlan: str | None = None,
    packet_count: int = Query(200, ge=1, le=5000),
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    device = _get_scoped_device(db, device_id, tenant_id) if device_id else None
    peer = _get_scoped_device(db, peer_device_id, tenant_id) if peer_device_id else None
    filters = capture_service.build_capture_filters(
        vendor=device.vendor.value if device and device.vendor else None,
        device_ip=source_ip or (device.ip_address if device else None),
        peer_ip=target_ip or (peer.ip_address if peer else None),
        subnet=subnet,
        interface_name=interface_name,
        vlan=vlan,
        packet_count=packet_count,
    )
    gns3_link_capturable = bool(
        settings.GNS3_ENABLED
        and device
        and device.gns3_project_id
        and device.gns3_node_id
        and (not peer or (peer.gns3_project_id == device.gns3_project_id and peer.gns3_node_id))
    )
    return {
        **filters,
        "device_hostname": device.hostname if device else None,
        "peer_hostname": peer.hostname if peer else None,
        "interface_name": interface_name,
        "peer_interface": peer_interface,
        "gns3_capturable": gns3_link_capturable,
        "max_upload_bytes": settings.CAPTURE_MAX_FILE_BYTES,
        "max_duration_seconds": settings.CAPTURE_MAX_DURATION_SECONDS,
    }


@router.get("")
def list_captures(
    device_id: str | None = None,
    peer_device_id: str | None = None,
    interface_name: str | None = None,
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    return capture_service.list_captures(
        tenant_id=str(tenant_id) if tenant_id is not None else None,
        device_id=device_id,
        peer_device_id=peer_device_id,
        interface_name=interface_name,
    )


async def _read_upload_bounded(upload: UploadFile, max_bytes: int) -> bytes:
    """Read an UploadFile in chunks, failing fast before exhausting memory."""
    chunks: list[bytes] = []
    total = 0
    chunk_size = 64 * 1024
    while True:
        remaining = (max_bytes + 1) - total
        if remaining <= 0:
            break
        chunk = await upload.read(min(chunk_size, remaining))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            mb = max_bytes // (1024 * 1024)
            raise HTTPException(
                status_code=413,
                detail=f"Capture exceeds the maximum allowed size of {mb} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/upload", status_code=201)
async def upload_capture(
    file: UploadFile = File(...),
    device_id: uuid.UUID | None = Form(None),
    peer_device_id: uuid.UUID | None = Form(None),
    interface_name: str | None = Form(None),
    peer_interface: str | None = Form(None),
    notes: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(CAPTURE_RUN_ROLES),
    tenant_id=Depends(get_tenant_scope),
):
    device = _get_scoped_device(db, device_id, tenant_id) if device_id else None
    peer = _get_scoped_device(db, peer_device_id, tenant_id) if peer_device_id else None
    data = await _read_upload_bounded(file, settings.CAPTURE_MAX_FILE_BYTES)
    filters = capture_service.build_capture_filters(
        vendor=device.vendor.value if device and device.vendor else None,
        device_ip=device.ip_address if device else None,
        peer_ip=peer.ip_address if peer else None,
        interface_name=interface_name,
    )
    try:
        result = capture_service.save_capture_bytes(
            data,
            original_filename=file.filename or "upload.pcap",
            source="upload",
            created_by=current_user.email,
            tenant_id=str(tenant_id) if tenant_id is not None else (str(device.tenant_id) if device and device.tenant_id else None),
            device_id=str(device.id) if device else None,
            device_hostname=device.hostname if device else None,
            peer_device_id=str(peer.id) if peer else None,
            peer_hostname=peer.hostname if peer else None,
            interface_name=interface_name,
            peer_interface=peer_interface,
            display_filter=filters["display_filter"],
            bpf_filter=filters["bpf_filter"],
            notes=notes,
        )
    except capture_service.CaptureError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="Uploaded packet capture",
        result="Success",
        device_hostname=device.hostname if device else None,
        detail=f"{result['stored_filename']} ({result['packet_count']} packets)",
    )
    return result


@router.post("/start", status_code=201)
def start_capture(
    payload: CaptureStartRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(CAPTURE_RUN_ROLES),
    tenant_id=Depends(get_tenant_scope),
):
    device = _get_scoped_device(db, payload.device_id, tenant_id)
    peer = _get_scoped_device(db, payload.peer_device_id, tenant_id) if payload.peer_device_id else None
    filters = capture_service.build_capture_filters(
        vendor=device.vendor.value if device.vendor else None,
        device_ip=device.ip_address,
        peer_ip=peer.ip_address if peer else None,
        subnet=payload.subnet,
        interface_name=payload.interface_name,
        vlan=payload.vlan,
        packet_count=payload.packet_count,
    )

    if (
        settings.GNS3_ENABLED
        and device.gns3_project_id
        and device.gns3_node_id
        and (not peer or (peer.gns3_project_id == device.gns3_project_id and peer.gns3_node_id))
    ):
        try:
            result = capture_service.capture_gns3_link(
                project_id=device.gns3_project_id,
                source_node_id=device.gns3_node_id,
                target_node_id=peer.gns3_node_id if peer else None,
                duration_seconds=payload.duration_seconds,
                device_id=str(device.id),
                device_hostname=device.hostname,
                peer_device_id=str(peer.id) if peer else None,
                peer_hostname=peer.hostname if peer else None,
                interface_name=payload.interface_name,
                peer_interface=payload.peer_interface,
                display_filter=filters["display_filter"],
                bpf_filter=filters["bpf_filter"],
                created_by=current_user.email,
                tenant_id=str(tenant_id) if tenant_id is not None else (str(device.tenant_id) if device.tenant_id else None),
            )
        except gns3_service.GNS3Error as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except capture_service.CaptureError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        audit_service.record_event(
            db,
            actor=current_user.email,
            tenant_id=current_user.tenant_id,
            action="Captured GNS3 link packets",
            result="Success",
            device_hostname=device.hostname,
            detail=f"{result['stored_filename']} ({result['packet_count']} packets)",
        )
        return result

    raise HTTPException(
        status_code=501,
        detail=(
            f"Direct in-container capture is only automated for GNS3 virtual links right now. "
            f"For physical device '{device.hostname}', run the vendor capture command shown in the panel "
            f"(or capture via a SPAN/mirror port in Wireshark) and upload the resulting .pcap/.pcapng file."
        ),
    )


@router.get("/{capture_id}")
def get_capture(
    capture_id: str,
    protocol: str | None = None,
    search: str | None = None,
    limit: int = Query(200, ge=1, le=500),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    try:
        meta = capture_service.get_capture_meta(
            capture_id,
            tenant_id=str(tenant_id) if tenant_id is not None else None,
        )
        path = capture_service.get_capture_file_path(meta)
        summary = capture_service.parse_capture_summary(
            path,
            max_packets=limit,
            protocol_filter=protocol,
            search=search,
        )
        return {**meta, "summary": summary}
    except capture_service.CaptureError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{capture_id}/download")
def download_capture(
    capture_id: str,
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    try:
        meta = capture_service.get_capture_meta(
            capture_id,
            tenant_id=str(tenant_id) if tenant_id is not None else None,
        )
        path = capture_service.get_capture_file_path(meta)
    except capture_service.CaptureError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    safe_name = (meta.get("stored_filename") or path.name).replace('"', "").replace("\r", "").replace("\n", "")
    return FileResponse(
        path=str(path),
        filename=safe_name,
        media_type="application/vnd.tcpdump.pcap",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="{safe_name}"',
        },
    )


@router.delete("/{capture_id}", status_code=204)
def delete_capture(
    capture_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(CAPTURE_DELETE_ROLES),
    tenant_id=Depends(get_tenant_scope),
):
    try:
        meta = capture_service.delete_capture(
            capture_id,
            tenant_id=str(tenant_id) if tenant_id is not None else None,
        )
    except capture_service.CaptureError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    audit_service.record_event(
        db,
        actor=current_user.email,
        tenant_id=current_user.tenant_id,
        action="Deleted packet capture",
        result="Success",
        device_hostname=meta.get("device_hostname"),
        detail=meta.get("stored_filename"),
    )
