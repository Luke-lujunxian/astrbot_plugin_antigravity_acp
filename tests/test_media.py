import asyncio
import base64
import binascii
import struct
import unittest
import zlib
from unittest.mock import AsyncMock, Mock, patch

from agy_provider.config import Settings
from agy_provider.errors import AgyError
from agy_provider.media import ImageFingerprints, _download, _jpeg, prepare_media, validate_image
from agy_provider.messages import digest

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


def _seg(marker: int, body: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(body) + 2) + body


def _sof(marker: int = 0xC0, *, bits: int = 8, width: int = 4, height: int = 4, components: int = 3) -> bytes:
    header = bytes([bits]) + struct.pack(">HH", height, width) + bytes([components])
    comps = b"".join(bytes([idx + 1, 0x11, 0]) for idx in range(components))
    return _seg(marker, header + comps)


def _sos(components: int = 3) -> bytes:
    body = bytes([components]) + b"".join(bytes([idx + 1, 0x00]) for idx in range(components)) + b"\x00\x3f\x00"
    return _seg(0xDA, body)


def _baseline_jpeg(*, extra_segment: bytes = b"", entropy: bytes = b"\x12\x34\xff\x00\x56\xff\xd0\x78") -> bytes:
    return (
        SOI
        + _seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
        + extra_segment
        + _sof(0xC0)
        + _seg(0xC4, b"\x00\x01\x02\x03")
        + _sos()
        + entropy
        + EOI
    )


class JpegMediaTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(enable_images=True)

    def test_wechat_24b_trailer_after_eoi_accepted_and_trimmed(self):
        clean = _baseline_jpeg()
        trailer = b"WX_META_24_BYTES_TRAILER"
        self.assertEqual(len(trailer), 24)
        block = validate_image(clean + trailer, "image/jpeg", self.settings)
        self.assertEqual(block["mimeType"], "image/jpeg")
        self.assertEqual(base64.b64decode(block["data"]), clean)

    def test_trailer_with_embedded_eoi_trims_at_first_structural_eoi(self):
        # Segment payload containing FFD9 must be skipped; trailer FFD9 must be ignored.
        clean = _baseline_jpeg(extra_segment=_seg(0xE1, b"EXIF\x00\x00\xff\xd9thumb"))
        trailer = b"wx\xff\xd9extra_meta\xff\xd9"
        block = validate_image(clean + trailer, "image/jpeg", self.settings)
        self.assertEqual(base64.b64decode(block["data"]), clean)

    def test_truncated_jpeg_without_eoi_raises_image_eoi(self):
        clean_without_eoi = _baseline_jpeg()[:-2]
        samples = (
            clean_without_eoi,
            clean_without_eoi + b"\xff",  # trailing 0xFF inside entropy
            SOI + _seg(0xFE, b"comment only"),
            b"\xff\xd8\xff",
            b"\xff\xd8\xff\xff\xff",
        )
        for sample in samples:
            with self.subTest(sample=sample[-8:]):
                with self.assertRaises(AgyError) as caught:
                    validate_image(sample, "image/jpeg", self.settings)
                self.assertEqual(caught.exception.code, "IMAGE_EOI")

    def test_eoi_before_frame_or_scan_rejected(self):
        for sample in (
            SOI + EOI,
            SOI + _seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00") + EOI,
            SOI + _sof(0xC0) + EOI,
        ):
            with self.subTest(length=len(sample)):
                with self.assertRaises(AgyError) as caught:
                    validate_image(sample, "image/jpeg", self.settings)
                self.assertEqual(caught.exception.code, "IMAGE_FORMAT")
                self.assertIn("JPEG 缺少图像帧或扫描数据。", str(caught.exception))

        with self.assertRaises(AgyError) as caught:
            validate_image(SOI + _sos() + b"\x11\x22" + EOI, "image/jpeg", self.settings)
        self.assertEqual(caught.exception.code, "IMAGE_FORMAT")
        self.assertIn("JPEG 扫描头无效或缺少图像帧。", str(caught.exception))

    def test_progressive_multiscan_jpeg_accepted_and_trimmed(self):
        progressive = (
            SOI
            + _seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
            + _sof(0xC2)
            + _seg(0xC4, b"\x00\x01")
            + _sos(3)
            + b"\xaa\xff\x00\xbb\xff\xd1\xcc"
            + _seg(0xC4, b"\x10\x02")
            + _sos(1)
            + b"\xdd\xee\xff\x00\x11"
            + _sos(1)
            + b"\x22\x33"
            + EOI
        )
        trailer = b"wechat_progressive_meta\xff\xd9"
        block = validate_image(progressive + trailer, "image/jpeg", self.settings)
        self.assertEqual(base64.b64decode(block["data"]), progressive)

    def test_marker_structure_error_messages(self):
        cases = (
            (
                SOI + _seg(0xE0, b"test") + b"\x00\x01",
                "JPEG 标记结构无效。",
            ),
            (
                SOI + b"\xff\xe0\x00",
                "JPEG 标记长度被截断。",
            ),
            (
                SOI + b"\xff\xe0\x00\x01",
                "JPEG 数据段长度无效或被截断。",
            ),
            (
                SOI + b"\xff\xe0\x00\x20abc",
                "JPEG 数据段长度无效或被截断。",
            ),
            (
                SOI + _sof(0xC1),
                "JPEG 包含无效或不支持的标记。",
            ),
            (
                SOI + _seg(0xDC, b"\x00\x10"),
                "JPEG 包含无效或不支持的标记。",
            ),
            (
                SOI + _sof(0xC0, bits=12),
                "JPEG 帧头无效或不是 8 位图像。",
            ),
            (
                SOI + _sof(0xC0) + _sof(0xC0),
                "JPEG 帧头无效或不是 8 位图像。",
            ),
            (
                SOI + _sof(0xC0, components=4),
                "JPEG 仅支持 8 位灰度或 RGB。",
            ),
        )
        for sample, expected_text in cases:
            with self.subTest(expected=expected_text):
                with self.assertRaises(AgyError) as caught:
                    validate_image(sample, "image/jpeg", self.settings)
                self.assertEqual(caught.exception.code, "IMAGE_FORMAT")
                self.assertIn(expected_text, str(caught.exception))

        # Repeated 0xFF fill bytes and malformed entropy bytes must always terminate.
        with self.assertRaises(AgyError) as caught:
            _jpeg(SOI + b"\xff" * 2048, self.settings.image_max_pixels)
        self.assertEqual(caught.exception.code, "IMAGE_EOI")

    def test_byte_budget_checked_before_trimming(self):
        settings = Settings(enable_images=True, image_max_bytes=1024)
        padded_comment = _seg(0xFE, b"x" * 900)
        clean = _baseline_jpeg(extra_segment=padded_comment)
        self.assertLessEqual(len(clean), 1024)
        with_trailer = clean + b"t" * (1025 - len(clean))
        self.assertGreater(len(with_trailer), 1024)

        # Trimmed image fits within budget, but raw payload must be rejected first.
        validate_image(clean, "image/jpeg", settings)
        with self.assertRaises(AgyError) as caught:
            validate_image(with_trailer, "image/jpeg", settings)
        self.assertEqual(caught.exception.code, "IMAGE_BYTES")


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    crc = binascii.crc32(kind + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)


