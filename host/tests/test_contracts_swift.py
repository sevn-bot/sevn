"""Swift codegen checks (plan 0070 W1.1, green after W2)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sevn.contracts.export import export_contracts


@pytest.mark.xfail(strict=False, reason="green after W2: Swift contracts codegen")
def test_export_writes_swift_contracts(tmp_path: Path) -> None:
    export_contracts(tmp_path)
    swift_dir = tmp_path / "apps/apple/Packages/SevnContracts/Sources/SevnContracts"
    protocol = (swift_dir / "Protocol.swift").read_text(encoding="utf-8")
    methods = (swift_dir / "Methods.swift").read_text(encoding="utf-8")
    assert "public struct Hello" in protocol
    assert "public enum ProtocolFrame" in protocol
    assert '"bots.create"' in methods
    assert "mutating: true" in methods


@pytest.mark.xfail(strict=False, reason="green after W2: contracts-check catches Swift drift")
def test_contracts_check_detects_swift_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "check_contracts", root / "scripts" / "check_contracts.py"
    )
    assert spec is not None and spec.loader is not None
    check_contracts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_contracts)
    export_contracts(tmp_path)
    web = tmp_path / "web"
    web.mkdir(parents=True, exist_ok=True)
    (web / "node_modules").symlink_to(root / "web" / "node_modules", target_is_directory=True)
    (tmp_path / "contracts" / "vectors").mkdir(parents=True, exist_ok=True)
    source = root / "contracts" / "vectors" / "frames.json"
    (tmp_path / "contracts" / "vectors" / "frames.json").write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8"
    )
    generated_ts = tmp_path / "web" / "src" / "contracts" / "protocol.ts"
    generated_ts.parent.mkdir(parents=True, exist_ok=True)
    real_ts = root / "web" / "src" / "contracts" / "protocol.ts"
    generated_ts.write_text(real_ts.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(check_contracts, "_ROOT", tmp_path)
    assert check_contracts._check() == 0
    swift = tmp_path / "apps/apple/Packages/SevnContracts/Sources/SevnContracts/Protocol.swift"
    swift.write_text(swift.read_text(encoding="utf-8") + "\n// drift\n", encoding="utf-8")
    assert check_contracts._check() == 1
