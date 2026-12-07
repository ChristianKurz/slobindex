#!/usr/bin/env python3
"""Decode the *prefix* of a JPEG XL file with libjxl's streaming API.

`djxl` refuses a truncated codestream unless the build offers `--allow_partial_files` (the
Ubuntu one does not even advertise it). The library API needs no flag: feed N bytes, and once
JxlDecoderProcessInput asks for more input, JxlDecoderFlushImage returns whatever is decodable
so far. Per libjxl's own docs that is "maximum once per frame, when a 8x8th resolution (DC)
image is ready (the image data is still returned at full resolution, giving upscaled DC)";
JxlDecoderSetProgressiveDetail asks for finer steps if the encoder wrote them.

That is the whole question behind "ship a prefix, fetch the rest later": at 8 KB, does a 960 px
progressive file already show a usable picture?

    python tools/jxl_prefix.py photo.jxl --at 4000,8000,16000 --outdir /tmp/prefix
    python tools/jxl_prefix.py photo.jxl --fraction 0.5 --reference ref.png

Works wherever libjxl.so is (Termux: `pkg install libjxl`; Debian: `libjxl0.7`), which is why
this is ctypes and not a dependency.
"""
import argparse
import ctypes
import os
import sys

SUCCESS, ERROR, NEED_MORE_INPUT, NEED_IMAGE_OUT_BUFFER = 0, 1, 2, 5
BASIC_INFO, COLOR_ENCODING, FRAME, FULL_IMAGE, FRAME_PROGRESSION = (
    0x40, 0x100, 0x400, 0x1000, 0x8000)
JXL_TYPE_UINT8, JXL_NATIVE_ENDIAN = 2, 0
# JxlProgressiveDetail: kFrames, kDC, kLastPasses, kPasses, kDCProgressive, kDCGroups, kGroups
DETAIL = {"frames": 0, "dc": 1, "last-passes": 2, "passes": 3,
          "dc-progressive": 4, "dc-groups": 5, "groups": 6}


class PixelFormat(ctypes.Structure):
    """jxl/types.h — uint32, enum, enum, size_t (with the natural padding)."""
    _fields_ = [("num_channels", ctypes.c_uint32),
                ("data_type", ctypes.c_int),
                ("endianness", ctypes.c_int),
                ("align", ctypes.c_size_t)]


def load_library(path=None):
    """Load libjxl by whatever name this distribution gave it.

    Termux ships an unversioned libjxl.so; Debian package the soname (libjxl.so.0.11) and only
    the -dev package adds the symlink the linker uses, which is why a container without it
    reported "libjxl not found" while cjxl worked fine.
    """
    import ctypes.util
    import glob

    candidates = [path, ctypes.util.find_library("jxl"), "libjxl.so"]
    for pattern in ("/usr/lib/*/libjxl.so.*", "/usr/lib/libjxl.so.*", "/usr/local/lib/libjxl.so*"):
        candidates += sorted(glob.glob(pattern))
    for name in candidates:
        if not name:
            continue
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise SystemExit("libjxl not found: pkg install libjxl, or apt install libjxl-dev")


def bind(lib):
    lib.JxlDecoderCreate.restype = ctypes.c_void_p
    lib.JxlDecoderCreate.argtypes = [ctypes.c_void_p]
    lib.JxlDecoderDestroy.argtypes = [ctypes.c_void_p]
    lib.JxlDecoderSubscribeEvents.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.JxlDecoderSetProgressiveDetail.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.JxlDecoderSetInput.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
    lib.JxlDecoderCloseInput.argtypes = [ctypes.c_void_p]
    lib.JxlDecoderProcessInput.argtypes = [ctypes.c_void_p]
    lib.JxlDecoderProcessInput.restype = ctypes.c_int
    lib.JxlDecoderGetBasicInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.JxlDecoderImageOutBufferSize.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(PixelFormat), ctypes.POINTER(ctypes.c_size_t)]
    lib.JxlDecoderSetImageOutBuffer.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(PixelFormat), ctypes.c_void_p, ctypes.c_size_t]
    lib.JxlDecoderFlushImage.argtypes = [ctypes.c_void_p]
    lib.JxlDecoderFlushImage.restype = ctypes.c_int
    # Ask for sRGB output. Without this, libjxl hands back pixels in the file's own colour
    # encoding (some Wikimedia PNGs carry a linear or ICC profile), and treating those bytes
    # as sRGB renders them far too dark — measured at -50% mean brightness on one sample.
    lib.JxlColorEncodingSetToSRGB.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.JxlDecoderSetPreferredColorProfile.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.JxlDecoderSetPreferredColorProfile.restype = ctypes.c_int


