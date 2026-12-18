"""Índice de la biblioteca local (PLAN_DE_PRUEBAS.md TC-ORC-013).

Reutiliza el selector tratando la biblioteca como si fuera un peer de Soulseek: así la misma
lógica que decide "este archivo es esta canción" decide "esta canción ya la tienes".
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from src.models import PeerResponse, RemoteFile
from src.parser import Track
from src.query_builder import SearchPlan
from src.selector import Candidate, SelectorConfig, select_candidates, select_lossy

AUDIO_EXTENSIONS = (".flac",)
LOSSY_EXTENSIONS = (".mp3",)
# Un MP3 de la biblioteca solo sirve para no bajar otro MP3: cualquier tamaño razonable y bitrate.
_LOSSY_CONFIG = SelectorConfig(fallback_min_bitrate=0, mp3_min_bytes=1_000_000)


@dataclass(frozen=True)
class LibraryIndex:
    root: Path
    peer: PeerResponse

    @classmethod
    def build(cls, root: Path, extensions: tuple[str, ...] = AUDIO_EXTENSIONS) -> LibraryIndex:
        files: list[RemoteFile] = []
        for dirpath, _, names in os.walk(root):
            for name in names:
                if not name.lower().endswith(extensions):
                    continue
                path = Path(dirpath) / name
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                rel = path.relative_to(root)
                files.append(RemoteFile(filename=root.name + "\\" + "\\".join(rel.parts), size=size))
        return cls(root=root, peer=PeerResponse("biblioteca", True, 0, 0, tuple(files)))

    def __len__(self) -> int:
        return len(self.peer.files)

    def find(self, track: Track, plan: SearchPlan) -> Path | None:
        return self._path(select_candidates([self.peer], track, plan, SelectorConfig()))

    def find_lossy(self, track: Track, plan: SearchPlan) -> Path | None:
        """Copia en MP3 de la canción (para no bajar otro MP3 si no aparece el FLAC real)."""
        return self._path(select_lossy([self.peer], track, plan, _LOSSY_CONFIG))

    def _path(self, cands: tuple[Candidate, ...]) -> Path | None:
        if not cands:
            return None
        parts = cands[0].file.filename.split("\\")[1:]
        return self.root.joinpath(*parts)
