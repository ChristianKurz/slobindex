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
    for name in (path, "libjxl.so", "libjxl.so.0.13", "libjxl.so.0"):
        if name is None:
            continue
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    raise SystemExit("libjxl not found: pkg install libjxl, or apt install libjxl0.7")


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


def decode_prefix(lib, data, detail="passes"):
    """Return (RGBA bytes, (w, h), note) for as much of `data` as decodes, or (None, .., note)."""
    dec = lib.JxlDecoderCreate(None)
    if not dec:
        raise SystemExit("JxlDecoderCreate failed")
    try:
        lib.JxlDecoderSubscribeEvents(dec, BASIC_INFO | FRAME | FULL_IMAGE | FRAME_PROGRESSION)
        lib.JxlDecoderSetProgressiveDetail(dec, DETAIL[detail])
        fmt = PixelFormat(num_channels=4, data_type=JXL_TYPE_UINT8,
                          endianness=JXL_NATIVE_ENDIAN, align=0)
        size = ctypes.c_size_t()
        w = h = 0
        buf = None
        pending, note = data, "nothing decoded"
        # JxlBasicInfo is version-dependent, but xsize/ysize sit at fixed offsets 4 and 8:
        # have_container (JXL_BOOL, int32), then xsize, ysize.
        info = ctypes.create_string_buffer(2048)
        flushed_at = 0
        while True:
            if pending:
                lib.JxlDecoderSetInput(dec, pending, len(pending))
                lib.JxlDecoderCloseInput(dec)   # this is all the bytes we will ever give it
                pending = b""
            status = lib.JxlDecoderProcessInput(dec)
            if status == BASIC_INFO:
                if lib.JxlDecoderGetBasicInfo(dec, info) == SUCCESS:
                    w = int.from_bytes(info[4:8], "little")
                    h = int.from_bytes(info[8:12], "little")
                continue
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
                if buf is not None and lib.JxlDecoderFlushImage(dec) == SUCCESS:
                    note = ("full image" if status == FULL_IMAGE
                            else "progressive step at %d bytes" % len(data))
                    flushed_at = len(data)
                continue
            if status == NEED_MORE_INPUT:
                # out of bytes: flush what the decoder has
                if buf is not None and lib.JxlDecoderFlushImage(dec) == SUCCESS:
                    note = "flushed at %d bytes (input exhausted)" % len(data)
                    flushed_at = len(data)
                    return buf.raw, (w, h), note
                return None, (w, h), "no image yet at %d bytes" % len(data)
            if status == SUCCESS:
                if buf is not None:
                    return buf.raw, (w, h), "complete (%d of %d bytes)" % (flushed_at, len(data))
                return None, (w, h), "complete but no buffer"
            if status == ERROR:
                return None, (w, h), "decoder error at %d bytes" % len(data)
            return None, (w, h), "unexpected status %d at %d bytes" % (status, len(data))
    finally:
        lib.JxlDecoderDestroy(dec)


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
                    help="PNG to score against with ssimulacra2, if installed")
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

    for budget in budgets:
        raw, size, note = decode_prefix(lib, data[:budget], a.detail)
        name = os.path.join(a.outdir, "%s-%d.png" % (os.path.splitext(os.path.basename(a.jxl))[0],
                                                     budget))
        made = to_png(raw, size, name) if raw else None
        line = "  %6d bytes (%.0f%%)  %-4s  %s" % (
            budget, 100.0 * budget / total, "%dx%d" % size if size[0] else "?", note)
        if made and ref is not None:
            try:
                from PIL import Image
                from ssimulacra2 import compute_ssimulacra2
                small = os.path.join(a.outdir, "cmp-%d.png" % budget)
                Image.open(made).resize(ref.size).save(small)
                line += "   SSIMULACRA2 %.1f" % compute_ssimulacra2(a.reference, small)
            except ImportError:
                line += "   (pip install ssimulacra2 for scores)"
        elif not made:
            line += "   no image"
        print(line)


if __name__ == "__main__":
    sys.exit(main())