def decode_prefix(lib, data, detail="passes"):
    """Return (RGBA bytes, (w, h), note) for as much of `data` as decodes, or (None, .., note)."""
    dec = lib.JxlDecoderCreate(None)
    if not dec:
        raise SystemExit("JxlDecoderCreate failed")
    try:
        # COLOR_ENCODING must be subscribed or the event never arrives, and the sRGB request
        # below is silently never made — which is exactly how a file with an ICC profile
        # (Wikimedia photos often carry one) came out 50% too dark.
        lib.JxlDecoderSubscribeEvents(
            dec, BASIC_INFO | COLOR_ENCODING | FRAME | FULL_IMAGE | FRAME_PROGRESSION)
        srgb = ctypes.create_string_buffer(256)      # opaque JxlColorEncoding
        lib.JxlColorEncodingSetToSRGB(srgb, 0)       # 0 = not grayscale
        lib.JxlDecoderSetProgressiveDetail(dec, DETAIL[detail])
        fmt = PixelFormat(num_channels=4, data_type=JXL_TYPE_UINT8,
                          endianness=JXL_NATIVE_ENDIAN, align=0)
        size = ctypes.c_size_t()
        w = h = 0
        buf = None
        feed, note = data, "nothing decoded"      # keep `feed` alive: libjxl points into it
        snapshot = None                           # last progressive step that did flush
        # JxlBasicInfo is version-dependent, but xsize/ysize sit at fixed offsets 4 and 8:
        # have_container (JXL_BOOL, int32), then xsize, ysize.
        info = ctypes.create_string_buffer(2048)
        flushed_at = 0
        # Do NOT CloseInput: that declares the stream complete, and libjxl then treats the
        # missing rest as a truncated file and errors. Leaving input open makes "out of
        # bytes" a NEED_MORE_INPUT we can flush, which is how djxl's partial mode behaves.
        lib.JxlDecoderSetInput(dec, feed, len(feed))
        while True:
            status = lib.JxlDecoderProcessInput(dec)
            if status == BASIC_INFO:
                if lib.JxlDecoderGetBasicInfo(dec, info) == SUCCESS:
                    w = int.from_bytes(info[4:8], "little")
                    h = int.from_bytes(info[8:12], "little")
                continue
            if status == COLOR_ENCODING:
                # Only legal after this event: ask for sRGB output, because libjxl otherwise
                # returns pixels in the file's own encoding (a linear or ICC profile makes the
                # result look far too dark once its bytes are treated as sRGB).
                lib.JxlDecoderSetPreferredColorProfile(dec, srgb)
                continue
            if status == FRAME:
                continue                        # informational: the frame is starting
            if status == NEED_IMAGE_OUT_BUFFER:
                if lib.JxlDecoderImageOutBufferSize(dec, ctypes.byref(fmt),
                                                    ctypes.byref(size)) != SUCCESS:
                    return None, (w, h), "buffer size failed"
                buf = ctypes.create_string_buffer(size.value)
                if lib.JxlDecoderSetImageOutBuffer(dec, ctypes.byref(fmt), buf,
                                                   size.value) != SUCCESS:
                    return None, (w, h), "set buffer failed"
                continue
            if status in (FRAME_PROGRESSION, FULL_IMAGE):
                # a progression point: keep what flushes now, as a fallback if the stream
                # then ends mid-pass
                if buf is not None and lib.JxlDecoderFlushImage(dec) == SUCCESS:
                    snapshot = bytes(buf.raw)
                    note = ("full image" if status == FULL_IMAGE
                            else "progressive step at %d bytes" % len(data))
                    flushed_at = len(data)
                continue
            if status == NEED_MORE_INPUT:
                # out of bytes: flush what the decoder has
                if buf is None:
                    return None, (w, h), "no output buffer yet at %d bytes" % len(data)
                flushed = lib.JxlDecoderFlushImage(dec)
                if flushed == SUCCESS:
                    return buf.raw, (w, h), "flushed at %d bytes" % len(data)
                if snapshot is not None:
                    return snapshot, (w, h), note + " (no final flush)"
                return None, (w, h), "flush refused (status %d) with %d bytes" % (
                    flushed, len(data))
            if status == SUCCESS:
                if buf is not None:
                    return buf.raw, (w, h), "complete (%d of %d bytes)" % (flushed_at, len(data))
                return None, (w, h), "complete but no buffer"
            if status == ERROR:
                return None, (w, h), "decoder error at %d bytes" % len(data)
            return None, (w, h), "unexpected status %d at %d bytes" % (status, len(data))
    finally:
        lib.JxlDecoderDestroy(dec)


