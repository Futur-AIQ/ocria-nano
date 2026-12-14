"""Processes one document from upload to results."""

import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.core.settings import WorkerSettings
from app.db.models import OutputFormat
from app.ocr.engine import OcrEngine
from app.ocr.mapping import build_outputs
from app.ocr.prepare import prepare
from app.ocr.tables import TABLE_TYPES, build_table_outputs, read_tables
from app.schemas.result import ResultWarning


@dataclass(frozen=True)
class ProcessedDocument:
    page_count: int
    outputs: dict[OutputFormat, bytes]
    warnings: list[ResultWarning]


class DocumentProcessor:
    def __init__(self, settings: WorkerSettings) -> None:
        self._settings = settings
        self._engine = OcrEngine(settings)

    def process(
        self, source: Path, file_type: str, password: str | None = None
    ) -> ProcessedDocument:
        """Raises DocumentError when the document is at fault, and EngineError otherwise."""
        with tempfile.TemporaryDirectory(prefix="ocr-") as work_dir:
            if file_type in TABLE_TYPES:
                tables = read_tables(source, file_type, Path(work_dir), self._settings)
                outputs = build_table_outputs(tables, file_type)
                return ProcessedDocument(len(tables), outputs, warnings=[])
            prepared = prepare(source, file_type, password, Path(work_dir), self._settings)
            parsed = self._engine.parse(prepared.path, prepared.page_count)
        outputs, warnings = build_outputs(parsed, prepared, file_type, self._engine)
        return ProcessedDocument(prepared.page_count, outputs, warnings)

    def close(self) -> None:
        self._engine.close()
