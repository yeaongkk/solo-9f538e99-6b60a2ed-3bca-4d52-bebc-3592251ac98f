#!/usr/bin/env python3
"""Generate deterministic, program-time-aligned MPEG-TS samples for the drill.

Both renditions get SEGMENT_COUNT segments on the SAME time grid
(segment i -> [i*D, (i+1)*D)); the TS packets carry identical PTS/PCR for the
same index in low and high, so the two tiers are aligned by program time.

The files are structurally MPEG-TS (188-byte packets, PAT/PMT with MPEG CRC,
PCR adaptation fields, PES headers with PTS and a deterministic payload
record). They are distribution-drill samples, not encoded AV streams: a real
playback test would replace the payload with ffmpeg-generated H.264/AAC TS.

Usage:
    python3 tools/generate_media.py [--out media]
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.media import (  # noqa: E402
    PID_MEDIA,
    PID_PAT,
    PID_PMT,
    RENDITIONS,
    SEGMENT_COUNT,
    SEGMENT_DURATION,
    TS_PACKET_SIZE,
    TS_SYNC,
    seg_name,
)

# ---------------------------------------------------------------------------
# MPEG-2 CRC-32 (polynomial 0x04C11DB7, init 0xFFFFFFFF, no reflection/xor)
# ---------------------------------------------------------------------------

_CRC_TABLE = []
for _n in range(256):
    _crc = _n << 24
    for _ in range(8):
        _crc = ((_crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if _crc & 0x80000000 else (_crc << 1) & 0xFFFFFFFF
    _CRC_TABLE.append(_crc)


def crc32_mpeg(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) ^ b) & 0xFF]
    return crc


def encode_pts(pts: int) -> bytes:
    """Encode a 90 kHz PTS value into the 5-byte PTS field."""
    return bytes(
        [
            0x21 | (((pts >> 30) & 0x07) << 1),
            (pts >> 22) & 0xFF,
            ((pts >> 14) & 0xFE) | 0x01,
            (pts >> 7) & 0xFF,
            ((pts << 1) & 0xFE) | 0x01,
        ]
    )


def encode_pcr(pcr_base: int) -> bytes:
    """Encode a 90 kHz PCR base plus 0 extension into 6 bytes."""
    value = ((pcr_base & 0x3FFFFFFFF) << 15) | (0x3F << 9)  # reserved 6 bits
    return value.to_bytes(6, "big")


def ts_packet(pid: int, cc: int, payload: bytes = b"", pusi: bool = False,
              af_body: bytes | None = None) -> bytes:
    """Build one 188-byte MPEG-TS packet."""
    pkt = bytearray(TS_PACKET_SIZE)
    pkt[0] = TS_SYNC
    pkt[1] = (0x40 if pusi else 0x00) | ((pid >> 8) & 0x1F)
    pkt[2] = pid & 0xFF

    if af_body is not None:
        af_block = bytes([len(af_body)]) + af_body
        if payload:
            pkt[3] = 0x30 | (cc & 0x0F)  # adaptation field + payload
            off = 4 + len(af_block)
            pkt[4:off] = af_block
            pkt[off:off + len(payload)] = payload
            assert off + len(payload) == TS_PACKET_SIZE, (off, len(payload))
        else:
            pkt[3] = 0x20 | (cc & 0x0F)  # adaptation field only
            pkt[4:4 + len(af_block)] = af_block
            # Adaptation-only packets must fill the whole packet.
            if len(af_block) < TS_PACKET_SIZE - 4:
                pkt[4 + len(af_block):] = b"\xFF" * (TS_PACKET_SIZE - 4 - len(af_block))
    else:
        pkt[3] = 0x10 | (cc & 0x0F)  # payload only
        pkt[4:4 + len(payload)] = payload
        assert 4 + len(payload) == TS_PACKET_SIZE, len(payload)
    return bytes(pkt)


def _section_packet(pid: int, section: bytes, cc: int = 0) -> bytes:
    """Wrap a PSI section (with CRC) in a PUSI TS packet with 0xFF stuffing."""
    body = bytes([0x00]) + section  # pointer_field = 0
    assert len(body) <= 184
    body += b"\xFF" * (184 - len(body))
    return ts_packet(pid, cc, payload=body, pusi=True)


def pat_packet() -> bytes:
    program_entry = struct.pack(">H", 1) + bytes([0xE0 | ((PID_PMT >> 8) & 0x1F), PID_PMT & 0xFF])
    head = bytes([0x00, 0xB0 | 0x00, 0x0D]) + struct.pack(">H", 1) + bytes([0xC1, 0x00, 0x00])
    section_no_crc = head + program_entry
    crc = crc32_mpeg(section_no_crc)
    section = section_no_crc + struct.pack(">I", crc)
    assert len(section) == 16
    return _section_packet(PID_PAT, section)


def pmt_packet() -> bytes:
    # program_number=1, version 0, CNI=1
    head = struct.pack(">H", 1) + bytes([0xC1, 0x00, 0x00])
    # PCR_PID = PID_MEDIA, program_info_length = 0
    pcr_field = bytes([0xE0 | ((PID_MEDIA >> 8) & 0x1F), PID_MEDIA & 0xFF]) + bytes([0xF0, 0x00])
    # one elementary stream: H.264 (0x1B) on PID_MEDIA, no descriptors
    es_entry = bytes([0x1B, 0xE0 | ((PID_MEDIA >> 8) & 0x1F), PID_MEDIA & 0xFF, 0xF0, 0x00])
    body_no_crc = head + pcr_field + es_entry
    section_length = len(body_no_crc) + 4  # + CRC
    section = bytes([0x02, 0xB0 | ((section_length >> 8) & 0x0F), section_length & 0xFF]) + body_no_crc
    section += struct.pack(">I", crc32_mpeg(section))
    return _section_packet(PID_PMT, section)


def build_pes_header(pts: int) -> bytes:
    return (
        b"\x00\x00\x01\xE0"          # packet start code + video stream id
        + b"\x00\x00"                # PES_packet_length = 0 (unspecified video PES)
        + bytes([0x80, 0x80, 0x05])  # no scrambling/priority; PTS only; header len 5
        + encode_pts(pts)
    )


def build_payload_record(rendition_key: str, index: int, total: int, pts: int) -> bytes:
    rec = (
        b"HLSDRILL/1"
        + rendition_key.encode("ascii").ljust(8, b"\x00")
        + struct.pack("<HH", index, SEGMENT_COUNT)
        + struct.pack("<I", total)
        + struct.pack("<Q", pts)
    )
    return rec.ljust(64, b"\x00")


def build_segment(rendition_key: str, target_bytes: int, index: int) -> bytes:
    rend = RENDITIONS[rendition_key]
    total_packets = target_bytes // TS_PACKET_SIZE
    media_packets = total_packets - 2  # PAT + PMT
    assert media_packets >= 4

    pts = int(index * SEGMENT_DURATION * 90_000)

    packets = [pat_packet(), pmt_packet()]

    # First media packet carries a PCR adaptation field and the PES header.
    pcr_af_body = bytes([0x10]) + encode_pcr(pts)  # PCR flag + 6 PCR bytes
    af_block_len = 1 + len(pcr_af_body)
    first_cap = TS_PACKET_SIZE - 4 - af_block_len  # 176
    pes_header = build_pes_header(pts)
    first_data_len = first_cap - len(pes_header)

    data_len = first_data_len + (media_packets - 1) * 184
    seed = (index * 2654435761 + (11 if rendition_key == "low" else 29)) & 0xFFFFFFFF
    tile = bytes((k * 37 + seed + (k >> 3) * 13) & 0xFF for k in range(256))
    payload = bytearray((tile * ((data_len // 256) + 1))[:data_len])
    record = build_payload_record(rendition_key, index, data_len, pts)
    payload[: len(record)] = record

    first_ts_payload = pes_header + bytes(payload[:first_data_len])
    assert len(first_ts_payload) == first_cap
    packets.append(ts_packet(PID_MEDIA, cc=0, payload=first_ts_payload, pusi=True,
                             af_body=pcr_af_body))

    off = first_data_len
    for cc in range(1, media_packets):
        chunk = bytes(payload[off:off + 184])
        assert len(chunk) == 184
        packets.append(ts_packet(PID_MEDIA, cc=cc & 0x0F, payload=chunk))
        off += 184
    assert off == data_len

    blob = b"".join(packets)
    assert len(blob) == total_packets * TS_PACKET_SIZE
    assert all(blob[k] == TS_SYNC for k in range(0, len(blob), TS_PACKET_SIZE))
    return blob


def generate(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    segments = []
    for i in range(SEGMENT_COUNT):
        files: dict[str, str] = {}
        sizes: dict[str, int] = {}
        for rkey, rend in RENDITIONS.items():
            rdir = out_dir / rkey
            rdir.mkdir(parents=True, exist_ok=True)
            blob = build_segment(rkey, rend.target_bytes, i)
            rel = f"{rkey}/{seg_name(rkey, i)}"
            (out_dir / rel).write_bytes(blob)
            files[rkey] = rel
            sizes[rkey] = len(blob)
        segments.append(
            {
                "index": i,
                "start": round(i * SEGMENT_DURATION, 3),
                "end": round((i + 1) * SEGMENT_DURATION, 3),
                "files": files,
                "sizes": sizes,
                "pts": int(i * SEGMENT_DURATION * 90_000),
            }
        )
    manifest = {
        "format": "hls-drill-ts-samples/1",
        "segment_count": SEGMENT_COUNT,
        "segment_duration": SEGMENT_DURATION,
        "window_size": 3,
        "program_epoch": "2026-12-07T00:00:00+00:00",
        "renditions": {
            key: {
                "label": r.label,
                "bandwidth": r.bandwidth,
                "width": r.width,
                "height": r.height,
                "target_bytes": r.target_bytes,
            }
            for key, r in RENDITIONS.items()
        },
        "segments": segments,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(REPO_ROOT / "media"), help="media output directory")
    args = ap.parse_args()
    manifest = generate(Path(args.out))
    total = 0
    for seg in manifest["segments"]:
        total += sum(seg["sizes"].values())
    print(f"generated {manifest['segment_count']} aligned segment pairs in {args.out}")
    print(f"total bytes: {total} ({total/1024/1024:.2f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
