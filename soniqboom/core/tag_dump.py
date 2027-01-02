# SPDX-FileCopyrightText: 2026, 2027 S.F. Cyris
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every tag of an audio file, as the Track Info "Tags" tab lists them.

``read_tags(path)`` opens the file with mutagen and returns each tag in the
file's own order: ``{"key", "name", "value"}`` — ``key`` the tag as stored
(``TIT2``, ``TXXX:REPLAYGAIN_TRACK_GAIN``, ``©nam``, ``ALBUMARTIST``), ``name``
a readable label for the common ones (the key again otherwise), ``value`` text.
Pictures and other binary data are described (kind, type, size), never sent.

Tag systems: ID3v2 (MP3, AIFF, WAV, DSF …) and an ID3v1 tag beside it in an
MP3, Vorbis comments (FLAC, Ogg, Opus, Speex), a FLAC's cue sheet block, MP4
atoms (M4A, ALAC, M4B), APEv2 (Monkey's Audio, WavPack, Musepack, an MP3's),
ASF (WMA), RIFF INFO (WAV) and AIFF text chunks.  A format mutagen doesn't
read tags of (Matroska / WebM, raw AAC, AC-3 …) gets ffprobe's container and
stream tags.  Blocking — run it in a worker thread."""
from __future__ import annotations

import base64
import logging
from pathlib import Path

log = logging.getLogger(__name__)

MAX_VALUE = 20000                     # characters of one value (long lyrics)
MAX_TAGS = 1000                       # tags listed per file

_ID3_NAMES = {
    "TIT1": "Grouping", "TIT2": "Title", "TIT3": "Subtitle", "TPE1": "Artist",
    "TPE2": "Album artist", "TPE3": "Conductor", "TPE4": "Remixer", "TALB": "Album",
    "TRCK": "Track", "TPOS": "Disc", "TDRC": "Recording date", "TYER": "Year",
    "TDAT": "Date", "TDOR": "Original release date", "TORY": "Original year",
    "TDRL": "Release date", "TCON": "Genre", "TCOM": "Composer", "TEXT": "Lyricist",
    "TPUB": "Publisher", "TSRC": "ISRC", "TBPM": "BPM", "TKEY": "Initial key",
    "TLAN": "Language", "TCOP": "Copyright", "TENC": "Encoded by",
    "TSSE": "Encoder settings", "TLEN": "Length (ms)", "TCMP": "Compilation",
    "TSOA": "Album sort", "TSOP": "Artist sort", "TSOT": "Title sort",
    "TSO2": "Album artist sort", "TSOC": "Composer sort", "TMED": "Media",
    "TFLT": "File type", "TOAL": "Original album", "TOPE": "Original artist",
    "TOLY": "Original lyricist", "TOFN": "Original filename", "TMOO": "Mood",
    "TPRO": "Produced notice", "TOWN": "Owner", "TRSN": "Radio station",
    "TRSO": "Radio station owner", "TDEN": "Encoding time", "TDTG": "Tagging time",
    "TIPL": "Involved people", "TMCL": "Musicians", "TSST": "Set subtitle",
    "TCAT": "Podcast category", "TDES": "Podcast description", "TGID": "Podcast ID",
    "TKWD": "Podcast keywords", "WFED": "Podcast feed", "PCST": "Podcast",
    "GRP1": "Grouping", "MVNM": "Movement", "MVIN": "Movement number",
    "COMM": "Comment", "USLT": "Lyrics", "SYLT": "Synced lyrics", "APIC": "Picture",
    "POPM": "Rating", "PCNT": "Play count", "UFID": "Unique file ID",
    "PRIV": "Private data", "GEOB": "Embedded object", "RVA2": "Volume adjustment",
    "MCDI": "CD identifier", "CHAP": "Chapter", "CTOC": "Table of contents",
    "WCOM": "Purchase URL", "WCOP": "Copyright URL", "WOAF": "File URL",
    "WOAR": "Artist URL", "WOAS": "Source URL", "WORS": "Radio station URL",
    "WPAY": "Payment URL", "WPUB": "Publisher URL", "WXXX": "URL", "TXXX": "",
}

_MP4_NAMES = {
    "©nam": "Title", "©ART": "Artist", "aART": "Album artist", "©alb": "Album",
    "©day": "Date", "©gen": "Genre", "gnre": "Genre", "trkn": "Track", "disk": "Disc",
    "©wrt": "Composer", "©cmt": "Comment", "©lyr": "Lyrics", "©too": "Encoder",
    "©enc": "Encoded by", "©grp": "Grouping", "©wrk": "Work", "©mvn": "Movement",
    "©mvi": "Movement number", "©mvc": "Movement count", "cpil": "Compilation",
    "tmpo": "BPM", "covr": "Picture", "desc": "Description", "ldes": "Long description",
    "sonm": "Title sort", "soar": "Artist sort", "soal": "Album sort",
    "soaa": "Album artist sort", "soco": "Composer sort", "sosn": "Show sort",
    "pgap": "Gapless", "rtng": "Content rating", "stik": "Media kind",
    "cprt": "Copyright", "purd": "Purchase date", "tvsh": "TV show",
    "tven": "TV episode ID", "tvsn": "TV season", "tves": "TV episode",
    "tvnn": "TV network", "pcst": "Podcast", "purl": "Podcast URL",
    "catg": "Category", "keyw": "Keywords", "hdvd": "HD video", "shwm": "Show movement",
    "©st3": "Subtitle", "©con": "Conductor", "©dir": "Director", "©pub": "Publisher",
}

_VC_NAMES = {
    "title": "Title", "artist": "Artist", "albumartist": "Album artist",
    "album artist": "Album artist", "album": "Album", "date": "Date", "year": "Year",
    "originaldate": "Original date", "originalyear": "Original year",
    "genre": "Genre", "tracknumber": "Track", "tracktotal": "Tracks",
    "totaltracks": "Tracks", "discnumber": "Disc", "disctotal": "Discs",
    "totaldiscs": "Discs", "composer": "Composer", "performer": "Performer",
    "conductor": "Conductor", "lyricist": "Lyricist", "remixer": "Remixer",
    "comment": "Comment", "description": "Description", "lyrics": "Lyrics",
    "unsyncedlyrics": "Lyrics", "isrc": "ISRC", "label": "Label",
    "organization": "Organization", "publisher": "Publisher", "copyright": "Copyright",
    "license": "License", "encoder": "Encoder", "encodedby": "Encoded by",
    "encoded-by": "Encoded by", "bpm": "BPM", "initialkey": "Initial key",
    "key": "Initial key", "language": "Language", "mood": "Mood", "grouping": "Grouping",
    "compilation": "Compilation", "media": "Media", "catalognumber": "Catalog number",
    "barcode": "Barcode", "upc": "Barcode", "asin": "ASIN", "releasecountry": "Release country",
    "releasestatus": "Release status", "releasetype": "Release type", "script": "Script",
    "albumsort": "Album sort", "artistsort": "Artist sort", "titlesort": "Title sort",
    "albumartistsort": "Album artist sort", "composersort": "Composer sort",
    "replaygain_track_gain": "ReplayGain track gain",
    "replaygain_track_peak": "ReplayGain track peak",
    "replaygain_album_gain": "ReplayGain album gain",
    "replaygain_album_peak": "ReplayGain album peak",
    "r128_track_gain": "R128 track gain", "r128_album_gain": "R128 album gain",
    "musicbrainz_trackid": "MusicBrainz recording ID",
    "musicbrainz_releasetrackid": "MusicBrainz track ID",
    "musicbrainz_albumid": "MusicBrainz release ID",
    "musicbrainz_artistid": "MusicBrainz artist ID",
    "musicbrainz_albumartistid": "MusicBrainz release artist ID",
    "musicbrainz_releasegroupid": "MusicBrainz release group ID",
    "musicbrainz_workid": "MusicBrainz work ID",
    "musicbrainz_albumtype": "MusicBrainz release type",
    "musicbrainz_albumstatus": "MusicBrainz release status",
    "acoustid_id": "AcoustID", "acoustid_fingerprint": "AcoustID fingerprint",
    "metadata_block_picture": "Picture", "coverart": "Picture", "game": "Game",
    "website": "Website", "url": "URL", "source": "Source", "version": "Version",
    "location": "Location", "contact": "Contact", "ensemble": "Ensemble",
    "work": "Work", "movementname": "Movement", "movement": "Movement number",
    "track": "Track", "disc": "Disc",
}

_ASF_NAMES = {
    "Title": "Title", "Author": "Artist", "Description": "Comment", "Copyright": "Copyright",
    "Rating": "Rating", "WM/AlbumTitle": "Album", "WM/AlbumArtist": "Album artist",
    "WM/Year": "Year", "WM/Genre": "Genre", "WM/TrackNumber": "Track",
    "WM/PartOfSet": "Disc", "WM/Composer": "Composer", "WM/Publisher": "Publisher",
    "WM/Lyrics": "Lyrics", "WM/EncodingSettings": "Encoder settings",
    "WM/EncodedBy": "Encoded by", "WM/BeatsPerMinute": "BPM", "WM/ISRC": "ISRC",
    "WM/Conductor": "Conductor", "WM/Writer": "Lyricist", "WM/Mood": "Mood",
    "WM/InitialKey": "Initial key", "WM/Picture": "Picture",
}

# RIFF INFO (WAV) and AIFF text chunks — read by hand: mutagen reads neither.
_RIFF_NAMES = {
    "INAM": "Title", "IART": "Artist", "IPRD": "Album", "ICMT": "Comment",
    "ICRD": "Date", "IGNR": "Genre", "ITRK": "Track", "IPRT": "Track", "ICOP": "Copyright",
    "ISFT": "Software", "IENG": "Engineer", "ITCH": "Technician", "IKEY": "Keywords",
    "ISBJ": "Subject", "ISRC": "Source", "ISRF": "Source form", "IMED": "Medium",
    "ILNG": "Language", "ICMS": "Commissioned", "IARL": "Archival location",
    "IWRI": "Writer", "IMUS": "Composer", "IPRO": "Producer", "ISTR": "Performer",
}
_AIFF_NAMES = {"NAME": "Title", "AUTH": "Artist", "ANNO": "Comment", "(c) ": "Copyright"}

_PICTURE_TYPES = [
    "Other", "File icon", "Other file icon", "Front cover", "Back cover", "Leaflet",
    "Media", "Lead artist", "Artist", "Conductor", "Band", "Composer", "Lyricist",
    "Recording location", "During recording", "During performance", "Video capture",
    "A bright coloured fish", "Illustration", "Band logo", "Publisher logo",
]


def _size(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n >= 1024 else f"{n} bytes"


def _picture(ptype, mime: str, data_len: int, desc: str = "", w: int = 0, h: int = 0) -> str:
    try:
        kind = _PICTURE_TYPES[int(ptype)]
    except (TypeError, ValueError, IndexError):
        kind = "Picture"
    bits = [kind, mime or "image", _size(data_len)]
    if w and h:
        bits.append(f"{w}×{h}")
    if desc:
        bits.append(f"“{desc}”")
    return " · ".join(bits)


def _text(v) -> str:
    if isinstance(v, (bytes, bytearray)):
        try:
            s = bytes(v).decode("utf-8")
        except UnicodeDecodeError:
            return f"binary data, {_size(len(v))}"
        if any(ord(c) < 32 and c not in "\t\r\n" for c in s):
            return f"binary data, {_size(len(v))}"
        return s
    return str(v)


def _clip(s: str) -> str:
    s = s.replace("\x00", " ").strip()
    return s if len(s) <= MAX_VALUE else s[:MAX_VALUE] + " …"


def _hex_words(raw: str) -> "list[int] | None":
    try:
        return [int(w, 16) for w in raw.split()]
    except ValueError:
        return None


def _itunnorm(raw: str) -> str:
    """iTunes Sound Check (``metadata.soundcheck_of``: the gain a player
    applies, and the peak)."""
    from soniqboom.core.metadata import soundcheck_of
    sc = soundcheck_of(raw)
    if sc is None:
        return ""
    return f"Sound Check {sc[0]:+.1f} dB · peak {sc[1] * 100:.0f} %".replace("-", "−")


def _itunsmpb(raw: str) -> str:
    """iTunes gapless info: hex words; 2 the encoder delay, 3 the end padding,
    4 the real length, all in samples."""
    w = _hex_words(raw)
    if not w or len(w) < 4 or not w[3]:
        return ""
    return (f"Gapless: {w[1]:,} samples at the start, {w[2]:,} at the end, "
            f"{w[3]:,} samples long")


_ITUNES = {"itunnorm": ("Sound Check (iTunNORM)", _itunnorm),
           "itunsmpb": ("Gapless info (iTunSMPB)", _itunsmpb)}


def _row(key: str, name: str, value: str) -> dict:
    # iTunes' own playback tags (an ID3 comment, an MP4 freeform atom, a Vorbis
    # / APE item): a readable line above the raw hex.
    for part in key.split(":"):
        known = _ITUNES.get(part.lower())
        if known:
            name = known[0]
            try:
                readable = known[1](value)
            except Exception:             # noqa: BLE001 — the raw value still shows
                readable = ""
            if readable:
                value = f"{readable}\n{value.strip()}"
            break
    return {"key": key, "name": name or key, "value": _clip(value)}


# ── ID3v2 ─────────────────────────────────────────────────────────────────────

def _id3_rows(tags) -> list[dict]:
    rows = []
    for frame in tags.values():
        fid = frame.FrameID
        name = _ID3_NAMES.get(fid, "")
        key = fid
        try:
            if fid == "TXXX":
                key = f"TXXX:{frame.desc}" if frame.desc else "TXXX"
                name = (_VC_NAMES.get(frame.desc.lower(), frame.desc) if frame.desc
                        else "User text")
                value = " / ".join(_text(t) for t in frame.text)
            elif fid in ("COMM", "USLT"):
                lang = getattr(frame, "lang", "") or ""
                if frame.desc:
                    key = f"{fid}:{frame.desc}"
                    name = f"{name} ({frame.desc})"
                if lang.strip("\x00 ") and lang.upper() not in ("XXX", "UND"):
                    key = f"{key}:{lang}"
                value = (" / ".join(_text(t) for t in frame.text) if fid == "COMM"
                         else _text(frame.text))
            elif fid == "APIC":
                value = _picture(frame.type, frame.mime, len(frame.data), frame.desc)
            elif fid == "POPM":
                value = f"{frame.rating} of 255" + (f" · {frame.email}" if frame.email else "") \
                    + (f" · played {frame.count}×" if getattr(frame, "count", None) else "")
            elif fid == "PCNT":
                value = str(frame.count)
            elif fid == "UFID":
                key = f"UFID:{frame.owner}"
                value = f"{frame.owner}: {_text(frame.data)}"
            elif fid == "PRIV":
                key = f"PRIV:{frame.owner}"
                value = f"{frame.owner} · {_size(len(frame.data))}"
            elif fid == "GEOB":
                value = f"{frame.mime or 'data'} · {frame.filename or frame.desc or ''} · {_size(len(frame.data))}"
            elif fid == "WXXX":
                key = f"WXXX:{frame.desc}" if frame.desc else fid
                value = frame.url
            elif fid.startswith("W"):
                value = frame.url
            elif fid == "SYLT":
                unit = {1: " frames", 2: " ms"}.get(getattr(frame, "format", 2), "")
                value = "\n".join(f"[{t}{unit}] {_text(s)}" for s, t in frame.text)
            elif fid == "RVA2":
                key = f"RVA2:{frame.desc}" if frame.desc else fid
                name = f"Volume adjustment ({frame.desc})" if frame.desc else name
                value = f"{frame.gain:+.2f} dB · peak {frame.peak:.4f}"
            elif fid in ("TIPL", "TMCL"):
                value = "; ".join(f"{a}: {b}" for a, b in frame.people)
            elif hasattr(frame, "text"):
                value = " / ".join(_text(t) for t in frame.text)
            else:
                value = frame.pprint()
                if value.startswith(f"{fid}="):
                    value = value[len(fid) + 1:]
        except Exception:                 # noqa: BLE001 — one odd frame never hides the rest
            try:
                value = frame.pprint()
            except Exception:             # noqa: BLE001
                value = "unreadable"
        rows.append(_row(key, name or fid, value))
    return rows


# ── Vorbis comments ───────────────────────────────────────────────────────────

def _vc_rows(tags) -> list[dict]:
    rows = []
    for k, v in list.__iter__(tags):
        lk = k.lower()
        if lk == "metadata_block_picture":
            try:
                from mutagen.flac import Picture
                p = Picture(base64.b64decode(v))
                value = _picture(p.type, p.mime, len(p.data), p.desc, p.width, p.height)
            except Exception:             # noqa: BLE001
                value = f"picture, {_size(len(v) * 3 // 4)}"
        elif lk == "coverart":
            value = f"picture, {_size(len(v) * 3 // 4)}"
        else:
            value = _text(v)
        rows.append(_row(k.upper(), _VC_NAMES.get(lk, k.upper()), value))
    return rows


# ── MP4 atoms ─────────────────────────────────────────────────────────────────

def _mp4_rows(tags) -> list[dict]:
    rows = []
    for k, vals in tags.items():
        name = _MP4_NAMES.get(k, "")
        key = k
        if k.startswith("----:"):
            # freeform: ----:com.apple.iTunes:NAME
            label = k.split(":", 2)[-1]
            name = _VC_NAMES.get(label.lower(), label)
        vals = vals if isinstance(vals, list) else [vals]
        if k == "covr":
            for c in vals:
                fmt = getattr(c, "imageformat", None)
                mime = {13: "image/jpeg", 14: "image/png"}.get(fmt, "image")
                rows.append(_row(key, "Picture", _picture(3, mime, len(c))))
            continue
        if k in ("trkn", "disk"):
            value = ", ".join(f"{a} of {b}" if b else str(a) for a, b in vals)
        else:
            value = " / ".join(_text(bytes(x) if hasattr(x, "dataformat") else x)
                               for x in vals)
        rows.append(_row(key, name or k, value))
    return rows


# ── APEv2 / ASF / anything else mutagen reads ─────────────────────────────────

def _ape_rows(tags) -> list[dict]:
    rows = []
    for k, v in tags.items():
        kind = getattr(v, "kind", 0)
        if kind == 1:                     # binary (a cover art item)
            value = f"binary data, {_size(len(v.value))}"
            if k.lower().startswith("cover art"):
                value = f"picture, {_size(len(v.value))}"
        elif kind == 2:                   # external link
            value = str(v)
        else:
            value = " / ".join(str(x) for x in v) if hasattr(v, "__iter__") else str(v)
        rows.append(_row(k, _VC_NAMES.get(k.lower(), k), value))
    return rows


def _asf_rows(tags) -> list[dict]:
    rows = []
    for k, vals in tags.items():
        vals = vals if isinstance(vals, list) else [vals]
        out = []
        for a in vals:
            v = getattr(a, "value", a)
            if k == "WM/Picture" or isinstance(v, (bytes, bytearray)):
                out.append(f"binary data, {_size(len(v))}" if k != "WM/Picture"
                           else f"picture, {_size(len(v))}")
            else:
                out.append(str(v))
        label = k[3:] if k.startswith("WM/") else k
        name = _ASF_NAMES.get(k) or _VC_NAMES.get(label.lower(), label)
        rows.append(_row(k, name, " / ".join(out)))
    return rows


def _generic_rows(tags) -> list[dict]:
    rows = []
    try:
        items = list(tags.items())
    except Exception:                     # noqa: BLE001
        return rows
    for k, v in items:
        vals = v if isinstance(v, list) else [v]
        rows.append(_row(str(k), str(k), " / ".join(_text(x) for x in vals)))
    return rows


def _riff_info_rows(path: "str | Path") -> list[dict]:
    """Every ``LIST``/``INFO`` entry of a RIFF WAVE file (the audio skipped)."""
    import struct
    from soniqboom.core.metadata import _riff_text
    rows: list[dict] = []
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            if head[:4] not in (b"RIFF", b"RF64", b"BW64") or head[8:12] != b"WAVE":
                return rows
            for _ in range(512):
                h = fh.read(8)
                if len(h) < 8:
                    break
                cid, size = h[:4], struct.unpack("<I", h[4:8])[0]
                at = fh.tell()
                if cid == b"LIST" and 4 <= size <= 1 << 20:
                    raw = fh.read(size)
                    if raw[:4] == b"INFO":
                        pos = 4
                        while pos + 8 <= len(raw):
                            sid = raw[pos:pos + 4]
                            ssz = struct.unpack("<I", raw[pos + 4:pos + 8])[0]
                            text = _riff_text(raw[pos + 8:pos + 8 + ssz])
                            key = sid.decode("latin-1")
                            if text:
                                rows.append(_row(key, _RIFF_NAMES.get(key, key), text))
                            pos += 8 + ssz + (ssz & 1)
                if size == 0xFFFFFFFF:
                    break                 # (an RF64 data chunk: its size is elsewhere)
                fh.seek(at + size + (size & 1))
    except OSError:
        pass
    return rows


def _aiff_text_rows(path: "str | Path") -> list[dict]:
    from soniqboom.core.metadata import _iff_texts
    return [_row(k, _AIFF_NAMES.get(k, k), v)
            for k, v in _iff_texts(Path(path), (b"AIFF", b"AIFC")).items()]


# ── ID3v1 (beside an ID3v2 tag: mutagen then reads only the ID3v2) ───────────

_MP3_EXTS = frozenset({".mp3", ".mp2", ".mpga"})


def _id3v1_rows(path: "str | Path") -> list[dict]:
    """The ID3v1 / v1.1 tag in the last 128 bytes of ``path`` (none: [])."""
    import os
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size < 128:
                return []
            fh.seek(-min(size, 133), os.SEEK_END)
            raw = fh.read(133)
    except OSError:
        return []
    b = raw[-128:]
    # ("TAG" that is the end of an APEv2 footer's "APETAGEX" is no ID3v1)
    if b[:3] != b"TAG" or (len(raw) >= 131 and raw[-131:-128] == b"APE"):
        return []

    def txt(raw: bytes) -> str:
        return raw.split(b"\0", 1)[0].decode("latin-1").strip()

    rows = []
    for key, name, raw in (("title", "Title", b[3:33]), ("artist", "Artist", b[33:63]),
                           ("album", "Album", b[63:93]), ("year", "Year", b[93:97])):
        if txt(raw):
            rows.append(_row(f"ID3v1:{key}", name, txt(raw)))
    comment = b[97:127]
    if comment[28] == 0 and comment[29]:             # ID3v1.1: a track number
        if txt(comment[:28]):
            rows.append(_row("ID3v1:comment", "Comment", txt(comment[:28])))
        rows.append(_row("ID3v1:track", "Track", str(comment[29])))
    elif txt(comment):
        rows.append(_row("ID3v1:comment", "Comment", txt(comment)))
    if b[127] != 255:
        try:
            from mutagen.id3 import TCON
            genre = TCON.GENRES[b[127]]
        except (ImportError, IndexError):
            genre = f"genre {b[127]}"
        rows.append(_row("ID3v1:genre", "Genre", genre))
    return rows


# ── FLAC cue sheet block ──────────────────────────────────────────────────────

def _cuesheet_rows(audio) -> list[dict]:
    """A FLAC CUESHEET metadata block: catalog number, and each track's start
    (from its sample offset) with its ISRC."""
    cs = getattr(audio, "cuesheet", None)
    if cs is None:
        return []
    rate = getattr(getattr(audio, "info", None), "sample_rate", 0) or 44100
    rows = []
    cat = _text(cs.media_catalog_number).strip("\x00 ")
    if cat:
        rows.append(_row("CUESHEET:catalog", "Catalog number", cat))
    lines = []
    for t in cs.tracks[:-1]:                     # (the last one is the lead-out)
        # A track starts at its INDEX 01 (an INDEX 00 before it is the pregap);
        # index offsets count from the track's own offset.
        i01 = next((i.index_offset for i in t.indexes if i.index_number == 1), 0)
        sec = (t.start_offset + i01) / rate
        start = f"{int(sec // 60)}:{sec % 60:06.3f}"
        isrc = _text(t.isrc).strip("\x00 ")
        lines.append(f"Track {t.track_number:02d} at {start}" + (f" · ISRC {isrc}" if isrc else "")
                     + ("" if t.type == 0 else " · data"))
    if lines:
        rows.append(_row("CUESHEET", "Cue sheet", "\n".join(lines)))
    if rows:
        rows.append(_row("CUESHEET:cd", "Compact disc", "yes" if cs.compact_disc else "no"))
    return rows


# ── Formats mutagen doesn't tag-read: ffprobe ─────────────────────────────────

# Formats whose tags ffprobe reads and mutagen doesn't (ffprobe is asked only
# for these: a chip tune or tracker module is never probed for tags).
_FFPROBE_EXTS = frozenset({
    ".aac", ".adts", ".ac3", ".eac3", ".dts", ".mlp", ".thd", ".mp1", ".mka", ".mkv",
    ".webm", ".caf", ".au", ".snd", ".amr", ".3gp", ".mov", ".w64",
})
_FFPROBE_TIMEOUT_S = 15
# Container statistics (mkvmerge / ffmpeg), not tags.
_STREAM_STATS = ("_STATISTICS_", "DURATION", "BPS", "NUMBER_OF_FRAMES", "NUMBER_OF_BYTES")


def _ffprobe_bin() -> str:
    """ffprobe: the configured one, else the one beside the configured ffmpeg,
    else the one on PATH."""
    from soniqboom.config import settings
    probe = getattr(settings, "ffprobe_path", "") or "ffprobe"
    if probe != "ffprobe":
        return probe
    ff = getattr(settings, "ffmpeg_path", "") or ""
    if ff and Path(ff).parent.joinpath("ffprobe").exists():
        return str(Path(ff).parent / "ffprobe")
    return "ffprobe"


def _ffprobe_rows(path: "str | Path") -> "tuple[str, list[dict]]":
    """The tags ffprobe reads from the container and its streams (Matroska /
    WebM, raw AAC with an ID3 front tag, AC-3, CAF …): ``(label, rows)``."""
    import json
    from soniqboom.core import forksafe
    r = forksafe.run([_ffprobe_bin(), "-v", "quiet", "-print_format", "json",
                      "-show_format", "-show_streams", str(path)],
                     capture_output=True, timeout=_FFPROBE_TIMEOUT_S)
    out = (r.stdout or b"").decode("utf-8", "replace")
    info = json.loads(out or "{}") if r.returncode == 0 else {}
    fmt = info.get("format") or {}
    rows = [_row(k, _VC_NAMES.get(k.lower(), k), _text(v))
            for k, v in (fmt.get("tags") or {}).items()]
    for st in info.get("streams") or []:
        for k, v in (st.get("tags") or {}).items():
            if k.upper().startswith(_STREAM_STATS):
                continue
            rows.append(_row(f"stream {st.get('index', 0)}:{k}",
                             _VC_NAMES.get(k.lower(), k), _text(v)))
    name = (fmt.get("format_name") or "container").split(",")[0]
    return name.upper(), rows


def read_tags(path: "str | Path") -> dict:
    """``{"formats": [tag system names], "tags": [{"key", "name", "value"}]}``
    of the file at ``path``, one tag system after another (the module
    docstring); empty lists: no tags, or a file neither mutagen nor (for
    ``_FFPROBE_EXTS``) ffprobe reads tags of."""
    import mutagen
    from mutagen.id3 import ID3
    from mutagen.mp4 import MP4Tags
    from mutagen.apev2 import APEv2
    from mutagen._vorbis import VComment
    try:
        audio = mutagen.File(str(path))
    except Exception as exc:              # noqa: BLE001 — a damaged / odd file: no tags
        log.debug("Tags of %s: mutagen could not read it (%s)", path, exc)
        audio = None
    formats: list[str] = []
    rows: list[dict] = []
    tags = getattr(audio, "tags", None) if audio is not None else None

    def _add(label: str, make) -> None:
        # One tag system that can't be listed never hides the others.
        try:
            got = make()
        except Exception as exc:          # noqa: BLE001
            log.debug("Tags of %s: the %s tag could not be listed (%s)", path, label, exc)
            return
        if got:
            if label not in formats and label != "picture":
                formats.append(label)
            rows.extend(got)

    if tags is not None:
        if isinstance(tags, ID3):
            v = getattr(tags, "version", (2, 4, 0))
            v2 = tags
            if v[0] == 2 and Path(path).suffix.lower() in _MP3_EXTS:
                # mutagen copies the fields an ID3v1 at the end has and the
                # ID3v2 lacks into the ID3v2 — read the ID3v2 as it is (the
                # ID3v1 is listed on its own below).
                try:
                    v2 = ID3(str(path), load_v1=False)
                except Exception:         # noqa: BLE001 — keep mutagen's view
                    v2 = tags
            _add(f"ID3v{v[0]}.{v[1]}" if v[0] == 2 else "ID3v1", lambda: _id3_rows(v2))
        elif isinstance(tags, VComment):
            def _vc():
                out = _vc_rows(tags)
                vendor = getattr(tags, "vendor", "")
                # (the encoder's vendor string alone — every Ogg / FLAC has
                # one — is not "tags")
                if out and vendor:
                    out.append(_row("vendor", "Encoder (vendor string)", vendor))
                return out
            _add("Vorbis comment", _vc)
        elif isinstance(tags, MP4Tags):
            _add("MP4", lambda: _mp4_rows(tags))
        elif isinstance(tags, APEv2):
            _add("APEv2", lambda: _ape_rows(tags))
        elif type(tags).__name__ == "ASFTags":
            _add("ASF", lambda: _asf_rows(tags))
        else:
            _add(type(tags).__name__, lambda: _generic_rows(tags))
    # FLAC keeps its pictures in their own blocks, not in the comments.
    pics = getattr(audio, "pictures", None) or []
    if pics:
        def _pics():
            return [_row("PICTURE", "Picture",
                         _picture(p.type, p.mime, len(p.data), p.desc, p.width, p.height))
                    for p in pics]
        _add("picture", _pics)
    # A FLAC's cue sheet block.
    if getattr(audio, "cuesheet", None) is not None:
        _add("FLAC cue sheet", lambda: _cuesheet_rows(audio))
    # An MP3 with ID3v2 may also carry an ID3v1 tag at its end: listed on its
    # own (mutagen lists one only when there is no ID3v2).
    if (isinstance(tags, ID3) and getattr(tags, "version", (2,))[0] == 2
            and Path(path).suffix.lower() in _MP3_EXTS):
        _add("ID3v1", lambda: _id3v1_rows(path))
    # An MP3 / WAV / AIFF may carry an APEv2 tag beside its ID3 (mutagen
    # reads only one of them as ``.tags``).
    if isinstance(tags, ID3) or tags is None:
        try:
            ape = APEv2(str(path))
        except Exception:                 # noqa: BLE001 — none there
            ape = None
        if ape:
            _add("APEv2", lambda: _ape_rows(ape))
    ext = Path(path).suffix.lower()
    if ext in (".wav", ".wave", ".bwf"):
        _add("RIFF INFO", lambda: _riff_info_rows(path))
    elif ext in (".aif", ".aiff", ".aifc"):
        _add("AIFF text", lambda: _aiff_text_rows(path))
    # A format mutagen doesn't read tags of: ffprobe's view.
    if not rows and ext in _FFPROBE_EXTS:
        try:
            label, got = _ffprobe_rows(path)
        except Exception as exc:          # noqa: BLE001 — no ffprobe / it failed
            log.debug("Tags of %s: ffprobe could not read it (%s)", path, exc)
        else:
            _add(label, lambda: got)
    return {"formats": formats, "tags": rows[:MAX_TAGS]}