def _build_png(*, color: int = 2, extra_chunks: list[bytes] | None = None, raw_rows: bytes | None = None) -> bytes:
    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, color, 0, 0, 0)
    if raw_rows is None:
        channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
        raw_rows = (b"\x00" + b"\x10" * (2 * channels)) * 2
    idat = zlib.compress(raw_rows)
    chunks = [_png_chunk(b"IHDR", ihdr), *(extra_chunks or []), _png_chunk(b"IDAT", idat), _png_chunk(b"IEND", b"")]
    return b"\x89PNG\r\n\x1a\n" + b"".join(chunks)


class PngMediaTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(enable_images=True)

    def test_png_strips_iccp_itxt_ztxt_and_rejects_corrupt_crc(self):
        iccp = _png_chunk(b"iCCP", b"Display P3\x00\x00" + zlib.compress(b"icc-profile"))
        itxt = _png_chunk(b"iTXt", b"XML:com.adobe.xmp\x00\x00\x00\x00\x00<xmp/>")
        ztxt = _png_chunk(b"zTXt", b"Software\x00\x00" + zlib.compress(b"Snipaste"))
        raw = _build_png(extra_chunks=[iccp, itxt, ztxt])
        clean_expected = _build_png()

        block = validate_image(raw, "image/png", self.settings)
        decoded = base64.b64decode(block["data"])
        self.assertEqual(decoded, clean_expected)
        for marker in (b"iCCP", b"iTXt", b"zTXt"):
            self.assertNotIn(marker, decoded)

        # 损坏 CRC 的辅助块依然必须被拒绝
        corrupt = raw[:-16] + b"\xff" + raw[-15:]
        with self.assertRaises(AgyError):
            validate_image(corrupt, "image/png", self.settings)

    def test_indexed_palette_png_accepted_and_invalid_plte_rejected(self):
        plte = _png_chunk(b"PLTE", b"\xff\x00\x00\x00\xff\x00")
        indexed = _build_png(color=3, extra_chunks=[plte], raw_rows=b"\x00\x00\x01\x00\x01\x00")
        block = validate_image(indexed, "image/png", self.settings)
        self.assertEqual(base64.b64decode(block["data"]), indexed)

        # 索引色缺少 PLTE 拒绝
        with self.assertRaises(AgyError) as missing_plte:
            validate_image(_build_png(color=3), "image/png", self.settings)
        self.assertEqual(missing_plte.exception.code, "IMAGE_FORMAT")

        # 灰度图携带 PLTE 拒绝
        with self.assertRaises(AgyError) as gray_plte:
            validate_image(_build_png(color=0, extra_chunks=[plte]), "image/png", self.settings)
        self.assertEqual(gray_plte.exception.code, "IMAGE_FORMAT")


class DeclaredMimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(enable_images=True, image_max_count=1, keep_recent_image_turns=0)

    async def test_inline_mislabels_dedupe_and_keep_historical_identity(self):
        for data, actual, declared in (
            (_build_png(), "image/png", "image/jpg"),
            (_baseline_jpeg(), "image/jpeg", "image/png"),
        ):
            with self.subTest(actual=actual):
                encoded = base64.b64encode(data).decode()
                inline = {"type": "image", "mimeType": declared, "data": encoded}
                url = f"data:{declared};base64,{encoded}"
                parts = [inline, {"type": "image_url", "image_url": {"url": url}}]
                contexts = [{"role": "user", "content": parts}]
                expected = dict(inline, mimeType=actual)
                cache = ImageFingerprints()
                current, _ = await prepare_media(
                    contexts, None, None, None, self.settings, cache=cache, scope="test"
                )
                self.assertEqual(current[0]["content"], [expected])
                for prior in (cache, ImageFingerprints()):
                    history, _ = await prepare_media(
                        contexts, "next", None, None, self.settings, cache=prior, scope="test"
                    )
                    self.assertEqual(history[0]["content"], [
                        {"type": "historical_image", "image_sha256": digest(expected)}
                    ])

    async def test_http_content_type_is_only_a_hint_for_supported_responses(self):
        png = _build_png()
        for mime, body, error in (
            ("image/jpeg", png, None), ("image/jpg", png, None),
            ("application/octet-stream", png, None),
            ("application/octet-stream", png[:-1], "IMAGE"),
            ("text/plain", png, "IMAGE_MIME"), ("", png, "IMAGE_MIME"),
        ):
            with self.subTest(mime=mime, error=error):
                reader = asyncio.StreamReader()
                reader.feed_data(f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\n\r\n".encode() + body)
                reader.feed_eof()
                writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
                with patch("agy_provider.media._resolve", return_value="8.8.8.8"), patch(
                    "asyncio.open_connection", return_value=(reader, writer)
                ):
                    request = prepare_media([], "now", None, ["http://example.test/a"], self.settings)
                    if error:
                        with self.assertRaises(AgyError) as caught:
                            await request
                        self.assertEqual(caught.exception.code, error)
                    else:
                        _, blocks = await request
                        self.assertEqual(blocks, [validate_image(png, None, self.settings)])

    async def test_unsupported_inline_declarations_still_rejected_for_valid_bytes(self):
        png = _build_png()
        encoded = base64.b64encode(png).decode()
        for mime in ("application/octet-stream", "image/gif", "image/svg+xml", "text/plain", "application/pdf"):
            with self.subTest(mime=mime):
                with self.assertRaises(AgyError) as caught:
                    validate_image(png, mime, self.settings)
                self.assertEqual(caught.exception.code, "IMAGE_MIME")
                with self.assertRaises(AgyError):
                    await prepare_media([], "now", None, [f"data:{mime};base64,{encoded}"], self.settings)

    async def test_image_redirects_preserve_https(self):
        png = _build_png()
        for origin, location, allowed in (
            ("https", "http://cdn.example.test/image.png", False),
            ("https", "https://cdn.example.test/image.png", True),
            ("https", "/image.png", True),
            ("http", "https://cdn.example.test/image.png", True),
        ):
            with self.subTest(origin=origin, location=location):
                redirect, success = asyncio.StreamReader(), asyncio.StreamReader()
                redirect.feed_data(
                    f"HTTP/1.1 302 Found\r\nLocation: {location}\r\n\r\n".encode("ascii")
                )
                success.feed_data(b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n\r\n" + png)
                redirect.feed_eof()
                success.feed_eof()
                writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
                with (
                    patch("agy_provider.media._resolve", return_value="8.8.8.8") as resolve,
                    patch("asyncio.open_connection", side_effect=[(redirect, writer), (success, writer)]) as connect,
                ):
                    download = _download(f"{origin}://images.example.test/start", self.settings)
                    if allowed:
                        self.assertEqual(await download, (png, "image/png"))
                        self.assertEqual(connect.await_count, 2)
                        hostname = "images.example.test" if location.startswith("/") else "cdn.example.test"
                        self.assertEqual(connect.await_args.kwargs["server_hostname"], hostname)
                    else:
                        with self.assertRaises(AgyError) as caught:
                            await download
                        self.assertEqual(caught.exception.code, "IMAGE_DOWNLOAD")
                        resolve.assert_awaited_once_with("images.example.test", 443)
                        self.assertEqual(connect.await_count, 1)


if __name__ == "__main__":
    unittest.main()
