"""Swift codegen checks (plan 0070 W1.1, green after W2)."""

from __future__ import annotations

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
    import check_contracts

    root = Path(check_contracts.__file__).resolve().parents[1]
    export_contracts(tmp_path)
    web = tmp_path / "web"
    web.mkdir(parents=True, exist_ok=True)
    (web / "node_modules").symlink_to(root / "web" / "node_modules", target_is_directory=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "gen_frame_vectors.py").write_text(
        (root / "scripts" / "gen_frame_vectors.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_contracts, "_ROOT", tmp_path)
    assert check_contracts._check() == 0
    swift = tmp_path / "apps/apple/Packages/SevnContracts/Sources/SevnContracts/Protocol.swift"
    swift.write_text(swift.read_text(encoding="utf-8") + "\n// drift\n", encoding="utf-8")
    assert check_contracts._check() == 1
