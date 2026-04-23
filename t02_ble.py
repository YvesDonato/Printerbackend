import asyncio
import os
import sys
import termios
import time
from typing import Any

from bleak import BleakClient, BleakScanner

BLUEZ_SERVICE = "org.bluez"
BLUEZ_DEVICE_IFACE = "org.bluez.Device1"
BLUEZ_CHAR_IFACE = "org.bluez.GattCharacteristic1"
DBUS_OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
DBUS_PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"


def env_flag(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    return int(value.strip())


def env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None:
        return default
    return float(value.strip())


def env_str(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip()


def first_existing_path(paths: list[str]) -> str:
    for path in paths:
        if path and os.path.exists(path):
            return path
    return ""


def resolve_characteristic(client: BleakClient, uuid: str):
    for service in client.services:
        for characteristic in service.characteristics:
            if characteristic.uuid.lower() == uuid.lower():
                return characteristic
    return None


def variant_value(value: Any) -> Any:
    return getattr(value, "value", value)


def bytes_value(value: Any) -> bytes:
    raw = variant_value(value)
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, bytearray):
        return bytes(raw)
    if isinstance(raw, list):
        return bytes(raw)
    return b""


def write_rfcomm_payload(
    payload: bytes,
    *,
    device: str,
    chunk_size: int,
    chunk_delay_s: float,
    raw_mode: bool,
    drain_per_chunk: bool,
) -> None:
    fd = os.open(device, os.O_WRONLY | getattr(os, "O_NOCTTY", 0))
    original_attrs = None
    try:
        if raw_mode:
            original_attrs = termios.tcgetattr(fd)
            attrs = termios.tcgetattr(fd)
            attrs[0] &= ~(
                termios.IGNBRK
                | termios.BRKINT
                | termios.PARMRK
                | termios.ISTRIP
                | termios.INLCR
                | termios.IGNCR
                | termios.ICRNL
                | termios.IXON
            )
            attrs[1] &= ~termios.OPOST
            attrs[2] &= ~(termios.CSIZE | termios.PARENB)
            attrs[2] |= termios.CS8 | termios.CLOCAL | termios.CREAD
            attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
            termios.tcsetattr(fd, termios.TCSANOW, attrs)

        effective_chunk_size = chunk_size if chunk_size > 0 else len(payload)
        for offset in range(0, len(payload), effective_chunk_size):
            chunk = memoryview(payload)[offset : offset + effective_chunk_size]
            while chunk:
                written = os.write(fd, chunk)
                chunk = chunk[written:]

            if drain_per_chunk:
                termios.tcdrain(fd)
            if chunk_delay_s > 0 and offset + effective_chunk_size < len(payload):
                time.sleep(chunk_delay_s)

        if not drain_per_chunk:
            termios.tcdrain(fd)
    finally:
        if original_attrs is not None:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, original_attrs)
            except Exception:
                pass
        os.close(fd)


def normalize_address(address: str) -> str:
    return address.strip().upper()


def is_disconnect_error(error: Exception | str) -> bool:
    text = str(error).lower()
    return any(
        needle in text
        for needle in (
            "not connected",
            "failed to initiate write",
            "connection reset by peer",
            "device disconnected",
        )
    )


def parse_write_types() -> list[str]:
    raw = os.getenv("T02_BLUEZ_DBUS_WRITE_TYPES", "command")
    write_types = []
    for item in raw.split(","):
        name = item.strip().lower()
        if name in {"command", "request", "reliable"} and name not in write_types:
            write_types.append(name)
    return write_types or ["command"]


async def get_bluez_proxy_object(bus, path: str):
    intro = await bus.introspect(BLUEZ_SERVICE, path)
    return bus.get_proxy_object(BLUEZ_SERVICE, path, intro)


async def connect_bluez_device(dev_iface, props_iface, retries: int) -> int:
    connected = await props_iface.call_get(BLUEZ_DEVICE_IFACE, "Connected")
    if bool(variant_value(connected)):
        return 0

    last_error = None
    for attempt in range(1, retries + 1):
        try:
            await dev_iface.call_connect()
        except Exception as e:
            last_error = e

        connected = await props_iface.call_get(BLUEZ_DEVICE_IFACE, "Connected")
        if bool(variant_value(connected)):
            return attempt

        await asyncio.sleep(0.5)

    raise RuntimeError(f"BlueZ D-Bus connect failed after {retries} attempts: {last_error}")