def luma(im):
    """Rec. 601 luma as a float array, in 0..255."""
    import numpy as np
    a = np.asarray(im.convert("RGB"), dtype=np.float32)
    return a @ np.array([0.299, 0.587, 0.114], dtype=np.float32)


def _box(a, k):
    """Separable box blur via cumulative sums (no scipy on Termux)."""
    import numpy as np
    pad = k // 2
    for axis in (0, 1):
        a = np.moveaxis(a, axis, 0)
        n = a.shape[0]
        flat = a.reshape(n, -1)
        c = np.concatenate([np.zeros((1, flat.shape[1]), flat.dtype),
                            np.cumsum(flat, axis=0)])          # (n+1, m) prefix sums
        idx = np.arange(n)
        lo = np.maximum(idx - pad, 0)
        hi = np.minimum(idx + pad + 1, n)
        blurred = (c[hi] - c[lo]) / (hi - lo)[:, None]
        a = np.moveaxis(blurred.reshape(a.shape), 0, axis)
    return a


def ssim_luma(ref, cand, window=8):
    """Mean SSIM on luma with a box window. Not SSIMULACRA2, but it needs nothing but numpy,
    which matters because the phone cannot build scipy — the exact metric runs in CI."""
    import numpy as np
    x, y = luma(ref), luma(cand)
    if x.shape != y.shape:
        from PIL import Image
        y = luma(Image.fromarray(y.astype(np.uint8)).resize((x.shape[1], x.shape[0])))
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    mx, my = _box(x, window), _box(y, window)
    sxx = _box(x * x, window) - mx * mx
    syy = _box(y * y, window) - my * my
    sxy = _box(x * y, window) - mx * my
    num = (2 * mx * my + c1) * (2 * sxy + c2)
    den = (mx * mx + my * my + c1) * (sxx + syy + c2)
    return float(np.mean(num / den))


def psnr(ref, cand):
    import numpy as np
    x, y = luma(ref), luma(cand)
    if x.shape != y.shape:
        from PIL import Image
        y = luma(Image.fromarray(y.astype(np.uint8)).resize((x.shape[1], x.shape[0])))
    mse = float(np.mean((x - y) ** 2))
    return float("inf") if mse == 0 else 10 * np.log10(255.0 ** 2 / mse)


def metric_name():
    """Which metric this environment will use — never silently change units."""
    try:
        import ssimulacra2  # noqa: F401

        return "SSIMULACRA2"
    except Exception:
        return "SSIM"


def score_value(reference_png, candidate_png):
    """Numeric score: SSIMULACRA2 (0-100) if installed, else mean luma SSIM (0-1).

    Two units, so callers that average scores must label them with metric_name() — mixing them
    would look like a quality jump instead of a missing dependency.
    """
    try:
        from ssimulacra2 import compute_ssimulacra2

        return float(compute_ssimulacra2(reference_png, candidate_png))
    except Exception:
        from PIL import Image

        return ssim_luma(Image.open(reference_png), Image.open(candidate_png))


