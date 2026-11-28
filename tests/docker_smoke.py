"""Prueba de humo de ffmpeg dentro de la imagen Docker (no la ejecuta pytest).

La imagen lleva un ffmpeg compilado a medida solo con lo que usa la app. Este script
recorre la misma cadena que una descarga real (yt-dlp: extraer audio a MP3 320,
recortar segmentos de SponsorBlock, miniatura webp -> jpg cuadrada, metadatos y
carátula incrustada) y la huella Chromaprint del reconocimiento, sin red.

Uso (CI): docker cp tests/docker_smoke.py api:/tmp/ && docker cp tests/fixtures/thumb.webp api:/tmp/
          docker exec -w /app api python /tmp/docker_smoke.py /tmp/thumb.webp
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from mutagen.id3 import ID3
from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import (
    EmbedThumbnailPP,
    FFmpegExtractAudioPP,
    FFmpegMetadataPP,
    FFmpegThumbnailsConvertorPP,
    ModifyChaptersPP,
)


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def main(webp: str) -> None:
    tmp = Path(tempfile.mkdtemp())
    m4a = tmp / "abcdefghijk.m4a"
    # 12 s de tono en AAC/M4A (lo que suele bajar yt-dlp con bestaudio[ext=m4a])
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-c:a", "aac", "-b:a", "128k", str(m4a))

    ydl = YoutubeDL({
        "quiet": True,
        "postprocessor_args": {"thumbnailsconvertor+ffmpeg_o": ["-vf", r"crop=min(iw\,ih):min(iw\,ih)"]},
    })
    info = {
        "id": "abcdefghijk", "title": "Prueba", "artist": "CI", "album": "Smoke", "duration": 12,
        "filepath": str(m4a), "ext": "m4a", "__files_to_move": {}, "__real_download": True,
        "sponsorblock_chapters": [{
            "start_time": 4.0, "end_time": 6.0, "category": "music_offtopic", "categories": [("music_offtopic", 4.0, 6.0, "")],
            "title": "Non-Music Section", "type": "skip", "_categories": [("music_offtopic", 4.0, 6.0, "Non-Music Section")],
        }],
    }

    # 1. Miniatura webp -> jpg cuadrada (FFmpegThumbnailsConvertor + crop)
    thumb = tmp / "abcdefghijk.webp"
    shutil.copy(webp, thumb)
    jpg = FFmpegThumbnailsConvertorPP(ydl, format="jpg").convert_thumbnail(str(thumb), "jpg")
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                          "-of", "csv=p=0", jpg], capture_output=True, text=True, check=True).stdout.strip()
    w, h = (int(x) for x in out.split(","))
    assert w == h, f"la carátula no es cuadrada: {out}"
    info["thumbnails"] = [{"id": "0", "filepath": jpg}]

    # 2. Extraer audio a MP3 320 (libmp3lame + ffprobe)
    _, info = FFmpegExtractAudioPP(ydl, preferredcodec="mp3", preferredquality="320").run(info)
    mp3 = Path(info["filepath"])
    assert mp3.suffix == ".mp3" and mp3.exists(), info["filepath"]

    # 3. Recortar el segmento de SponsorBlock (concat demuxer, -c copy)
    _, info = ModifyChaptersPP(ydl, remove_sponsor_segments=["music_offtopic"]).run(info)
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(mp3)],
                               capture_output=True, text=True, check=True).stdout)
    assert 9 < dur < 11, f"duración tras recortar: {dur}"

    # 4. Metadatos y carátula incrustada
    FFmpegMetadataPP(ydl, add_metadata=True).run(info)
    EmbedThumbnailPP(ydl, already_have_thumbnail=False).run(info)
    tags = ID3(str(mp3))
    assert tags.getall("APIC"), "no se incrustó la carátula"
    assert str(tags.get("TIT2")) == "Prueba", tags.get("TIT2")

    # 5. Huella Chromaprint como la calcula el reconocimiento
    sys.path.insert(0, os.getcwd())  # se ejecuta con -w /app
    from services import recognize

    assert recognize.chromaprint_available(), "ni fpcalc ni el muxer chromaprint de ffmpeg"
    duration, fp = recognize.fingerprint(mp3.read_bytes(), ".mp3")
    assert duration >= 9 and len(fp) > 20, (duration, fp[:20])

    shutil.rmtree(tmp, ignore_errors=True)
    print("ffmpeg OK: mp3 320, SponsorBlock, carátula cuadrada, metadatos y Chromaprint")


if __name__ == "__main__":
    main(sys.argv[1])
