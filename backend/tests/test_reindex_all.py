import importlib.util
import uuid
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reindex_all.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("reindex_all", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reindex_all_forces_ready_documents(monkeypatch) -> None:
    module = _load_script()
    ids = [uuid.uuid4(), uuid.uuid4()]

    async def fake_document_ids():
        return [str(document_id) for document_id in ids]

    scheduled: list[list[str]] = []
    monkeypatch.setattr(module, "_document_ids", fake_document_ids)
    monkeypatch.setattr(
        module,
        "reindex_documents_task",
        SimpleNamespace(delay=lambda document_ids: scheduled.append(list(document_ids))),
    )

    module.main()

    assert scheduled == [[str(ids[0]), str(ids[1])]]