def score_like(reference_png, candidate_png):
    """The same score, as a human-readable string with its unit."""
    from PIL import Image

    if metric_name() == "SSIMULACRA2":
        return "SSIMULACRA2 %.1f" % score_value(reference_png, candidate_png)
    ref, cand = Image.open(reference_png), Image.open(candidate_png)
    return "SSIM %.4f  PSNR %.1fdB" % (ssim_luma(ref, cand), psnr(ref, cand))


def to_png(raw, size, path):
    from PIL import Image
    w, h = size
    if not raw or not w or not h or len(raw) < w * h * 4:
        return None
    im = Image.frombuffer("RGBA", (w, h), raw[: w * h * 4], "raw", "RGBA", 0, 1)
    im.convert("RGB").save(path, "PNG")
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("jxl")
    ap.add_argument("--at", default="", help="comma separated byte budgets (prefixes)")
    ap.add_argument("--fraction", type=float, default=None)
    ap.add_argument("--outdir", default=".")
    ap.add_argument("--detail", default="passes", choices=sorted(DETAIL))
    ap.add_argument("--reference", default=None,
                    help="PNG to score against, at its own size")
    ap.add_argument("--compare-jpeg", type=int, default=None, metavar="Q",
                    help="build a 330px JPEG at quality Q from the reference and score the "
                         "prefix that costs the same number of bytes — the like-for-like test")
    ap.add_argument("--lib", default=None)
    a = ap.parse_args()

    lib = load_library(a.lib)
    bind(lib)
    data = open(a.jxl, "rb").read()
    total = len(data)
    budgets = [int(x) for x in a.at.split(",") if x.strip()]
    if a.fraction is not None:
        budgets.append(int(total * a.fraction))
    if not budgets:
        budgets = [4000, 8000, 16000, 32000, total]
    budgets = sorted({min(b, total) for b in budgets})

    os.makedirs(a.outdir, exist_ok=True)
    print("%s: %d bytes total" % (os.path.basename(a.jxl), total))
    ref = None
    if a.reference:
        from PIL import Image
        ref = Image.open(a.reference).convert("RGB")

    # Like-for-like: what does the *whole* 330px q30 JPEG cost, and how does a prefix of the
    # 960px file of the same size compare? That is the store decision, not the raw curve.
    baseline_bytes = None
    if a.compare_jpeg is not None and ref is not None:
        from PIL import Image
        jpg = os.path.join(a.outdir, "baseline-q%d.jpg" % a.compare_jpeg)
        small = os.path.join(a.outdir, "baseline-q%d-330.png" % a.compare_jpeg)
        ref.resize((330, max(1, round(330 * ref.height / ref.width))), Image.LANCZOS) \
            .save(jpg, "JPEG", quality=a.compare_jpeg, optimize=True, progressive=True)
        Image.open(jpg).convert("RGB").save(small, "PNG")
        baseline_bytes = os.path.getsize(jpg)
        print("  baseline: 330px JPEG q%d = %d bytes   %s"
              % (a.compare_jpeg, baseline_bytes, score_like(a.reference, small)))
        budgets.append(baseline_bytes)

    for budget in budgets:
        raw, size, note = decode_prefix(lib, data[:budget], a.detail)
        name = os.path.join(a.outdir, "%s-%d.png" % (os.path.splitext(os.path.basename(a.jxl))[0],
                                                     budget))
        made = to_png(raw, size, name) if raw else None
        line = "  %6d bytes (%.0f%%)  %-4s  %s" % (
            budget, 100.0 * budget / total, "%dx%d" % size if size[0] else "?", note)
        if made and ref is not None:
            from PIL import Image
            small = os.path.join(a.outdir, "cmp-%d.png" % budget)
            Image.open(made).resize(ref.size).save(small)
            line += "   " + score_like(a.reference, small)
            if baseline_bytes and budget == baseline_bytes:
                line += "   <-- same bytes as the 330px JPEG baseline"
        elif not made:
            line += "   no image"
        print(line)


if __name__ == "__main__":
    sys.exit(main())