async def wait_for_bluez_property(
    props_iface,
    interface_name: str,
    property_name: str,
    *,
    expected_value: Any,
    attempts: int,
    delay_s: float,
) -> bool:
    for _ in range(attempts):
        current = await props_iface.call_get(interface_name, property_name)
        if variant_value(current) == expected_value:
            return True
        await asyncio.sleep(delay_s)
    return False


async def resolve_bluez_device_path(bus, address: str) -> str:
    root_obj = await get_bluez_proxy_object(bus, "/")
    obj_manager = root_obj.get_interface(DBUS_OBJECT_MANAGER_IFACE)
    managed = await obj_manager.call_get_managed_objects()
    normalized = normalize_address(address)

    for path, interfaces in managed.items():
        device_props = interfaces.get(BLUEZ_DEVICE_IFACE)
        if not device_props:
            continue

        device_address = variant_value(device_props.get("Address", ""))
        if isinstance(device_address, str) and normalize_address(device_address) == normalized:
            return path

    raise RuntimeError(f"BlueZ D-Bus could not resolve device path for address {address}")


async def resolve_bluez_characteristic_paths(bus, device_path: str, write_uuid: str, notify_uuid: str):
    root_obj = await get_bluez_proxy_object(bus, "/")
    obj_manager = root_obj.get_interface(DBUS_OBJECT_MANAGER_IFACE)

    write_path = None
    notify_path = None
    for _ in range(30):
        managed = await obj_manager.call_get_managed_objects()
        for path, interfaces in managed.items():
            if not path.startswith(device_path + "/"):
                continue

            char_props = interfaces.get(BLUEZ_CHAR_IFACE)
            if not char_props:
                continue

            uuid_value = variant_value(char_props.get("UUID", ""))
            if not isinstance(uuid_value, str):
                continue
            uuid_value = uuid_value.lower()

            if uuid_value == write_uuid.lower():
                write_path = path
            elif uuid_value == notify_uuid.lower():
                notify_path = path

        if write_path:
            return write_path, notify_path

        await asyncio.sleep(0.1)

    raise RuntimeError(f"BlueZ D-Bus could not resolve write characteristic {write_uuid}")


