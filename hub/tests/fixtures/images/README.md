# Image fixtures

Made with ffmpeg 6.1.1 (Ubuntu 24.04) from its built-in `testsrc` test pattern, so
none of them was produced by Pillow, the library under test, and none holds personal data.
`Q="-hide_banner -loglevel error -y -f lavfi"`:

| File | Bytes | How it was made |
|------|-------|-----------------|
| `testcard.png` | 2,687 | `ffmpeg $Q -i testsrc=size=320x240:rate=1 -frames:v 1 -pix_fmt rgb24 testcard.png` (RGB, 320x240) |
| `testcard.jpg` | 9,685 | `ffmpeg $Q -i testsrc=size=320x240:rate=1 -frames:v 1 -q:v 4 testcard.jpg` (baseline JPEG, 320x240) |
| `testcard.webp` | 3,388 | `ffmpeg $Q -i testsrc=size=320x240:rate=1 -frames:v 1 -c:v libwebp -quality 80 testcard.webp` (lossy VP8, 320x240) |
| `alpha.png` | 1,277 | `ffmpeg $Q -i "testsrc=size=160x120:rate=1,format=rgba,colorchannelmixer=aa=0.5" -frames:v 1 alpha.png` (RGBA, half transparent, 160x120) |
| `animated.gif` | 5,635 | `ffmpeg $Q -i testsrc=size=96x72:rate=5 -frames:v 5 animated.gif` (5 frames, 96x72) |

Larger, noisy, transparent and damaged images are written at test time instead (`png_bytes` in
`tests/conftest.py`, which writes PNGs with zlib only, and a few made with Pillow in the tests).
