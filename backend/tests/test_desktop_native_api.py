from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType


ROOT = Path(__file__).resolve().parents[2]
DESKTOP_MAIN = ROOT / "desktop" / "main.py"


def _desktop_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("model_factory_desktop_under_test", DESKTOP_MAIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_model_selection_picker_accepts_txt_markdown_and_epub(
    tmp_path, monkeypatch
) -> None:
    module = _desktop_module()
    selected = [
        tmp_path / "作品一.txt",
        tmp_path / "作品二.md",
        tmp_path / "作品三.epub",
    ]

    class FakeWindow:
        call: dict[str, object]

        def create_file_dialog(self, dialog_type, **kwargs):
            self.call = {"dialog_type": dialog_type, **kwargs}
            return [str(path) for path in selected]

    window = FakeWindow()
    monkeypatch.setattr(module.webview, "windows", [window])
    result = module.NativeApi().select_model_selection_files()

    assert result == [str(path.resolve()) for path in selected]
    assert window.call["allow_multiple"] is True
    file_types = " ".join(window.call["file_types"])
    assert "*.txt" in file_types
    assert "*.md" in file_types
    assert "*.epub" in file_types


def test_native_ssh_identity_picker_returns_one_existing_path(tmp_path, monkeypatch) -> None:
    module = _desktop_module()
    identity = tmp_path / "id_autodl"
    identity.write_text("fixture", encoding="utf-8")

    class FakeWindow:
        call: dict[str, object]

        def create_file_dialog(self, dialog_type, **kwargs):
            self.call = {"dialog_type": dialog_type, **kwargs}
            return [str(identity)]

    window = FakeWindow()
    monkeypatch.setattr(module.webview, "windows", [window])
    result = module.NativeApi().select_ssh_identity_file()

    assert result == str(identity.resolve())
    assert window.call["allow_multiple"] is False
    assert "*.pem" in " ".join(window.call["file_types"])


def test_native_llama_cli_picker_returns_one_executable_path(tmp_path, monkeypatch) -> None:
    module = _desktop_module()
    executable = tmp_path / "llama-cli.exe"
    executable.write_bytes(b"fixture")

    class FakeWindow:
        call: dict[str, object]

        def create_file_dialog(self, dialog_type, **kwargs):
            self.call = {"dialog_type": dialog_type, **kwargs}
            return [str(executable)]

    window = FakeWindow()
    monkeypatch.setattr(module.webview, "windows", [window])
    result = module.NativeApi().select_llama_cli_executable()

    assert result == str(executable.resolve())
    assert window.call["allow_multiple"] is False
    assert "llama-cli.exe" in " ".join(window.call["file_types"])