async def send_payload_over_bluez_dbus(
    payload: bytes,
    *,
    address: str,
    device_path: str,
    write_uuid: str,
    notify_uuid: str,
    requested_chunk_size: int,
    enable_notify: bool,
    write_delay_s: float,
) -> dict[str, Any]:
    from dbus_fast import Variant
    from dbus_fast.aio import MessageBus
    from dbus_fast.constants import BusType

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    if not device_path:
        device_path = await resolve_bluez_device_path(bus, address)

    write_types = parse_write_types()
    write_retries = env_int("T02_BLUEZ_DBUS_WRITE_RETRIES", 2)
    connect_retries = env_int("T02_BLUEZ_DBUS_CONNECT_RETRIES", 3)
    session_attempts = max(1, env_int("T02_BLUEZ_DBUS_SESSION_ATTEMPTS", 3))
    min_chunk_size = max(1, env_int("T02_BLUEZ_DBUS_MIN_CHUNK_SIZE", 5))
    max_write_delay_s = env_float("T02_BLUEZ_DBUS_MAX_WRITE_DELAY_S", 0.1)
    effective_chunk_size = min(requested_chunk_size, env_int("T02_BLUEZ_DBUS_CHUNK_SIZE", 20))
    bootstrap_chunks = max(0, env_int("T02_NOTIFY_BOOTSTRAP_CHUNKS", 4))
    credit_wait_s = env_float("T02_NOTIFY_CREDIT_WAIT_S", 0.2)

    session_failures: list[dict[str, Any]] = []
    total_connect_attempts = 0
    last_error = None

    for session_attempt in range(1, session_attempts + 1):
        dev_obj = await get_bluez_proxy_object(bus, device_path)
        dev_iface = dev_obj.get_interface(BLUEZ_DEVICE_IFACE)
        props_iface = dev_obj.get_interface(DBUS_PROPERTIES_IFACE)

        connect_attempt = await connect_bluez_device(dev_iface, props_iface, retries=connect_retries)
        total_connect_attempts += connect_attempt
        await wait_for_bluez_property(
            props_iface,
            BLUEZ_DEVICE_IFACE,
            "ServicesResolved",
            expected_value=True,
            attempts=env_int("T02_BLUEZ_DBUS_SERVICES_RESOLVED_POLLS", 40),
            delay_s=env_float("T02_BLUEZ_DBUS_SERVICES_RESOLVED_DELAY_S", 0.1),
        )

        write_path, notify_path = await resolve_bluez_characteristic_paths(bus, device_path, write_uuid, notify_uuid)
        char_obj = await get_bluez_proxy_object(bus, write_path)
        char_iface = char_obj.get_interface(BLUEZ_CHAR_IFACE)

        notify_enabled = False
        notify_error = None
        notify_char_iface = None
        notify_props_iface = None
        credits = 0
        credit_packets_seen = 0
        credits_received = 0
        credit_event = asyncio.Event()

        def on_properties_changed(interface_name, changed, _invalidated):
            nonlocal credits
            nonlocal credit_packets_seen
            nonlocal credits_received
            if interface_name != BLUEZ_CHAR_IFACE:
                return

            data = bytes_value(changed.get("Value"))
            if len(data) >= 2 and data[0] == 0x01:
                credit_packets_seen += 1
                credits += int(data[1])
                credits_received += int(data[1])
                credit_event.set()

        if enable_notify and notify_path:
            try:
                notify_obj = await get_bluez_proxy_object(bus, notify_path)
                notify_char_iface = notify_obj.get_interface(BLUEZ_CHAR_IFACE)
                notify_props_iface = notify_obj.get_interface(DBUS_PROPERTIES_IFACE)
                notify_props_iface.on_properties_changed(on_properties_changed, unpack_variants=True)
                await notify_char_iface.call_start_notify()
                notify_enabled = True
            except Exception as e:
                notify_error = str(e)
                if notify_props_iface is not None:
                    try:
                        notify_props_iface.off_properties_changed(on_properties_changed, unpack_variants=True)
                    except Exception:
                        pass
                    notify_props_iface = None
        elif enable_notify and not notify_path:
            notify_error = f"Notify characteristic missing: {notify_uuid}"

        session_result = None
        session_error = None
        last_offset = 0

        try:
            i = 0
            chunks_sent = 0
            while i < len(payload):
                if notify_enabled and credits <= 0 and chunks_sent >= bootstrap_chunks:
                    credit_event.clear()
                    try:
                        await asyncio.wait_for(credit_event.wait(), timeout=credit_wait_s)
                    except asyncio.TimeoutError:
                        await asyncio.sleep(write_delay_s)

                chunk = payload[i : i + effective_chunk_size]
                last_offset = i

                last_chunk_error = None
                for attempt in range(1, write_retries + 1):
                    for write_type in write_types:
                        try:
                            await char_iface.call_write_value(chunk, {"type": Variant("s", write_type)})
                            last_chunk_error = None
                            break
                        except Exception as e:
                            last_chunk_error = e
                    if last_chunk_error is None:
                        break
                    if is_disconnect_error(last_chunk_error):
                        break
                    await asyncio.sleep(write_delay_s * attempt)

                if last_chunk_error is not None:
                    raise RuntimeError(
                        "BlueZ D-Bus write failed at offset "
                        f"{i} (len={len(chunk)}, write_types={write_types}, chunk_size={effective_chunk_size}): "
                        f"{last_chunk_error}"
                    ) from last_chunk_error

                i += len(chunk)
                chunks_sent += 1

                if notify_enabled and credits > 0:
                    credits -= 1

                await asyncio.sleep(write_delay_s)

            await asyncio.sleep(1.0)
            session_result = {
                "backend": "bluez-dbus",
                "chunk_size": effective_chunk_size,
                "write_delay_s": write_delay_s,
                "write_types": write_types,
                "write_retries": write_retries,
                "connect_attempt": connect_attempt,
                "connect_attempt_total": total_connect_attempts,
                "session_attempt": session_attempt,
                "session_failures": session_failures,
                "device_path": device_path,
                "write_path": write_path,
                "notify_path": notify_path,
                "notify_requested": enable_notify,
                "notify_enabled": notify_enabled,
                "notify_error": notify_error,
                "credit_packets_seen": credit_packets_seen,
                "credits_received": credits_received,
                "max_write_without_response_size": None,
            }
        except Exception as e:
            session_error = e
        finally:
            if notify_enabled and notify_char_iface is not None:
                try:
                    await notify_char_iface.call_stop_notify()
                except Exception:
                    pass
            if notify_props_iface is not None:
                try:
                    notify_props_iface.off_properties_changed(on_properties_changed, unpack_variants=True)
                except Exception:
                    pass
            try:
                await dev_iface.call_disconnect()
            except Exception:
                pass

        if session_result is not None:
            return session_result

        last_error = session_error
        assert last_error is not None

        if session_attempt >= session_attempts or not is_disconnect_error(last_error):
            raise RuntimeError(
                f"{last_error}; notify_requested={enable_notify}; session_failures={session_failures}"
            ) from last_error

        session_failures.append(
            {
                "session_attempt": session_attempt,
                "offset": last_offset,
                "error": str(last_error),
                "chunk_size": effective_chunk_size,
                "write_delay_s": write_delay_s,
            }
        )
        if last_offset > 0:
            write_delay_s = min(max_write_delay_s, write_delay_s * 2)
            midstream_failures = sum(1 for failure in session_failures if int(failure["offset"]) > 0)
            if midstream_failures >= 2:
                effective_chunk_size = max(min_chunk_size, effective_chunk_size // 2)
        await asyncio.sleep(write_delay_s)

    raise RuntimeError(f"BlueZ D-Bus session failed after {session_attempts} attempts: {last_error}")


def should_use_bluez_dbus(dev) -> bool:
    if not sys.platform.startswith("linux"):
        return False
    if not env_flag("T02_USE_BLUEZ_DBUS", True):
        return False
    details = getattr(dev, "details", None) or {}
    return bool(details.get("path"))


async def send_payload_over_bleak(
    payload: bytes,
    *,
    dev,
    write_uuid: str,
    notify_uuid: str,
    connect_timeout: float,
    requested_chunk_size: int,
    enable_notify: bool,
    write_response: bool,
    write_delay_s: float,
) -> dict[str, Any]:
    credits = 0
    credit_event = asyncio.Event()

    def on_notify(_, data: bytearray):
        nonlocal credits
        if len(data) >= 2 and data[0] == 0x01:
            credits += int(data[1])
            credit_event.set()

    async with BleakClient(dev, timeout=connect_timeout) as client:
        if not client.is_connected:
            raise RuntimeError("BLE connect returned a disconnected client")

        write_char = resolve_characteristic(client, write_uuid)
        if write_char is None:
            raise RuntimeError(f"BLE write characteristic missing: {write_uuid}")

        notify_char = resolve_characteristic(client, notify_uuid)
        notify_error = None
        notify_enabled = False

        effective_chunk_size = requested_chunk_size
        max_no_response = getattr(write_char, "max_write_without_response_size", None)
        if not write_response and isinstance(max_no_response, int) and max_no_response > 0:
            effective_chunk_size = min(requested_chunk_size, max_no_response)

        if enable_notify and notify_char is not None:
            try:
                await client.start_notify(notify_char, on_notify)
                notify_enabled = True
            except Exception as e:
                notify_error = str(e)

        i = 0
        while i < len(payload):
            if notify_enabled and credits <= 0:
                credit_event.clear()
                try:
                    await asyncio.wait_for(credit_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    await asyncio.sleep(write_delay_s)

            chunk = payload[i : i + effective_chunk_size]
            try:
                await client.write_gatt_char(write_char, chunk, response=write_response)
            except Exception as e:
                raise RuntimeError(
                    "BLE write failed at offset "
                    f"{i} (len={len(chunk)}, response={write_response}, chunk_size={effective_chunk_size}): {e}"
                ) from e
            i += len(chunk)

            if notify_enabled and credits > 0:
                credits -= 1
            else:
                await asyncio.sleep(write_delay_s)

        await asyncio.sleep(1.0)

        if notify_enabled:
            try:
                await client.stop_notify(notify_char)
            except Exception:
                pass

        return {
            "backend": "bleak",
            "chunk_size": effective_chunk_size,
            "write_response": write_response,
            "notify_enabled": notify_enabled,
            "notify_error": notify_error,
            "max_write_without_response_size": max_no_response,
        }


async def send_payload_over_rfcomm(
    payload: bytes,
    *,
    device: str,
) -> dict[str, Any]:
    rfcomm_chunk_size = env_int("T02_RFCOMM_CHUNK_SIZE", 256)
    rfcomm_chunk_delay_s = env_float("T02_RFCOMM_CHUNK_DELAY_S", 0.0)
    rfcomm_raw_mode = env_flag("T02_RFCOMM_RAW_MODE", True)
    rfcomm_drain_per_chunk = env_flag("T02_RFCOMM_DRAIN_PER_CHUNK", True)
    await asyncio.to_thread(
        write_rfcomm_payload,
        payload,
        device=device,
        chunk_size=rfcomm_chunk_size,
        chunk_delay_s=rfcomm_chunk_delay_s,
        raw_mode=rfcomm_raw_mode,
        drain_per_chunk=rfcomm_drain_per_chunk,
    )
    await asyncio.sleep(1.0)
    return {
        "backend": "rfcomm",
        "device": device,
        "chunk_size": rfcomm_chunk_size,
        "chunk_delay_s": rfcomm_chunk_delay_s,
        "raw_mode": rfcomm_raw_mode,
        "drain_per_chunk": rfcomm_drain_per_chunk,
    }


async def send_payload_over_ble(
    payload: bytes,
    *,
    address: str,
    write_uuid: str,
    notify_uuid: str,
    rfcomm_device: str = "",
    use_rfcomm_if_available: bool | None = None,
    scan_timeout: float = 20.0,
    connect_timeout: float = 20.0,
    requested_chunk_size: int = 180,
    enable_notify: bool | None = None,
    write_response: bool | None = None,
    write_delay_s: float | None = None,
) -> dict[str, Any]:
    if not rfcomm_device:
        rfcomm_device = env_str("T02_RFCOMM_DEVICE")
    if use_rfcomm_if_available is None:
        use_rfcomm_if_available = env_flag("T02_USE_RFCOMM_IF_AVAILABLE", False)
    if not rfcomm_device and use_rfcomm_if_available:
        rfcomm_device = first_existing_path(
            [
                "/dev/rfcomm0",
                "/dev/rfcomm1",
            ]
        )
    prefer_bluez_dbus = sys.platform.startswith("linux") and env_flag("T02_USE_BLUEZ_DBUS", True)
    if enable_notify is None:
        enable_notify = env_flag("T02_ENABLE_NOTIFY", False)
    if write_response is None:
        write_response = env_flag("T02_WRITE_WITH_RESPONSE", False)
    if write_delay_s is None:
        write_delay_s = env_float("T02_WRITE_DELAY_S", 0.01)

    try:
        if rfcomm_device:
            return await send_payload_over_rfcomm(payload, device=rfcomm_device)

        if prefer_bluez_dbus:
            try:
                return await send_payload_over_bluez_dbus(
                    payload,
                    address=address,
                    device_path="",
                    write_uuid=write_uuid,
                    notify_uuid=notify_uuid,
                    requested_chunk_size=requested_chunk_size,
                    enable_notify=enable_notify,
                    write_delay_s=write_delay_s,
                )
            except Exception as e:
                message = str(e)
                if (
                    "could not resolve device path for address" not in message
                    and "could not resolve write characteristic" not in message
                ):
                    raise

        dev = await BleakScanner.find_device_by_address(address, timeout=scan_timeout)
        if not dev:
            raise RuntimeError("Printer not found (is it ON? not connected to another device?)")

        if should_use_bluez_dbus(dev):
            device_path = (getattr(dev, "details", None) or {}).get("path", "")
            try:
                return await send_payload_over_bluez_dbus(
                    payload,
                    address=address,
                    device_path=device_path,
                    write_uuid=write_uuid,
                    notify_uuid=notify_uuid,
                    requested_chunk_size=requested_chunk_size,
                    enable_notify=enable_notify,
                    write_delay_s=write_delay_s,
                )
            except Exception as e:
                if "could not resolve write characteristic" not in str(e):
                    raise

        return await send_payload_over_bleak(
            payload,
            dev=dev,
            write_uuid=write_uuid,
            notify_uuid=notify_uuid,
            connect_timeout=connect_timeout,
            requested_chunk_size=requested_chunk_size,
            enable_notify=enable_notify,
            write_response=write_response,
            write_delay_s=write_delay_s,
        )
    except Exception as e:
        if "br-connection-not-supported" in str(e):
            raise RuntimeError(
                "BLE connect failed with br-connection-not-supported. "
                "Remove the printer from BlueZ and reconnect without pairing."
            ) from e
        raise RuntimeError(f"BLE session failed: {e}") from e
