import asyncio
import os
from io import BytesIO
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import JSONResponse
from PIL import Image

from t02_ble import send_payload_over_ble

# ====== Printer BLE config ======
ADDR = "D9:A3:A7:17:16:59"
FF02 = "0000ff02-0000-1000-8000-00805f9b34fb"  # write
FF03 = "0000ff03-0000-1000-8000-00805f9b34fb"  # notify

# ====== Protocol framing (based on vivier/phomemo-tools) ======
HEADER = b"\x1b\x40\x1b\x61\x01\x1f\x11\x02\x04"
FOOTER = b"\x1b\x64\x02\x1b\x64\x02\x1f\x11\x08\x1f\x11\x0e\x1f\x11\x07\x1f\x11\x09"

PRINTER_WIDTH = 384
BYTES_PER_LINE = PRINTER_WIDTH // 8  # 48

# ====== Server config ======
SAVE_PREVIEW = True
PREVIEW_DIR = Path("out/previews")
CHUNK_SIZE = 180  # safe BLE chunk size
PRINT_TIMEOUT_S = 60
RFCOMM_CANDIDATES = ("/dev/rfcomm0", "/dev/rfcomm1")


def marker_for_lines(lines: int) -> bytes:
    if not (1 <= lines <= 256):
        raise ValueError("lines must be 1..256")
    return (
        (0x761D).to_bytes(2, "little")
        + (0x0030).to_bytes(2, "little")  # 48 bytes (384 dots)
        + (0x0030).to_bytes(2, "little")
        + (lines - 1).to_bytes(2, "little")
    )


def pack_line(img_1bit: Image.Image, y: int) -> bytes:
    out = bytearray()
    for xb in range(BYTES_PER_LINE):
        b = 0
        for bit in range(8):
            x = xb * 8 + bit
            # In mode '1': 0 is black, 255 is white
            if img_1bit.getpixel((x, y)) == 0:
                b |= 1 << (7 - bit)
        # phomemo-tools workaround for 0x0A bytes
        if b == 0x0A:
            b = 0x14
        out.append(b)
    return bytes(out)


def preprocess_image_bytes(image_bytes: bytes) -> Image.Image:
    img = Image.open(BytesIO(image_bytes)).convert("L")  # grayscale

    w, h = img.size
    if w <= 0 or h <= 0:
        raise ValueError("Invalid image dimensions")

    new_h = max(1, int(h * (PRINTER_WIDTH / w)))
    img = img.resize((PRINTER_WIDTH, new_h), resample=Image.LANCZOS)

    # 1-bit with dithering (good for photos). For logos, you may prefer thresholding.
    img_1bit = img.convert("1")

    return img_1bit


def build_job(img_1bit: Image.Image) -> bytes:
    job = bytearray()
    job += HEADER

    remaining = img_1bit.height
    y = 0
    while remaining > 0:
        block = min(256, remaining)
        job += marker_for_lines(block)
        for _ in range(block):
            job += pack_line(img_1bit, y)
            y += 1
        remaining -= block

    job += FOOTER
    return bytes(job)


def resolve_service_rfcomm_device() -> str:
    explicit = os.getenv("T02_RFCOMM_DEVICE", "").strip()
    if explicit:
        return explicit

    for candidate in RFCOMM_CANDIDATES:
        if os.path.exists(candidate) and os.access(candidate, os.W_OK):
            return candidate

    return ""


async def send_job_over_ble(payload: bytes) -> dict:
    rfcomm_device = resolve_service_rfcomm_device()
    return await send_payload_over_ble(
        payload,
        address=ADDR,
        write_uuid=FF02,
        notify_uuid=FF03,
        rfcomm_device=rfcomm_device,
        use_rfcomm_if_available=False,
        requested_chunk_size=CHUNK_SIZE,
        connect_timeout=20.0,
        scan_timeout=20.0,
    )


app = FastAPI(title="Phomemo T02 Print Server")

# Single-printer guard: don’t overlap print jobs
print_lock = asyncio.Lock()


@app.post("/print")
async def print_png(file: UploadFile = File(...)):
    # Basic type check (don’t rely on it alone)
    if not (file.content_type or "").startswith("image/"):
        raise HTTPException(status_code=415, detail="Upload must be an image (PNG/JPG/etc).")

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file.")

    try:
        img_1bit = preprocess_image_bytes(data)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not decode/process image: {e}")

    if SAVE_PREVIEW:
        PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        preview_path = PREVIEW_DIR / f"{Path(file.filename or 'upload').stem}_1bit.png"
        try:
            img_1bit.save(preview_path)
        except Exception:
            preview_path = None
    else:
        preview_path = None

    payload = build_job(img_1bit)

    # Prevent overlapping jobs
    async with print_lock:
        try:
            ble_debug = await asyncio.wait_for(send_job_over_ble(payload), timeout=PRINT_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="Print timed out.")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Print failed: {e}")

    return JSONResponse(
        {
            "ok": True,
            "bytes_sent": len(payload),
            "preview_saved": str(preview_path) if preview_path else None,
            "filename": file.filename,
            "ble": ble_debug,
        }
    )


@app.get("/health")
async def health():
    return {"ok": True}
