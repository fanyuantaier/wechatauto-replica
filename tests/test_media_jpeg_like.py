"""_jpeg_like() 必须按标准 JPEG 段结构校验，不依赖微信客户端。"""

import unittest

from wechatauto.media import _jpeg_like


class JpegLikeTests(unittest.TestCase):
    def test_exif_app1_with_large_segment_length_is_accepted(self):
        # APP1 段长 0x11F8 = 4600 字节：手机/相机原图的常态
        self.assertTrue(_jpeg_like(b"\xff\xd8\xff\xe1\x11\xf8Exif\x00\x00MM\x00*"))

    def test_jfif_app0_is_accepted(self):
        self.assertTrue(_jpeg_like(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01"))

    def test_other_valid_segment_headers_are_accepted(self):
        self.assertTrue(_jpeg_like(b"\xff\xd8\xff\xe2\x00\x2cICC_PROFILE\x00\x00"))
        self.assertTrue(_jpeg_like(b"\xff\xd8\xff\xe5\x00\x1cAPP5META\x00\x00"))
        self.assertTrue(_jpeg_like(b"\xff\xd8\xff\xed\x00\x38Photoshop "))
        self.assertTrue(_jpeg_like(b"\xff\xd8\xff\xdb\x00\x43\x00\x08\x06"))

    def test_strict_mode_keeps_known_signatures_and_rejects_broad_headers(self):
        self.assertTrue(_jpeg_like(
            b"\xff\xd8\xff\xe1\x11\xf8Exif\x00\x00MM\x00*", strict=True))
        self.assertTrue(_jpeg_like(
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01", strict=True))
        self.assertFalse(_jpeg_like(
            b"\xff\xd8\xff\xe5\x00\x1cAPP5META\x00\x00", strict=True))

    def test_standalone_markers_and_garbage_are_rejected(self):
        self.assertFalse(_jpeg_like(b"\xff\xd8\xff\xd9\x00\x02rest"))
        self.assertFalse(_jpeg_like(b"\xff\xd8\xff\xd8\x00\x02rest"))
        self.assertFalse(_jpeg_like(b"\xff\xd8\xff\xff\x00\x02rest"))
        self.assertFalse(_jpeg_like(b"not an image"))

    def test_non_jpeg_signatures_are_unchanged(self):
        self.assertTrue(_jpeg_like(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(_jpeg_like(b"GIF89a"))
        self.assertTrue(_jpeg_like(b"RIFF\x00\x00\x00\x00WEBP"))
        self.assertTrue(_jpeg_like(b"wxgf\x00\x00\x00\x00"))


if __name__ == "__main__":
    unittest.main()
