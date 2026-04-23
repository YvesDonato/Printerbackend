import argparse
import asyncio
import sys
from pathlib import Path

TMP_QR_LIB = "/tmp/t02-qrcode-lib"
if TMP_QR_LIB not in sys.path:
    sys.path.insert(0, TMP_QR_LIB)

try:
    import qrcode
except ModuleNotFoundError as exc:
    raise SystemExit(
        "Missing qrcode library at /tmp/t02-qrcode-lib. Reuse the earlier temp install or add qrcode to the environment."
    ) from exc

from PIL import Image

from t02_ble import send_payload_over_ble

ADDR = "D9:A3:A7:17:16:59"
FF02 = "0000ff02-0000-1000-8000-00805f9b34fb"
FF03 = "0000ff03-0000-1000-8000-00805f9b34fb"

HEADER = b"\x1b\x40\x1b\x61\x01\x1f\x11\x02\x04"
FOOTER = b"\x1b\x64\x02\x1b\x64\x02\x1f\x11\x08\x1f\x11\x0e\x1f\x11\x07\x1f\x11\x09"

PRINTER_WIDTH = 384
BYTES_PER_LINE = PRINTER_WIDTH // 8


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate a QR image and print it as T02 raster data.")
    parser.add_argument("content", nargs="?", default="https://example.com", help="Text or URL to encode.")
    parser.add_argument("--size", type=int, default=144, help="Target QR image size in pixels.")
    parser.add_argument("--border", type=int, default=2, help="QR quiet-zone modules.")
    parser.add_argument("--error-level", choices=["L", "M", "Q", "H"], default="M")
    parser.add_argument("--margin-y", type=int, default=12, help="White margin above and below the QR image.")
    parser.add_argument("--save-preview", default="out/qr_raster_preview.png", help="Preview output path.")
    return parser.parse_args()


def qr_error_level(level: str):
    return {
        "L": qrcode.constants.ERROR_CORRECT_L,
        "M": qrcode.constants.ERROR_CORRECT_M,
        "Q": qrcode.constants.ERROR_CORRECT_Q,
        "H": qrcode.constants.ERROR_CORRECT_H,
    }[level]


def build_qr_image(
    content: str,
    size: int,
    border: int,
    error_level: str,
    margin_y: int,
    preview_path: str,
) -> Image.Image:
    qr = qrcode.QRCode(border=border, error_correction=qr_error_level(error_level), box_size=8)
    qr.add_data(content)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("1")
    img = img.resize((size, size), resample=Image.NEAREST)

    canvas = Image.new("1", (PRINTER_WIDTH, size + (margin_y * 2)), 1)
    canvas_x = (PRINTER_WIDTH - size) // 2
    canvas.paste(img, (canvas_x, margin_y))

    outp = Path(preview_path)
    outp.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(outp)
    print("Saved preview:", outp.resolve())
    print("Prepared bitmap:", canvas.width, "x", canvas.height)
    return canvas


def marker_for_lines(lines: int) -> bytes:
    if not (1 <= lines <= 256):
        raise ValueError("lines must be 1..256")
    return (
        (0x761D).to_bytes(2, "little")
        + (0x0030).to_bytes(2, "little")
        + (0x0030).to_bytes(2, "little")
        + (lines - 1).to_bytes(2, "little")
    )


def pack_line(img_1bit: Image.Image, y: int) -> bytes:
    out = bytearray()
    for xb in range(BYTES_PER_LINE):
        b = 0
        for bit in range(8):
            x = (xb * 8) + bit
            if img_1bit.getpixel((x, y)) == 0:
                b |= 1 << (7 - bit)
        if b == 0x0A:
            b = 0x14
        out.append(b)
    return bytes(out)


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


async def main() -> None:
    args = parse_args()
    img = build_qr_image(
        args.content,
        size=args.size,
        border=args.border,
        error_level=args.error_level,
        margin_y=args.margin_y,
        preview_path=args.save_preview,
    )
    payload = build_job(img)
    print("Payload size:", len(payload), "bytes")
    result = await send_payload_over_ble(
        payload,
        address=ADDR,
        write_uuid=FF02,
        notify_uuid=FF03,
        requested_chunk_size=180,
        connect_timeout=20.0,
        scan_timeout=20.0,
    )
    print("BLE:", result)


if __name__ == "__main__":
    asyncio.run(main())
